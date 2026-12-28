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


@pytest.mark.parametrize(("language", "message"), [
    ("en", "Come sometime after lunch, maybe"),
    ("hi", "शायद दोपहर के बाद आ जाइए"),
    ("hi", "Shayad dopahar ke baad aa jaiye"),
])
def test_vague_time_clarifies_when_extraction_fails(workflow, language, message):
    conn, _, model, graph = workflow
    model.invoke.side_effect = RuntimeError("provider unavailable")
    result = run_call(graph, 1, ["3", message], language=language)
    details = result["extractions"][0]
    assert details["raw_message"] == details["preferred_time_text"] == message
    assert details["time_precision"] == "ambiguous"
    assert result["decision"]["outcome"] == "clarification_required"
    assert any(step["outcome"] == "clarify" for step in result["decisions"])
    assert result["handoff"]["required"]
    assert conn.execute("SELECT slot_id, status FROM visits WHERE id = 1").fetchone() == {"slot_id": 1, "status": "review"}


def test_vague_time_can_be_resolved_by_follow_up(workflow):
    conn, _, model, graph = workflow
    message, details = appointment("12 PM")
    model.invoke.side_effect = [RuntimeError("provider unavailable"), details]
    result = run_call(graph, 1, ["3", "Come sometime after lunch, maybe", message])
    assert result["decision"]["outcome"] == "rescheduled"
    assert conn.execute("SELECT slot_id, status FROM visits WHERE id = 1").fetchone() == {"slot_id": 11, "status": "confirmed"}


OTHER_DAY_REPLIES = [
    ("en", "I am unavailable tomorrow; please reschedule for Friday at 11 AM.", "Friday", "11 am"),
    ("hi", "मैं कल उपलब्ध नहीं हूँ, परसों सुबह 11 बजे भेज दीजिए।", "परसों", "सुबह 11 बजे"),
    ("hi", "Kal nahi aa sakta, parso 11 baje bhej do.", "parso", "11 baje"),
    ("en", "I am unavailable; please reschedule for another day at 11 AM.", "another day", "11 am"),
]


@pytest.mark.parametrize(("language", "message", "day", "time"), OTHER_DAY_REPLIES)
def test_other_day_reschedule_preserves_reservation(workflow, language, message, day, time):
    conn, _, model, graph = workflow
    model.invoke.side_effect = [extraction(intent="unavailable"), extraction(preferred_time_text="12 PM")]
    result = run_call(graph, 1, [message, "12 PM"], language=language)
    details = result["extractions"][0]
    assert (details["intent"], details["availability"]) == ("reschedule", "unavailable")
    assert details["requested_date_text"] == day and details["preferred_time_text"] == time
    assert "original service day" in result["decision"]["reason"]
    assert result["handoff"]["required"]
    assert conn.execute("SELECT slot_id, status FROM visits WHERE id = 1").fetchone() == {"slot_id": 1, "status": "review"}


@pytest.mark.parametrize("hour", [10, 11])
def test_hindi_reschedule_keeps_date_after_number_only_follow_up(workflow, hour):
    conn, _, model, graph = workflow
    model.invoke.return_value = extraction(intent="question")
    result = run_call(graph, 1, [f"Kal nahi aa sakta, parso {hour} baje bhej do.", str(hour)], language="hi")
    first, second = result["extractions"]
    assert (first["intent"], first["requested_date_text"]) == ("reschedule", "parso")
    assert (second["intent"], second["preferred_time_text"], second["time_precision"]) == ("details", str(hour), "ambiguous")
    model.invoke.assert_called_once()
    assert result["decision"]["requested_date_text"] == "parso" and result["handoff"]["required"]
    assert "आपकी मूल बुकिंग सुरक्षित है" in result["transcript"][-1]["text"]
    assert conn.execute("SELECT slot_id, status FROM visits WHERE id = 1").fetchone() == {"slot_id": 1, "status": "review"}


@pytest.mark.parametrize(("language", "key"), [("en", "3"), ("hi", "3"), ("hi", "३")])
def test_reschedule_key_prompts_for_original_day(workflow, language, key):
    from repairflow.calling import DETAIL_PROMPT, RESCHEDULE_PROMPT

    _, _, model, graph = workflow
    result = run_call(graph, 1, [key], language=language)
    assert result["transcript"][2]["text"] == RESCHEDULE_PROMPT[language]
    assert all(turn["text"] != DETAIL_PROMPT[language] for turn in result["transcript"])
    model.invoke.assert_not_called()


@pytest.mark.parametrize(("language", "message", "problem", "clock", "landmark"), [
    ("en", "Washer leaks. Please come at 12 PM.", "Washer leaks", "12 PM", "Blue Gate"),
    ("hi", "वॉशर से पानी रिसता है। दोपहर 12 बजे आइए।", "वॉशर से पानी रिसता है", "दोपहर 12 बजे", "नीला गेट"),
    ("hi", "Washer leak ho raha hai. Dopahar 12 baje aaiye.", "Washer leak ho raha hai", "Dopahar 12 baje", "Neela gate"),
])
def test_reschedule_requests_only_missing_details_and_retains_collected_facts(workflow, language, message, problem, clock, landmark):
    from repairflow.simulation import QUESTIONS

    _, _, model, graph = workflow
    model.invoke.side_effect = [extraction(appliance_problem=problem, preferred_time_text=clock), extraction(landmark=landmark)]
    result = run_call(graph, 1, ["3", message, landmark], language=language)
    locale = 0 if language == "en" else 1
    assert result["transcript"][4]["text"] == QUESTIONS["landmark"][locale]
    assert result["decision"]["outcome"] == "rescheduled"


def test_reschedule_with_time_but_missing_repair_details_preserves_original_slot(workflow):
    conn, _, model, graph = workflow
    model.invoke.return_value = extraction(intent="reschedule", preferred_time_text="12 PM")
    result = run_call(graph, 1, ["Please reschedule to 12 PM"])
    assert result["decision"]["outcome"] == "clarification_required"
    assert "What is wrong with the appliance? What is a nearby landmark?" in result["transcript"][2]["text"]
    assert conn.execute("SELECT slot_id, status FROM visits WHERE id = 1").fetchone() == {"slot_id": 1, "status": "review"}


def test_context_retains_facts_suppresses_repeated_prompts_and_uses_latest_time(workflow):
    _, _, model, graph = workflow
    model.invoke.side_effect = [
        extraction(appliance_problem="washer leaks"), extraction(appliance_problem="washer leaks"),
        extraction(landmark="Blue Gate"), extraction(preferred_time_text="10 AM"),
        extraction(), extraction(preferred_time_text="9 AM"),
    ]
    result = run_call(graph, 1, ["1", "The washer leaks", "The washer leaks", "Blue Gate",
                                 "10 AM", "That time won't work", "Actually, 9 AM instead"])
    replies = " ".join(turn["text"] for turn in result["transcript"] if turn["speaker"] == "agent")
    assert replies.count("What is a nearby landmark?") == 1
    assert replies.count("What exact time on the original service day works for you?") == 1
    assert "What is wrong with the appliance?" not in replies
    assert result["decision"]["outcome"] == "confirmed"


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


@pytest.mark.parametrize(("responses", "outcome", "language"), [
    (["1", "Actually, I will not be home"], "clarification_required", "en"),
    (["Cancel my visit and do not call me again"], "cancelled", "en"),
    *[([f"Kal nahi aa sakta, parso {hour} baje bhej do.", str(hour)], "clarification_required", "hi")
      for hour in (10, 11)],
], ids=["contradiction", "cancel-and-opt-out", "romanized-10", "romanized-11"])
def test_live_groq_workflow(request, pg, call_runs, responses, outcome, language):
    if not request.config.getoption("--live-groq"):
        pytest.skip("Run with --live-groq to call Groq")
    _, schema, _ = pg
    graph = build_workflow(postgres=lambda: postgres_connection(schema), mongo=lambda: nullcontext(call_runs))
    result = run_call(graph, 1, responses, language=language)
    assert result["extractions"][0]["extraction_error"] is None
    assert result["decision"]["outcome"] == outcome and result["audit_errors"] == []
    if outcome == "cancelled":
        assert result["decision"]["opted_out"] and result["decision"]["promoted_visit_id"]
    else:
        assert result["handoff"]["required"]
    if language == "hi":
        assert result["extractions"][0]["requested_date_text"] == "parso"
        assert result["extractions"][0]["move_requested"]
        assert result["extractions"][1]["preferred_time_text"] == responses[1]
        assert "original service day" in result["decision"]["reason"]
        assert pg[0].execute("SELECT slot_id, status FROM visits WHERE id = 1").fetchone() == {"slot_id": 1, "status": "review"}
