import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock
from uuid import uuid4

import pytest
from psycopg.errors import OperationalError
from pymongo.errors import ConnectionFailure

from repairflow.knowledge import load_knowledge
from repairflow.scheduling import available_slots
from repairflow.seed import seed_database
from repairflow.storage import postgres_connection
from repairflow.workflow import build_workflow, run_call

SCHEDULE_SQL = Path(__file__).resolve().parents[1] / "sql" / "tomorrow_schedule.sql"


def extraction(**overrides):
    return {"language": "en", "intent": "details", "availability": "unknown", "appliance_problem": None,
            "landmark": None, "preferred_time_text": None, "urgent": False, "opt_out": False, **overrides}


def appointment(hour):
    message = f"Washer leaks. Landmark: Blue Gate. Please come at {hour}."
    return message, extraction(appliance_problem="Washer leaks", landmark="Blue Gate", preferred_time_text=hour)


@pytest.fixture
def workflow(pg, call_runs):
    conn, schema, _ = pg
    model = Mock()
    graph = build_workflow(postgres=lambda: postgres_connection(schema), mongo=lambda: nullcontext(call_runs), extractor=model)
    return conn, call_runs, model, graph


@pytest.mark.parametrize(("responses", "reply", "outcome", "status", "node"), [
    (["7"], None, "invalid_key", "held", "audit"),
    ([None], None, "no_answer", "held", "audit"),
    (["1", "Actually, I will not be home"], extraction(intent="confirm"), "clarification_required", "review", "human_handoff"),
    (["3", "Come sometime after lunch, maybe"], extraction(preferred_time_text="after lunch, maybe"),
     "clarification_required", "review", "human_handoff"),
    (["3", appointment("10 AM")[0]], appointment("10 AM")[1], "slot_unavailable", "review", "human_handoff"),
    (["The washer has a burning smell"], extraction(), "human_review", "review", "human_handoff"),
    (["How much will the repair cost?"], extraction(intent="question"), "faq_abstained", "held", "human_handoff"),
    (["Do not call me again"], extraction(), "opted_out", "held", "audit"),
], ids=["invalid-key", "no-answer", "contradiction", "vague", "full", "urgent", "faq", "opt-out"])
def test_mandatory_scenarios_through_compiled_graph(workflow, responses, reply, outcome, status, node):
    conn, collection, model, graph = workflow
    model.invoke.return_value = reply
    attempt = str(uuid4())
    steps = list(graph.stream({"attempt_id": attempt, "visit_id": 1, "language": "en", "responses": responses}))
    visited = [name for step in steps for name in step]
    assert visited[-1] == node
    assert ("details" in visited) == (reply is not None)
    assert model.invoke.call_count == int(reply is not None)
    assert visited.count("decision") == 1
    doc = collection.find_one({"_id": attempt})
    decision = doc["decisions"][-1]
    assert decision["outcome"] == outcome and decision["reason"]
    visit = conn.execute("SELECT slot_id, status, review_reason FROM visits WHERE id = 1").fetchone()
    assert (visit["slot_id"], visit["status"]) == (1, status)
    assert bool(visit["review_reason"]) == (status == "review")
    if status == "review":
        assert doc["handoff"]["required"]
        day = conn.execute("SELECT service_date FROM visits WHERE id = 1").fetchone()["service_date"]
        assert 1 not in {slot["id"] for slot in available_slots(conn, day)}
        scheduled = conn.execute(SCHEDULE_SQL.read_text(encoding="utf-8")).fetchall()
        assert not next(row for row in scheduled if row["visit_id"] == 1)["dispatch_ready"]
    if outcome == "human_review":
        assert doc["handoff"]["priority"] == "urgent"
        assert any("Stop using the appliance" in (turn["text"] or "") for turn in doc["transcript"])
    if outcome == "faq_abstained":
        assert "faq_answer" in visited and doc["handoff"]["required"]
        assert decision["faq"]["question"] == responses[0]
        assert decision["faq"]["abstention_reason"] == "unknown_price"
        assert doc["transcript"][-1]["text"] == decision["faq"]["answer"]
    assert conn.execute("SELECT count(*) AS n FROM call_responses WHERE attempt_id = %s", (attempt,)).fetchone()["n"] == len(responses) + 1


@pytest.mark.parametrize(("key", "hour", "outcome", "slot"), [
    ("1", "9 AM", "confirmed", 1), ("3", "12 PM", "rescheduled", 11),
])
def test_confirmation_and_actual_reschedule(workflow, key, hour, outcome, slot):
    conn, _, model, graph = workflow
    message, model.invoke.return_value = appointment(hour)
    result = run_call(graph, 1, [key, message])
    assert result["decision"]["outcome"] == outcome
    assert conn.execute("SELECT slot_id, status FROM visits WHERE id = 1").fetchone() == {"slot_id": slot, "status": "confirmed"}
    if key == "3":
        assert result["decision"]["promoted_visit_id"] is not None


def test_cancel_replay_and_conflicting_request(workflow):
    conn, collection, model, graph = workflow
    first = run_call(graph, 1, ["2"])
    attempt = first["attempt_id"]
    replay = run_call(graph, 1, ["2"], attempt_id=attempt)
    conflict = run_call(graph, 1, ["1"], attempt_id=attempt)
    assert first["decision"]["outcome"] == "cancelled" and first["decision"]["promoted_visit_id"]
    assert replay["replayed"] and replay["decision"] == first["decision"]
    assert conflict["execution"] == "rejected" and conflict["decision"]["outcome"] == "attempt_conflict"
    assert conn.execute("SELECT count(*) AS n FROM visits WHERE slot_id = 1").fetchone()["n"] == 2
    assert collection.count_documents({"_id": attempt}) == 1
    assert conn.execute("SELECT count(*) AS n FROM call_responses WHERE attempt_id = %s", (attempt,)).fetchone()["n"] == 2
    model.invoke.assert_not_called()


def test_opt_out_survives_urgent_report_and_suppresses_future_call(workflow):
    conn, _, model, graph = workflow
    model.invoke.return_value = extraction(intent="cancel")
    result = run_call(graph, 1, ["1", "Actually, I will not be home", "There is a burning smell",
                                 "Cancel the visit and do not call me again"])
    assert result["handoff"]["priority"] == "urgent" and result["decision"]["opted_out"]
    assert conn.execute("SELECT opted_out_at FROM customers WHERE id = 1").fetchone()["opted_out_at"]
    assert conn.execute("SELECT status FROM visits WHERE id = 1").fetchone()["status"] == "review"
    model.reset_mock()
    blocked = run_call(graph, 1, ["2", "Please cancel the visit"])
    assert blocked["decision"]["outcome"] == "contact_suppressed" and blocked["transcript"] == []
    model.invoke.assert_not_called()


@pytest.mark.parametrize("responses", [
    ["Cancel the visit and do not call me again"],
    ["Do not call me again, and cancel my appointment"],
    ["2", "Do not call me again"],
    ["1", "Cancel the visit and do not call me again"],
])
def test_explicit_cancellation_and_opt_out_are_both_committed(workflow, responses):
    conn, collection, model, graph = workflow
    model.invoke.return_value = extraction(intent="opt_out", opt_out=True)
    result = run_call(graph, 1, responses)
    assert result["decision"]["outcome"] == "cancelled" and result["decision"]["opted_out"]
    assert result["decision"]["promoted_visit_id"]
    assert conn.execute("SELECT status FROM visits WHERE id = 1").fetchone()["status"] == "cancelled"
    assert conn.execute("SELECT opted_out_at FROM customers WHERE id = 1").fetchone()["opted_out_at"]
    model.reset_mock()
    retry = run_call(graph, 1, responses, attempt_id=result["attempt_id"])
    assert retry["replayed"] and retry["decision"] == result["decision"]
    suppressed = run_call(graph, 1, ["2"])
    assert suppressed["decision"]["outcome"] == "contact_suppressed" and suppressed["transcript"] == []
    assert conn.execute("SELECT count(*) AS n FROM visits WHERE waitlist_entry_id IS NOT NULL").fetchone()["n"] == 1
    assert collection.count_documents({}) == 2
    model.invoke.assert_not_called()


@pytest.mark.parametrize("responses", [
    ["1", "Actually, I will not be home", "Cancel the visit and do not call me again"],
    ["2", "Actually keep my appointment and do not call me again"],
    ["I confirm my visit, cancel my visit, and do not call me again"],
])
def test_conflicting_cancellation_keeps_reservation_and_records_opt_out(workflow, responses):
    conn, _, model, graph = workflow
    model.invoke.return_value = extraction(intent="opt_out", opt_out=True)
    result = run_call(graph, 1, responses)
    assert result["decision"]["outcome"] == "clarification_required" and result["decision"]["opted_out"]
    assert result["handoff"]["required"]
    assert conn.execute("SELECT opted_out_at FROM customers WHERE id = 1").fetchone()["opted_out_at"]
    assert conn.execute("SELECT slot_id, status FROM visits WHERE id = 1").fetchone() == {"slot_id": 1, "status": "review"}
    assert conn.execute("SELECT count(*) AS n FROM visits WHERE waitlist_entry_id IS NOT NULL").fetchone()["n"] == 0


def test_unknown_and_already_cancelled_visits_have_terminal_audits(workflow):
    conn, collection, model, graph = workflow
    missing = run_call(graph, 999, ["2"])
    assert missing["execution"] == "committed" and missing["decision"]["outcome"] == "visit_not_found"
    run_call(graph, 1, ["2"])
    closed = run_call(graph, 1, ["1"])
    assert closed["execution"] == "committed" and closed["decision"]["outcome"] == "already_cancelled"
    for result in (missing, closed):
        assert result["decision"]["reason"] and result["transcript"] == []
        assert collection.find_one({"_id": result["attempt_id"]})["decisions"][-1]["outcome"] == result["decision"]["outcome"]
    assert conn.execute("SELECT count(*) AS n FROM call_responses WHERE attempt_id = %s", (closed["attempt_id"],)).fetchone()["n"] == 1
    model.invoke.assert_not_called()


def test_later_correction_prevents_keypad_cancellation(workflow):
    conn, _, model, graph = workflow
    model.invoke.return_value = extraction(intent="cancel")
    result = run_call(graph, 1, ["2", "Actually, please do not cancel the visit"])
    assert result["decision"]["outcome"] == "clarification_required"
    assert conn.execute("SELECT status FROM visits WHERE id = 1").fetchone()["status"] == "review"


def test_conditional_cancellation_does_not_release_the_slot(workflow):
    conn, _, model, graph = workflow
    model.invoke.return_value = extraction(intent="cancel")
    result = run_call(graph, 1, ["Cancel my visit only if the price goes up"])
    assert result["decision"]["outcome"] == "clarification_required"
    assert conn.execute("SELECT slot_id, status FROM visits WHERE id = 1").fetchone() == {"slot_id": 1, "status": "review"}


def test_explicit_reschedule_intent_survives_later_details(workflow):
    _, _, model, graph = workflow
    message, payload = appointment("12 PM")
    model.invoke.side_effect = [extraction(intent="reschedule"), payload]
    result = run_call(graph, 1, ["1", "Please reschedule", message])
    assert result["decision"]["outcome"] == "rescheduled"


def test_withdrawn_time_cannot_be_used_for_confirmation(workflow):
    conn, _, model, graph = workflow
    message, payload = appointment("9 AM")
    model.invoke.side_effect = [payload, extraction()]
    result = run_call(graph, 1, ["1", message, "Actually, that time won't work"])
    assert result["decision"]["outcome"] == "clarification_required"
    assert conn.execute("SELECT slot_id, status FROM visits WHERE id = 1").fetchone() == {"slot_id": 1, "status": "review"}


def test_model_failure_or_unsupported_action_cannot_book(workflow):
    conn, _, model, graph = workflow
    model.invoke.side_effect = TimeoutError("mock provider failure")
    failed = run_call(graph, 1, ["1", "The washer leaks"])
    assert failed["handoff"]["required"] and failed["decision"]["outcome"] == "human_review"
    model.invoke.side_effect = None
    model.invoke.return_value = extraction(intent="cancel")
    unsupported = run_call(graph, 2, ["The washer leaks"])
    assert unsupported["decision"]["outcome"] == "clarification_required"
    assert conn.execute("SELECT status FROM visits WHERE id = 2").fetchone()["status"] == "review"


def test_audit_failure_keeps_booking_and_replay_repairs_snapshot(pg, call_runs):
    conn, schema, _ = pg
    postgres = lambda: postgres_connection(schema)
    bad_mongo = Mock(side_effect=ConnectionFailure("mock audit outage"))
    graph = build_workflow(postgres=postgres, mongo=bad_mongo)
    first = run_call(graph, 1, ["2"])
    assert first["execution"] == "committed" and first["decision"]["outcome"] == "cancelled"
    assert first["audit_errors"] == ["MongoDB call snapshot write failed"]
    graph = build_workflow(postgres=postgres, mongo=lambda: nullcontext(call_runs))
    retry = run_call(graph, 1, ["2"], attempt_id=first["attempt_id"])
    assert retry["replayed"] and retry["audit_errors"] == []
    assert conn.execute("SELECT count(*) AS n FROM visits WHERE slot_id = 1").fetchone()["n"] == 2
    assert call_runs.count_documents({}) == 1


def test_faq_replay_repairs_audit_without_generation_or_booking_changes(pg, call_runs):
    conn, schema, _ = pg
    question = "What is the inspection fee?"
    source = next(entry for entry in load_knowledge() if entry["id"] == "fee-inspection")
    generator = Mock(**{"invoke.return_value": {"outcome": "answered", "answer": source["answers"]["en"],
                                               "source_id": source["id"]}})
    # A question still maps to FAQ if extraction guesses a booking intent.
    extractor = Mock(**{"invoke.return_value": extraction(intent="confirm")})
    postgres = lambda: postgres_connection(schema)
    graph = build_workflow(postgres=postgres, mongo=Mock(side_effect=ConnectionFailure("mock outage")),
                           extractor=extractor, faq_generator=generator)
    first = run_call(graph, 1, ["1", question])
    assert first["execution"] == "committed" and first["decision"]["outcome"] == "faq_answered"
    assert first["audit_errors"]
    graph = build_workflow(postgres=postgres, mongo=lambda: nullcontext(call_runs), extractor=extractor, faq_generator=generator)
    retry = run_call(graph, 1, ["1", question], attempt_id=first["attempt_id"])
    assert retry["replayed"] and retry["decision"] == first["decision"] and retry["audit_errors"] == []
    assert extractor.invoke.call_count == generator.invoke.call_count == 1
    assert conn.execute("SELECT slot_id, status FROM visits WHERE id = 1").fetchone() == {"slot_id": 1, "status": "held"}
    assert conn.execute("SELECT count(*) AS n FROM call_responses").fetchone()["n"] == 3
    doc = call_runs.find_one({"_id": first["attempt_id"]})
    assert doc["decisions"][-1]["faq"] == first["decision"]["faq"]
    assert doc["transcript"][-1]["text"] == source["answers"]["en"]


@pytest.mark.parametrize(("first_reply", "expected"), [
    ("The machine has a burning smell", "human_review"),
    ("Do not call me again", "opted_out"),
])
def test_urgent_and_opt_out_paths_skip_faq_retrieval(pg, call_runs, first_reply, expected):
    _, schema, _ = pg
    extractor = Mock(**{"invoke.return_value": extraction(intent="question")})
    search = Mock()
    graph = build_workflow(postgres=lambda: postgres_connection(schema), mongo=lambda: nullcontext(call_runs),
                           extractor=extractor, faq_retrieval=search)
    result = run_call(graph, 1, [first_reply, "What is the inspection fee?"])
    assert result["decision"]["outcome"] == expected and "faq" not in result["decision"]
    search.invoke.assert_not_called()


def test_faq_provider_failure_is_audited_without_updating_booking(pg, call_runs):
    conn, schema, _ = pg
    extractor = Mock(**{"invoke.return_value": extraction(intent="question")})
    generator = Mock(**{"invoke.side_effect": TimeoutError("mock provider outage")})
    graph = build_workflow(postgres=lambda: postgres_connection(schema), mongo=lambda: nullcontext(call_runs),
                           extractor=extractor, faq_generator=generator)
    result = run_call(graph, 1, ["What is the inspection fee?"])
    assert result["execution"] == "committed" and result["decision"]["outcome"] == "faq_abstained"
    assert result["decision"]["faq"]["abstention_reason"] == "model_error" and result["handoff"]["required"]
    assert conn.execute("SELECT status FROM visits WHERE id = 1").fetchone()["status"] == "held"
    assert call_runs.count_documents({"handoff.required": True}) == 1


def test_sql_audit_failure_rolls_back_booking_and_attempt(workflow, monkeypatch):
    conn, collection, _, graph = workflow
    attempt = str(uuid4())
    with monkeypatch.context() as context:
        context.setattr("repairflow.workflow.record_attempt_events", Mock(side_effect=OperationalError("mock SQL outage")))
        failure = run_call(graph, 1, ["2"], attempt_id=attempt)
    assert failure["execution"] == "unverified" and failure["decision"]["outcome"] == "database_error"
    assert conn.execute("SELECT status FROM visits WHERE id = 1").fetchone()["status"] == "held"
    assert conn.execute("SELECT count(*) AS n FROM workflow_attempts").fetchone()["n"] == 0
    assert collection.count_documents({}) == 0
    assert run_call(graph, 1, ["2"], attempt_id=attempt)["decision"]["outcome"] == "cancelled"


def test_demo_reset_preserves_attempt_identity(pg, workflow):
    conn, schema, day = pg
    _, _, _, graph = workflow
    first = run_call(graph, 1, ["2"])
    seed_database(conn, schema, day, reset=True)
    assert run_call(graph, 1, ["2"], attempt_id=first["attempt_id"])["replayed"]
    new_visit = conn.execute("SELECT min(id) AS id FROM visits").fetchone()["id"]
    assert run_call(graph, new_visit, ["2"], attempt_id=first["attempt_id"])["decision"]["outcome"] == "attempt_conflict"
    assert conn.execute("SELECT count(*) AS n FROM visits WHERE status = 'held'").fetchone()["n"] == 10


@pytest.mark.parametrize("same_attempt", [True, False], ids=["replay", "distinct-attempts"])
def test_concurrent_workflow_claims_change_one_booking(pg, call_runs, same_attempt):
    conn, schema, _ = pg
    barrier = Barrier(2)
    message, payload = appointment("12 PM")
    other_message, other_payload = appointment("1 PM") if not same_attempt else (message, payload)
    payloads = {message: payload, other_message: other_payload}

    def extract(call):
        barrier.wait(timeout=10)
        return payloads[json.loads(call["customer_data"])["message"]]

    attempt = str(uuid4())
    graph = build_workflow(postgres=lambda: postgres_connection(schema), mongo=lambda: nullcontext(call_runs),
                           extractor=Mock(**{"invoke.side_effect": extract}))
    with ThreadPoolExecutor(max_workers=2) as pool:
        calls = [pool.submit(run_call, graph, 1, ["3", message], attempt_id=attempt),
                 pool.submit(run_call, graph, 1, ["3", other_message], attempt_id=attempt if same_attempt else uuid4())]
        results = [call.result(timeout=20) for call in calls]
    assert sorted(result["replayed"] for result in results) == [False, same_attempt]
    if same_attempt:
        assert results[0]["decision"] == results[1]["decision"]
    else:
        assert {result["decision"]["outcome"] for result in results} == {"booking_changed", "rescheduled"}
        stale = next(result for result in results if result["decision"]["outcome"] == "booking_changed")
        assert stale["handoff"]["required"] and stale["decision"]["reason"]
        winner = next(result for result in results if result["decision"]["outcome"] == "rescheduled")
        assert conn.execute("SELECT slot_id, status FROM visits WHERE id = 1").fetchone() == {
            "slot_id": winner["decision"]["slot_id"], "status": "confirmed"
        }
    assert all(result["audit_errors"] == [] for result in results)
    assert conn.execute("SELECT count(*) AS n FROM visits WHERE slot_id = 1").fetchone()["n"] == 1
    assert conn.execute("SELECT count(*) AS n FROM visits WHERE waitlist_entry_id IS NOT NULL").fetchone()["n"] == 1
    assert call_runs.count_documents({}) == (1 if same_attempt else 2)


@pytest.mark.parametrize(("responses", "outcome"), [
    (["1", "Actually, I will not be home"], "clarification_required"),
    (["Cancel my visit and do not call me again"], "cancelled"),
], ids=["contradiction", "cancel-and-opt-out"])
def test_live_groq_workflow(request, pg, call_runs, responses, outcome):
    if not request.config.getoption("--live-groq"):
        pytest.skip("Run with --live-groq to call Groq")
    _, schema, _ = pg
    graph = build_workflow(postgres=lambda: postgres_connection(schema), mongo=lambda: nullcontext(call_runs))
    result = run_call(graph, 1, responses)
    assert result["extractions"][0]["extraction_error"] is None
    assert result["decision"]["outcome"] == outcome and result["audit_errors"] == []
    if outcome == "cancelled":
        assert result["decision"]["opted_out"] and result["decision"]["promoted_visit_id"]
    else:
        assert result["handoff"]["required"]
