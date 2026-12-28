from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from threading import Barrier
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from psycopg import Error
from psycopg.types.json import Jsonb

from repairflow.admin import pending_reviews, resolve_review, review_actions
from repairflow.scheduling import confirm_visit, record_opt_out
from repairflow.seed import seed_database
from repairflow.storage import postgres_connection
from repairflow.workflow import build_workflow, run_call
from test_workflow import appointment, extraction


@pytest.fixture
def admin_workflow(pg, call_runs):
    conn, schema, _ = pg
    model = Mock()
    model.invoke.return_value = extraction(preferred_time_text="after lunch")
    graph = build_workflow(postgres=lambda: postgres_connection(schema), mongo=lambda: nullcontext(call_runs), extractor=model)
    return conn, graph, model


def submit(case, action, **overrides):
    return {"action_id": uuid4(), "attempt_id": case["attempt_id"], "version": case["version"],
            "action": action, "reason": "Operator checked the mock booking.", **overrides}


@pytest.mark.parametrize(("action", "slot", "status", "promoted"), [
    ("confirm", None, "confirmed", False),
    ("cancel", None, "cancelled", True),
    ("reschedule", 11, "confirmed", True),
])
def test_booking_resolution_preserves_evidence_and_replays_once(admin_workflow, call_runs, action, slot, status, promoted):
    conn, graph, _ = admin_workflow
    attempt = UUID(run_call(graph, 1, ["3", "Come after lunch"])["attempt_id"])
    case, = pending_reviews(conn)
    original = case["result"]
    snapshot = call_runs.find_one({"_id": str(attempt)})
    request = submit(case, action, target_slot_id=slot)
    result = resolve_review(conn, **request)
    assert result["before"]["status"] == "review" and result["after"]["status"] == status
    assert result["after"]["slot_id"] == (slot or 1)
    assert bool(result["promoted_visit_id"]) == promoted
    assert resolve_review(conn, **request) == result
    with pytest.raises(ValueError, match="different request"):
        resolve_review(conn, **{**request, "reason": "Different"})
    with pytest.raises(ValueError, match="no longer pending"):
        resolve_review(conn, **submit(case, action, target_slot_id=slot))
    assert conn.execute("SELECT count(*) AS n FROM admin_actions").fetchone()["n"] == 1
    assert conn.execute("SELECT result FROM workflow_attempts WHERE attempt_id = %s", (attempt,)).fetchone()["result"] == original
    assert call_runs.find_one({"_id": str(attempt)}) == snapshot
    assert not pending_reviews(conn)


def test_legacy_acknowledgement_and_reset_preserve_history(admin_workflow, pg):
    conn, graph, _ = admin_workflow
    attempt = UUID(run_call(graph, 1, ["3", "Come after lunch"])["attempt_id"])
    original, = pending_reviews(conn)
    legacy = {key: value for key, value in original["result"].items() if key != "review_version"}
    conn.execute("UPDATE workflow_attempts SET result = %s WHERE attempt_id = %s", (Jsonb(legacy), attempt))
    case, = pending_reviews(conn)
    assert review_actions(case) == ("acknowledge",)
    with pytest.raises(ValueError, match="unavailable"):
        resolve_review(conn, **submit(case, "cancel"))
    result = resolve_review(conn, **submit(case, "acknowledge"))
    assert result["before"] == result["after"] and result["after"]["status"] == "review"
    seed_database(conn, pg[1], pg[2], reset=True)
    assert conn.execute("SELECT result FROM admin_actions WHERE attempt_id = %s", (attempt,)).fetchone()["result"] == result
    assert conn.execute("SELECT result FROM workflow_attempts WHERE attempt_id = %s", (attempt,)).fetchone()["result"] == legacy
    assert not pending_reviews(conn)


def test_stale_review_and_opt_out_do_not_allow_confirmation(admin_workflow):
    conn, graph, _ = admin_workflow
    run_call(graph, 1, ["3", "Come after lunch"])
    case, = pending_reviews(conn)
    record_opt_out(conn, 1)
    with pytest.raises(ValueError, match="unavailable"):
        resolve_review(conn, **submit(case, "confirm"))
    confirm_visit(conn, 1)
    with pytest.raises(ValueError, match="changed"):
        resolve_review(conn, **submit(case, "cancel"))


def test_earlier_urgent_case_blocks_confirmation_after_new_hold(admin_workflow):
    conn, graph, _ = admin_workflow
    run_call(graph, 1, ["My washer smells like burning"])
    normal = run_call(graph, 1, ["3", "Come after lunch"])
    urgent, case = pending_reviews(conn)
    assert str(case["attempt_id"]) == normal["attempt_id"] and case["urgent_pending"]
    assert review_actions(urgent) == () and review_actions(case) == ("cancel",)
    for action in ("confirm", "reschedule"):
        with pytest.raises(ValueError, match="unavailable"):
            resolve_review(conn, **submit(case, action, target_slot_id=11 if action == "reschedule" else None))


def test_automated_follow_up_cannot_clear_urgent_review(admin_workflow):
    conn, graph, model = admin_workflow
    first = run_call(graph, 1, ["My washer smells like burning"])
    for key, hour in (("1", "9 AM"), ("3", "12 PM")):
        message, model.invoke.return_value = appointment(hour)
        attempt = run_call(graph, 1, [key, message])
        assert "urgent review" in attempt["decision"]["reason"]
    urgent = next(row for row in pending_reviews(conn) if str(row["attempt_id"]) == first["attempt_id"])
    assert urgent["slot_id"] == 1 and urgent["status"] == "review"
    assert review_actions(urgent) == ("cancel",)


def test_invalid_replacement_reason_and_audit_failure_preserve_booking(admin_workflow):
    conn, graph, _ = admin_workflow
    run_call(graph, 1, ["3", "Come after lunch"])
    case, = pending_reviews(conn)
    with pytest.raises(ValueError, match="reason"):
        resolve_review(conn, **submit(case, "cancel", reason=" "))
    with pytest.raises(ValueError, match="unavailable"):
        resolve_review(conn, **submit(case, "reschedule", target_slot_id=2))
    with pytest.raises(Error):
        with conn.transaction():
            conn.execute("ALTER TABLE admin_actions ADD CHECK (false) NOT VALID")
            resolve_review(conn, **submit(case, "cancel"))
    assert pending_reviews(conn)[0]["status"] == "review"
    assert conn.execute("SELECT count(*) AS n FROM visits").fetchone()["n"] == 10
    assert conn.execute("SELECT count(*) AS n FROM admin_actions").fetchone()["n"] == 0


def test_concurrent_resolvers_cannot_promote_twice(admin_workflow, pg):
    conn, graph, _ = admin_workflow
    run_call(graph, 1, ["3", "Come after lunch"])
    case, = pending_reviews(conn)
    barrier = Barrier(2)

    def resolve():
        with postgres_connection(pg[1]) as worker:
            barrier.wait(timeout=5)
            try:
                return resolve_review(worker, **submit(case, "cancel"))
            except ValueError as error:
                return str(error)

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda _: resolve(), range(2)))
    assert outcomes.count("This case is no longer pending.") == 1
    assert conn.execute("SELECT count(*) AS n FROM admin_actions").fetchone()["n"] == 1
    assert conn.execute("SELECT count(*) AS n FROM visits WHERE waitlist_entry_id IS NOT NULL").fetchone()["n"] == 1
