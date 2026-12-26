from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from queue import Queue
from time import monotonic, sleep
from uuid import uuid4

import pytest
from psycopg.errors import CheckViolation, UniqueViolation

from repairflow.scheduling import (
    available_slots,
    cancel_visit,
    confirm_visit,
    hold_for_review,
    promote_waitlist,
    record_opt_out,
    reschedule_visit,
)
from repairflow.seed import seed_database
from repairflow.storage import postgres_connection, record_call_response

SCHEDULE_SQL = Path(__file__).resolve().parents[1] / "sql" / "tomorrow_schedule.sql"


def test_seed_counts_and_repeatability(pg):
    conn, schema, day = pg
    counts = conn.execute("""SELECT (SELECT count(*) FROM visits) AS visits,
                                   (SELECT count(*) FROM technicians) AS technicians,
                                   (SELECT count(*) FROM waitlist_entries) AS waiting,
                                   (SELECT count(*) FROM technician_slots) AS slots,
                                   (SELECT count(*) FROM customers) AS customers""").fetchone()
    assert counts == {"visits": 10, "technicians": 3, "waiting": 4, "slots": 15, "customers": 14}
    assert len(available_slots(conn, day)) == 5
    assert confirm_visit(conn, 1)
    assert seed_database(conn, schema, day) is False
    assert conn.execute("SELECT status FROM visits WHERE id = 1").fetchone()["status"] == "confirmed"
    with pytest.raises(ValueError, match="different day"):
        seed_database(conn, schema, day + timedelta(days=1))


def test_reset_is_scoped(pg):
    conn, schema, day = pg
    assert confirm_visit(conn, 1)
    with pytest.raises(ValueError, match="restricted"):
        seed_database(conn, "public", day, reset=True)
    assert conn.execute("SELECT status FROM visits WHERE id = 1").fetchone()["status"] == "confirmed"
    conn.execute("CREATE TABLE unrelated_customers () INHERITS (customers)")
    try:
        conn.execute("INSERT INTO unrelated_customers (id, name, language) VALUES (1000, 'Unrelated mock', 'en')")
        assert seed_database(conn, schema, day, reset=True)
        assert conn.execute("SELECT id FROM unrelated_customers").fetchall() == [{"id": 1000}]
    finally:
        conn.execute("DROP TABLE unrelated_customers")
    held = conn.execute("SELECT id FROM visits WHERE status = 'held' ORDER BY id").fetchall()
    assert len(held) == 10
    assert held[0]["id"] > 10  # A prior MongoDB audit must not point to a newly seeded visit.


def test_confirmation_and_review_control_dispatch_readiness(pg):
    conn, _, day = pg
    assert confirm_visit(conn, 1)
    assert confirm_visit(conn, 1)
    assert hold_for_review(conn, 2, "Customer availability is unclear")
    with pytest.raises(ValueError):
        hold_for_review(conn, 2, " ")
    rows = conn.execute(SCHEDULE_SQL.read_text(encoding="utf-8")).fetchall()
    assert len(rows) == 10
    assert [(row["technician"], row["starts_at"]) for row in rows] == sorted(
        (row["technician"], row["starts_at"]) for row in rows
    )
    assert [row["visit_id"] for row in rows if row["dispatch_ready"]] == [1]
    review = next(row for row in rows if row["visit_id"] == 2)
    assert (review["status"], review["review_reason"]) == ("review", "Customer availability is unclear")
    assert 2 not in {slot["id"] for slot in available_slots(conn, day)}
    assert confirm_visit(conn, 2)
    assert conn.execute("SELECT review_reason FROM visits WHERE id = 2").fetchone()["review_reason"] is None


def test_cancellation_promotes_once_and_keeps_history(pg):
    conn, _, _ = pg
    changed, promoted = cancel_visit(conn, 1)
    assert changed and promoted is not None
    assert cancel_visit(conn, 1) == (False, None)
    assert promote_waitlist(conn, 1) is None
    assert not confirm_visit(conn, 1)
    assert not hold_for_review(conn, 1, "Needs review")
    rows = conn.execute("SELECT status, waitlist_entry_id FROM visits WHERE slot_id = 1 ORDER BY id").fetchall()
    assert rows == [{"status": "cancelled", "waitlist_entry_id": None},
                    {"status": "confirmed", "waitlist_entry_id": 1}]


def test_reschedule_releases_and_fills_original_slot(pg):
    conn, _, day = pg
    assert reschedule_visit(conn, 1, 1) == (True, None)
    assert conn.execute("SELECT status FROM visits WHERE id = 1").fetchone()["status"] == "held"
    target = available_slots(conn, day)[0]["id"]
    changed, promoted = reschedule_visit(conn, 1, target)
    assert changed and promoted is not None
    assert reschedule_visit(conn, 1, target) == (True, None)
    rows = conn.execute("SELECT id, slot_id, status FROM visits WHERE id IN (1, %s) ORDER BY id", (promoted,)).fetchall()
    assert rows == [{"id": 1, "slot_id": target, "status": "confirmed"},
                    {"id": promoted, "slot_id": 1, "status": "confirmed"}]
    assert hold_for_review(conn, 1, "Customer corrected the visit details")
    assert reschedule_visit(conn, 1, target) == (True, None)
    assert conn.execute("SELECT status FROM visits WHERE id = 1").fetchone()["status"] == "review"


def test_full_missing_and_other_day_slots_preserve_booking(pg):
    conn, _, day = pg
    other_day = conn.execute(
        "INSERT INTO technician_slots (technician_id, service_date, start_hour) VALUES (1, %s, 9) RETURNING id",
        (day + timedelta(days=1),),
    ).fetchone()["id"]
    for target in (2, 404, other_day):
        assert reschedule_visit(conn, 1, target) == (False, None)
    assert conn.execute("SELECT slot_id, status FROM visits WHERE id = 1").fetchone() == {"slot_id": 1, "status": "held"}


def test_error_in_promotion_rolls_back_move_and_cancel(pg):
    conn, _, day = pg
    conn.execute("ALTER TABLE visits ADD CHECK (waitlist_entry_id IS NULL)")
    with pytest.raises(CheckViolation):
        reschedule_visit(conn, 1, available_slots(conn, day)[0]["id"])
    with pytest.raises(CheckViolation):
        cancel_visit(conn, 1)
    assert conn.execute("SELECT slot_id, status FROM visits WHERE id = 1").fetchone() == {"slot_id": 1, "status": "held"}
    assert conn.execute("SELECT count(*) AS n FROM waitlist_entries WHERE status = 'waiting'").fetchone()["n"] == 4


def test_waitlist_respects_time_consent_opt_out_and_fifo(pg):
    conn, _, _ = pg
    assert record_opt_out(conn, 11)
    stamp = conn.execute("SELECT opted_out_at FROM customers WHERE id = 11").fetchone()["opted_out_at"]
    assert not record_opt_out(conn, 11)
    assert conn.execute("SELECT opted_out_at FROM customers WHERE id = 11").fetchone()["opted_out_at"] == stamp
    conn.execute("UPDATE waitlist_entries SET auto_book_consent = false WHERE customer_id = 12")

    # At 09:00 the two eligible-hour entries are excluded by opt-out and consent.
    assert cancel_visit(conn, 1) == (True, None)
    # At 12:00 the earlier entry opted out. At 13:00 the earlier entry did not consent.
    for slot, expected_customer in ((11, 13), (13, 14)):
        promoted = promote_waitlist(conn, slot)
        assert conn.execute("SELECT customer_id FROM visits WHERE id = %s", (promoted,)).fetchone()["customer_id"] == expected_customer
    assert promote_waitlist(conn, 14) is None


def test_waitlist_fifo_tiebreak_and_existing_booking(pg):
    conn, _, day = pg
    conn.execute("UPDATE waitlist_entries SET queued_at = now() WHERE id IN (2, 4)")
    first = promote_waitlist(conn, 13)
    assert conn.execute("SELECT waitlist_entry_id FROM visits WHERE id = %s", (first,)).fetchone()["waitlist_entry_id"] == 2
    conn.execute("UPDATE waitlist_entries SET acceptable_hours = ARRAY[12, 13]::smallint[] WHERE id = 4")
    conn.execute("INSERT INTO visits (customer_id, service_date, slot_id) VALUES (14, %s, 11)", (day,))
    assert promote_waitlist(conn, 14) is None


def test_constraints_reject_direct_duplicate_claim(pg):
    conn, _, _ = pg
    with pytest.raises(UniqueViolation) as caught:
        conn.execute("UPDATE visits SET slot_id = 1 WHERE id = 2")
    assert caught.value.diag.constraint_name == "visits_active_slot"
    assert conn.execute("SELECT slot_id FROM visits WHERE id = 2").fetchone()["slot_id"] == 2


def test_concurrent_reschedule_has_one_winner(pg):
    conn, schema, day = pg
    target = available_slots(conn, day)[0]["id"]
    contender_pid = Queue()

    def contender():
        with postgres_connection(schema) as other:
            other.execute("SET lock_timeout TO '10s'")
            contender_pid.put(other.info.backend_pid)
            return reschedule_visit(other, 2, target)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with conn.transaction():
            assert reschedule_visit(conn, 1, target)[0]
            other = pool.submit(contender)
            pid = contender_pid.get(timeout=5)
            deadline = monotonic() + 5
            while True:
                blockers = conn.execute("SELECT pg_blocking_pids(%s) AS pids", (pid,)).fetchone()["pids"]
                if conn.info.backend_pid in blockers:
                    break
                assert monotonic() < deadline, "Contender did not block behind the winning transaction"
                sleep(0.02)
        assert other.result(timeout=10) == (False, None)

    assert conn.execute("SELECT id FROM visits WHERE slot_id = %s", (target,)).fetchall() == [{"id": 1}]
    assert conn.execute("SELECT slot_id FROM visits WHERE id = 2").fetchone()["slot_id"] == 2


def test_call_events_store_invalid_keys_and_no_answer_idempotently(pg):
    conn, _, _ = pg
    attempt = uuid4()
    event = uuid4()
    assert record_call_response(conn, event, attempt, 1, "invalid_key", keypad_value="7")
    assert not record_call_response(conn, event, attempt, 1, "invalid_key", keypad_value="7")
    assert record_call_response(conn, uuid4(), attempt, 1, "no_answer")
    assert conn.execute(
        "SELECT response_kind, keypad_value FROM call_responses WHERE attempt_id = %s ORDER BY response_kind", (attempt,)
    ).fetchall() == [{"response_kind": "invalid_key", "keypad_value": "7"},
                    {"response_kind": "no_answer", "keypad_value": None}]
