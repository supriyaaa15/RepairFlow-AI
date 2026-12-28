"""LangGraph for one scripted repair call and its transactional decision."""

from typing import TypedDict
from uuid import UUID, uuid4, uuid5

from langgraph.graph import END, START, StateGraph
from psycopg import Error as PostgresError
from psycopg.types.json import Jsonb
from pymongo.errors import PyMongoError

from .decision import Decision, decide, faq_turn, load_visit
from .knowledge import FaqResult, answer_faq, retriever
from .simulation import Conversation, calling_turn, detail_turn, record_attempt_events, start_call
from .storage import CallAuditConflict, mongo_call_runs, postgres_connection, record_call_response, save_call_run


class WorkflowState(Conversation, total=False):
    visit_id: int
    visit_version: str
    preflight: str
    decision: Decision
    faq: FaqResult
    execution: str
    replayed: bool
    audit_errors: list[str]


FINAL_REPLIES = {
    "confirmed": ("Your existing visit is confirmed.", "आपकी मौजूदा विज़िट पक्की हो गई है।"),
    "cancelled": ("Your visit has been cancelled.", "आपकी विज़िट रद्द हो गई है।"),
    "rescheduled": ("Your visit was moved to the requested time.", "आपकी विज़िट माँगे गए समय पर कर दी गई है।"),
    "slot_unavailable": ("That appointment window is full. Your original reservation is still held.",
                         "उस समय कोई जगह खाली नहीं है। आपका पुराना समय अभी भी आरक्षित है।"),
    "clarification_required": ("Please clarify whether to keep, cancel, or move the original visit.",
                               "कृपया बताइए कि पुरानी विज़िट रखनी है, रद्द करनी है या उसका समय बदलना है।"),
}


def _request(state):
    return {"responses": state["responses"], "language": state["language"]}


def _read_attempt(conn, state):
    return conn.execute("SELECT visit_id, request, result FROM workflow_attempts WHERE attempt_id = %s",
                        (UUID(state["attempt_id"]),)).fetchone()


def _replay(state, row):
    if row["visit_id"] != state["visit_id"] or row["request"] != _request(state):
        return {"execution": "rejected", "decision": {"outcome": "attempt_conflict",
                "reason": "This attempt ID already belongs to a different request."}, "audit_errors": []}
    return {**row["result"], "execution": "committed", "replayed": True, "audit_errors": []}


def _unverified():
    return {"execution": "unverified", "decision": {"outcome": "database_error",
            "reason": "PostgreSQL could not verify the workflow result. Retry with the same attempt ID."},
            "audit_errors": ["SQL workflow result could not be verified"]}


def build_workflow(*, postgres=postgres_connection, mongo=mongo_call_runs, extractor=None,
                   faq_retrieval=retriever, faq_generator=None):
    def load_attempt(state):
        try:
            with postgres() as conn:
                previous = _read_attempt(conn, state)
                if previous:
                    return _replay(state, previous)
                visit = load_visit(conn, state["visit_id"])
        except (PostgresError, KeyError):
            return _unverified()

        start = start_call(state["language"])
        if visit is None:
            return {**start, "preflight": "visit_not_found", "transcript": []}
        if visit["opted_out_at"] is not None:
            return {**start, "preflight": "opted_out", "transcript": []}
        if visit["status"] == "cancelled":
            return {**start, "preflight": "already_cancelled", "transcript": []}
        start["visit_version"] = visit["version"]
        if not state["responses"]:
            start["turn"] = {"raw": None, "kind": "no_answer", "outcome": "no_answer", "reply": None}
        return start

    def faq_answer(state):
        turn = faq_turn(state)
        language = turn["language"]
        if language not in {"en", "hi", "hi_latn"}:
            language = state["language"]
        return {"faq": answer_faq(turn["raw_message"], language, retrieval=faq_retrieval, generator=faq_generator)}

    def schedule(state):
        attempt_id = UUID(state["attempt_id"])
        try:
            with postgres() as conn, conn.transaction():
                claimed = conn.execute(
                    """INSERT INTO workflow_attempts (attempt_id, visit_id, request, result)
                       VALUES (%s, %s, %s, '{}'::jsonb) ON CONFLICT (attempt_id) DO NOTHING""",
                    (attempt_id, state["visit_id"], Jsonb(_request(state))),
                ).rowcount
                if not claimed:
                    return _replay(state, _read_attempt(conn, state))

                visit = load_visit(conn, state["visit_id"], lock=True)
                decision, handoff = decide(conn, state, visit)
                transcript = state["transcript"]
                reply = FINAL_REPLIES.get(decision["outcome"])
                if decision.get("requested_date_text"):
                    reply = ("I can only change the time on the original service day. Your reservation is still held.",
                             "मैं केवल तय सेवा वाले दिन का समय बदल सकता हूँ। आपकी मूल बुकिंग सुरक्षित है।")
                if "faq" in decision:
                    transcript = [*transcript, {"speaker": "agent", "text": decision["faq"]["answer"]}]
                elif reply:
                    transcript = [*transcript, {"speaker": "agent", "text": reply[0 if state["language"] == "en" else 1]}]
                terminal_id = uuid5(attempt_id, "workflow_decision")
                snapshot = {"transcript": transcript, "extractions": state["extractions"], "handoff": handoff,
                            "decision": decision, "decisions": [*state["decisions"], {"event_id": str(terminal_id), **decision}]}
                if visit is not None:
                    if handoff["required"]:
                        reviewed = load_visit(conn, state["visit_id"])
                        if reviewed["status"] == "review" and reviewed["version"] != visit["version"]:
                            snapshot["review_version"] = reviewed["version"]
                    record_attempt_events(conn, state["visit_id"], attempt_id, transcript)
                    kind = "skipped_opt_out" if decision["outcome"] == "contact_suppressed" else "decision"
                    record_call_response(conn, terminal_id, attempt_id, state["visit_id"], kind, reason=decision["reason"])
                conn.execute("UPDATE workflow_attempts SET result = %s WHERE attempt_id = %s", (Jsonb(snapshot), attempt_id))
            return {**snapshot, "execution": "committed", "replayed": False, "audit_errors": []}
        except (PostgresError, CallAuditConflict, KeyError):
            return _unverified()

    def audit(state):
        try:
            with mongo() as collection:
                save_call_run(collection, state["attempt_id"], state["visit_id"], transcript=state["transcript"],
                              extractions=state["extractions"], decisions=state["decisions"], handoff=state["handoff"])
        except CallAuditConflict:
            return {"audit_errors": ["MongoDB already holds a different snapshot for this attempt"]}
        except (PyMongoError, OSError, KeyError):
            return {"audit_errors": ["MongoDB call snapshot write failed"]}
        return {"audit_errors": []}

    def after_schedule(state):
        if state["execution"] != "committed":
            return END
        if state["handoff"]["required"]:
            return "human_handoff"
        return "audit"

    def next_turn(state):
        # These are replies already supplied by the simulator, including any corrections.
        if state["cursor"] < len(state["responses"]):
            return "calling"
        return "faq_answer" if faq_turn(state) else "decision"

    def after_load(state):
        if "execution" in state:
            return after_schedule(state)
        return "decision" if state.get("preflight") else next_turn(state)

    graph = StateGraph(WorkflowState)
    graph.add_node("load_attempt", load_attempt)
    graph.add_node("calling", calling_turn)
    graph.add_node("details", lambda state: detail_turn(state, extractor))
    graph.add_node("decision", schedule)
    graph.add_node("human_handoff", audit)
    graph.add_node("faq_answer", faq_answer)
    graph.add_node("audit", audit)
    destinations = ["audit", "human_handoff", END]
    graph.add_edge(START, "load_attempt")
    graph.add_conditional_edges("load_attempt", after_load, ["calling", "decision", "faq_answer", *destinations])
    graph.add_conditional_edges("calling", lambda state: "details" if state["turn"]["kind"] == "text" else next_turn(state),
                                ["details", "calling", "decision"])
    graph.add_conditional_edges("details", next_turn, ["calling", "faq_answer", "decision"])
    graph.add_edge("faq_answer", "decision")
    graph.add_conditional_edges("decision", after_schedule, destinations)
    for terminal in ("human_handoff", "audit"):
        graph.add_edge(terminal, END)
    return graph.compile()


def run_call(graph, visit_id, responses, *, language="en", attempt_id=None):
    responses = list(responses)
    attempt_id = str(UUID(str(attempt_id))) if attempt_id else str(uuid4())
    return graph.invoke({"visit_id": visit_id, "attempt_id": attempt_id, "responses": responses, "language": language},
                        config={"recursion_limit": 2 * len(responses) + 8})
