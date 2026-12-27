from contextlib import nullcontext
from copy import deepcopy
from unittest.mock import Mock

import pytest

from repairflow.calling import DETAIL_PROMPT, MENU, RESCHEDULE_PROMPT, interpret_response
from repairflow.simulation import save_attempt, simulate_call


@pytest.mark.parametrize(("raw", "expected"), [("1", "confirm"), (" 2 ", "cancel"), ("३", "reschedule")])
def test_keypad_uses_deterministic_outcomes_and_keeps_raw_input(raw, expected):
    turn = interpret_response(raw)
    assert (turn["raw"], turn["kind"], turn["outcome"]) == (raw, "key", expected)
    if expected != "cancel":
        assert turn["reply"] == (RESCHEDULE_PROMPT if expected == "reschedule" else DETAIL_PROMPT)["en"]


@pytest.mark.parametrize("raw", ["7", "0", "12", "*"])
def test_wrong_key_repeats_menu(raw):
    turn = interpret_response(raw, language="hi")
    assert (turn["raw"], turn["kind"], turn["outcome"]) == (raw, "invalid_key", "invalid_key")
    assert MENU["hi"] in turn["reply"]


@pytest.mark.parametrize("raw", [None, "", "  "])
def test_no_answer_keeps_original_representation(raw):
    turn = interpret_response(raw)
    assert (turn["raw"], turn["kind"], turn["outcome"]) == (raw, "no_answer", "no_answer")


def test_numeric_detail_and_free_text_are_not_menu_choices():
    assert interpret_response("12", expecting_key=False)["kind"] == "text"
    assert interpret_response("Call me after lunch")["kind"] == "text"


def test_keypad_only_flow_skips_model():
    extractor = Mock()
    attempt = simulate_call(["7", "1", None], extractor=extractor)
    assert [entry["outcome"] for entry in attempt["decisions"]] == ["invalid_key", "confirm", "no_answer"]
    extractor.invoke.assert_not_called()


def test_second_wrong_key_is_flagged_without_calling_the_model():
    extractor = Mock()
    attempt = simulate_call(["7", "7", "1"], extractor=extractor)
    assert [entry["outcome"] for entry in attempt["decisions"]] == ["invalid_key", "invalid_key"]
    assert attempt["handoff"] == {"required": True, "reason": "invalid_key", "priority": "normal"}
    extractor.invoke.assert_not_called()


def test_attempt_audit_stores_responses_without_modifying_the_booking(pg, call_runs, monkeypatch):
    conn, _, _ = pg
    monkeypatch.setattr("repairflow.simulation.postgres_connection", lambda: nullcontext(conn))
    monkeypatch.setattr("repairflow.simulation.mongo_call_runs", lambda: nullcontext(call_runs))
    attempt = simulate_call(["7", "1", None])
    assert save_attempt(1, attempt) == []
    assert save_attempt(1, attempt) == []
    assert conn.execute("SELECT status FROM visits WHERE id = 1").fetchone()["status"] == "held"
    rows = conn.execute("SELECT response_kind, reason FROM call_responses ORDER BY response_kind").fetchall()
    assert rows == [{"response_kind": "invalid_key", "reason": "invalid_key"},
                    {"response_kind": "key", "reason": "confirm"},
                    {"response_kind": "no_answer", "reason": "no_answer"}]
    stored = call_runs.find_one({"_id": attempt["attempt_id"]})
    assert stored["transcript"] == attempt["transcript"]
    assert call_runs.count_documents({}) == 1


def test_failed_mongo_audit_is_reported_without_undoing_sql_events(pg, monkeypatch):
    conn, _, _ = pg
    monkeypatch.setattr("repairflow.simulation.postgres_connection", lambda: nullcontext(conn))
    monkeypatch.setattr("repairflow.simulation.mongo_call_runs", Mock(side_effect=RuntimeError("private diagnostic")))
    assert save_attempt(1, simulate_call(["7", None])) == ["MongoDB call transcript write failed"]
    assert conn.execute("SELECT count(*) AS n FROM call_responses").fetchone()["n"] == 2


def test_conflicting_call_event_is_reported_and_keeps_the_original_audit(pg, call_runs, monkeypatch):
    conn, _, _ = pg
    monkeypatch.setattr("repairflow.simulation.postgres_connection", lambda: nullcontext(conn))
    monkeypatch.setattr("repairflow.simulation.mongo_call_runs", lambda: nullcontext(call_runs))
    attempt = simulate_call(["7", None])
    assert save_attempt(1, attempt) == []
    conflicting = deepcopy(attempt)
    conflicting["transcript"][1]["text"] = "8"
    assert save_attempt(1, conflicting) == ["PostgreSQL call event ID conflicts with an existing response"]
    stored = call_runs.find_one({"_id": attempt["attempt_id"]})
    assert stored["transcript"] == attempt["transcript"]
    assert conn.execute("SELECT keypad_value FROM call_responses WHERE keypad_value IS NOT NULL").fetchall() == [
        {"keypad_value": "7"}
    ]
