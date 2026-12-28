"""Resolve a committed review case without editing its original evidence."""

from psycopg.types.json import Jsonb

from .decision import load_visit
from .scheduling import cancel_visit, confirm_visit, reschedule_visit


def pending_reviews(conn, visit_id=None):
    return conn.execute(
        """SELECT a.attempt_id, a.visit_id, a.result, v.status, v.slot_id,
                  v.xmin::text AS version, c.opted_out_at IS NOT NULL AS opted_out,
                  bool_or(a.result->'handoff'->>'priority' = 'urgent')
                      OVER (PARTITION BY a.visit_id) AS urgent_pending
           FROM workflow_attempts a
           JOIN visits v ON v.id = a.visit_id JOIN customers c ON c.id = v.customer_id
           LEFT JOIN admin_actions m ON m.attempt_id = a.attempt_id
           WHERE a.result @> '{"handoff":{"required":true}}'
             AND m.attempt_id IS NULL AND (%s::integer IS NULL OR a.visit_id = %s)
           ORDER BY (a.result->'handoff'->>'priority' = 'urgent') DESC, a.visit_id, a.attempt_id""",
        (visit_id, visit_id),
    ).fetchall()


def review_actions(case):
    owns_hold = case["status"] == "review" and case["result"].get("review_version") == case["version"]
    if not owns_hold:
        urgent = case["result"]["handoff"].get("priority") == "urgent"
        return () if urgent and case["status"] != "cancelled" else ("acknowledge",)
    if case["urgent_pending"] or case["opted_out"]:
        return ("cancel",)
    return ("confirm", "cancel", "reschedule")


def resolve_review(conn, *, action_id, attempt_id, version, action, reason, target_slot_id=None):
    reason = reason.strip()
    if not reason:
        raise ValueError("An operator reason is required.")
    if (action == "reschedule") != (target_slot_id is not None):
        raise ValueError("Select a replacement slot only when rescheduling.")
    request = {"version": version, "target_slot_id": target_slot_id}

    def saved_action():
        previous = conn.execute(
            "SELECT attempt_id, action, reason, request, result FROM admin_actions WHERE action_id = %s",
            (action_id,),
        ).fetchone()
        if previous and (previous["attempt_id"], previous["action"], previous["reason"], previous["request"]) != (
            attempt_id, action, reason, request
        ):
            raise ValueError("This action ID was already used for a different request.")
        return previous

    with conn.transaction():
        if previous := saved_action():
            return previous["result"]
        attempt = conn.execute("SELECT visit_id FROM workflow_attempts WHERE attempt_id = %s", (attempt_id,)).fetchone()
        if not attempt:
            raise ValueError("The review attempt was not found.")
        visit_id = attempt["visit_id"]
        before = load_visit(conn, visit_id, lock=True)
        if previous := saved_action():
            return previous["result"]
        if not before:
            raise ValueError("This review belongs to an archived visit.")
        case = next((row for row in pending_reviews(conn, visit_id) if row["attempt_id"] == attempt_id), None)
        if not case:
            raise ValueError("This case is no longer pending.")
        if case["version"] != version:
            raise ValueError("The booking changed. Reload the review before acting.")
        if action not in review_actions(case):
            raise ValueError("This action is unavailable for the current review, urgency or contact preference.")

        promoted = None
        if action == "confirm":
            confirm_visit(conn, visit_id)
        elif action == "cancel":
            _, promoted = cancel_visit(conn, visit_id)
        elif action == "reschedule":
            if target_slot_id == before["slot_id"]:
                raise ValueError("Choose a different slot, or confirm the original reservation.")
            changed, promoted = reschedule_visit(conn, visit_id, target_slot_id)
            if not changed:
                raise ValueError("That replacement slot is unavailable for this service day.")
        after = load_visit(conn, visit_id)
        fields = ("status", "slot_id", "start_hour")
        result = {"visit_id": visit_id, "action": action, "service_date": before["service_date"].isoformat(),
                  "before": {field: before[field] for field in fields},
                  "after": {field: after[field] for field in fields}, "promoted_visit_id": promoted}
        conn.execute(
            """INSERT INTO admin_actions (action_id, attempt_id, action, reason, request, result)
               VALUES (%s, %s, %s, %s, %s, %s)""",
            (action_id, attempt_id, action, reason, Jsonb(request), Jsonb(result)),
        )
        return result
