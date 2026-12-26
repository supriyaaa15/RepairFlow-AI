"""Deterministic booking rules. Mutations use PostgreSQL transactions."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from psycopg.errors import UniqueViolation


def tomorrow():
    return datetime.now(ZoneInfo("Asia/Kolkata")).date() + timedelta(days=1)


def available_slots(conn, service_date):
    return conn.execute(
        """SELECT s.id, s.technician_id, t.name AS technician, s.start_hour
           FROM technician_slots AS s JOIN technicians AS t ON t.id = s.technician_id
           WHERE s.service_date = %s AND NOT EXISTS (
               SELECT 1 FROM visits WHERE slot_id = s.id AND status <> 'cancelled'
           ) ORDER BY s.start_hour, s.technician_id""",
        (service_date,),
    ).fetchall()


def confirm_visit(conn, visit_id):
    with conn.transaction():
        return conn.execute(
            """UPDATE visits SET status = 'confirmed', review_reason = NULL
               WHERE id = %s AND status <> 'cancelled'""",
            (visit_id,),
        ).rowcount == 1


def hold_for_review(conn, visit_id, reason):
    if not reason.strip():
        raise ValueError("A review reason is required")
    with conn.transaction():
        return conn.execute(
            """UPDATE visits SET status = 'review', review_reason = %s
               WHERE id = %s AND status <> 'cancelled'""",
            (reason, visit_id),
        ).rowcount == 1


def record_opt_out(conn, customer_id):
    """Suppress future calls and automatic promotion without cancelling a visit."""
    with conn.transaction():
        return conn.execute(
            "UPDATE customers SET opted_out_at = now() WHERE id = %s AND opted_out_at IS NULL",
            (customer_id,),
        ).rowcount == 1


def _lock_active_visit(conn, visit_id):
    return conn.execute(
        """SELECT customer_id, service_date, slot_id FROM visits
           WHERE id = %s AND status <> 'cancelled' FOR NO KEY UPDATE""",
        (visit_id,),
    ).fetchone()


def _slot_is_free(conn, slot_id):
    return not conn.execute(
        "SELECT 1 FROM visits WHERE slot_id = %s AND status <> 'cancelled'", (slot_id,)
    ).fetchone()


def promote_waitlist(conn, slot_id, *, exclude_customer_id=None):
    """Book the earliest eligible entry for a free slot and return its new visit ID."""
    with conn.transaction():
        slot = conn.execute(
            "SELECT service_date, start_hour FROM technician_slots WHERE id = %s FOR NO KEY UPDATE",
            (slot_id,),
        ).fetchone()
        if slot is None or not _slot_is_free(conn, slot_id):
            return None

        entry = conn.execute(
            """SELECT w.id, w.customer_id FROM waitlist_entries AS w
               JOIN customers AS c ON c.id = w.customer_id
               WHERE w.service_date = %s AND %s = ANY(w.acceptable_hours)
                 AND w.status = 'waiting' AND w.auto_book_consent AND c.opted_out_at IS NULL
                 AND w.customer_id IS DISTINCT FROM %s
                 AND NOT EXISTS (
                     SELECT 1 FROM visits AS v WHERE v.customer_id = w.customer_id
                       AND v.service_date = w.service_date AND v.status <> 'cancelled'
                 )
               ORDER BY w.queued_at, w.id LIMIT 1 FOR NO KEY UPDATE OF w, c""",
            (slot["service_date"], slot["start_hour"], exclude_customer_id),
        ).fetchone()
        if entry is None:
            return None

        visit = conn.execute(
            """INSERT INTO visits (customer_id, service_date, slot_id, status, waitlist_entry_id)
               VALUES (%s, %s, %s, 'confirmed', %s) RETURNING id""",
            (entry["customer_id"], slot["service_date"], slot_id, entry["id"]),
        ).fetchone()
        conn.execute("UPDATE waitlist_entries SET status = 'promoted' WHERE id = %s", (entry["id"],))
        return visit["id"]


def cancel_visit(conn, visit_id):
    """Return (cancelled_now, promoted_visit_id)."""
    with conn.transaction():
        visit = _lock_active_visit(conn, visit_id)
        if visit is None:
            return False, None
        conn.execute("UPDATE visits SET status = 'cancelled', review_reason = NULL WHERE id = %s", (visit_id,))
        promoted = promote_waitlist(conn, visit["slot_id"], exclude_customer_id=visit["customer_id"])
        return True, promoted


def reschedule_visit(conn, visit_id, target_slot_id):
    """Confirm the selected slot and fill the released slot, or leave the visit as it was."""
    try:
        with conn.transaction():
            visit = _lock_active_visit(conn, visit_id)
            if visit is None:
                return False, None

            old_slot_id = visit["slot_id"]
            if target_slot_id == old_slot_id:
                return True, None

            # Lock both slots in ID order so disjoint visits can move concurrently.
            slots = conn.execute(
                """SELECT id FROM technician_slots WHERE service_date = %s AND id = ANY(%s)
                   ORDER BY id FOR NO KEY UPDATE""",
                (visit["service_date"], [old_slot_id, target_slot_id]),
            ).fetchall()
            if target_slot_id not in {slot["id"] for slot in slots} or not _slot_is_free(conn, target_slot_id):
                return False, None

            conn.execute(
                "UPDATE visits SET slot_id = %s, status = 'confirmed', review_reason = NULL WHERE id = %s",
                (target_slot_id, visit_id),
            )
            return True, promote_waitlist(conn, old_slot_id)
    except UniqueViolation as error:
        if error.diag.constraint_name != "visits_active_slot":
            raise
        return False, None
