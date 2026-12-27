from uuid import uuid4

import pytest

from repairflow.storage import CallAuditConflict, human_handoffs, save_call_run


def test_call_snapshot_round_trip_and_handoffs(call_runs):
    attempt = uuid4()
    transcript = [{"speaker": "customer", "text": "I will not be home"}]
    extractions = [{"intent": "unavailable", "preferred_time_text": None}]
    decisions = [{"outcome": "review", "reason": "Availability is unclear"}]
    details = {"transcript": transcript, "extractions": extractions, "decisions": decisions,
               "handoff": {"required": True, "reason": "Availability is unclear", "priority": "normal"}}
    save_call_run(call_runs, attempt, 1, **details)
    save_call_run(call_runs, attempt, 1, **details)
    save_call_run(call_runs, uuid4(), 2, transcript=[], extractions=[], decisions=[])

    assert call_runs.count_documents({}) == 2
    assert list(human_handoffs(call_runs)) == [{"_id": str(attempt), "visit_id": 1, **details}]


def test_attempt_id_cannot_replace_a_different_snapshot(call_runs):
    attempt = uuid4()
    details = {"transcript": [{"speaker": "customer", "text": "7"}], "extractions": [], "decisions": []}
    save_call_run(call_runs, attempt, 1, **details)
    with pytest.raises(CallAuditConflict):
        save_call_run(call_runs, attempt, 2, **details)
    with pytest.raises(CallAuditConflict):
        save_call_run(call_runs, attempt, 1, **{**details, "transcript": []})
    assert call_runs.find_one({"_id": str(attempt)}) == {
        "_id": str(attempt), "visit_id": 1, **details, "handoff": {"required": False}
    }
