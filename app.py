"""Streamlit dashboard for the existing RepairFlow workflow."""

from pathlib import Path
from uuid import uuid4

import streamlit as st
from dotenv import load_dotenv
from psycopg import Error as PostgresError
from psycopg.errors import UndefinedTable
from pymongo.errors import PyMongoError

from repairflow.admin import pending_reviews, resolve_review, review_actions
from repairflow.scheduling import available_slots, tomorrow
from repairflow.seed import seed_database
from repairflow.storage import DEMO_SCHEMA, mongo_call_runs, postgres_connection
from repairflow.workflow import build_workflow, run_call

PRESETS = {
    "Custom responses": "",
    "1 · Invalid keypad choice": "7",
    "2 · No answer": "[no answer]",
    "3 · Confirms, then unavailable": "1\nActually, I will not be home",
    "4 · Vague time preference": "3\nCome sometime after lunch, maybe",
    "5 · Requested slot is full": "3\nThe washer leaks. Landmark: Blue Gate. Please come at 9 AM.",
    "6 · Burning smell": "The washer has a burning smell",
    "7 · Unknown repair cost": "How much will the repair cost?",
    "8 · Stop future calls": "Do not call me again",
}
STATUS_COLORS = {"held": "orange", "confirmed": "green", "review": "red", "cancelled": "gray"}


@st.cache_resource
def workflow_graph():
    return build_workflow(postgres=postgres_connection, mongo=mongo_call_runs)


def visit_rows(conn):
    return conn.execute("""SELECT v.id AS visit_id, t.name AS technician, c.name AS customer, c.language,
                            s.service_date, s.start_hour, v.status, v.status = 'confirmed' AS dispatch_ready,
                            c.opted_out_at IS NOT NULL AS opted_out, v.review_reason
                     FROM visits v JOIN technician_slots s ON s.id = v.slot_id
                     JOIN technicians t ON t.id = s.technician_id JOIN customers c ON c.id = v.customer_id
                     ORDER BY s.service_date, t.name, s.start_hour, v.id""").fetchall()


def window(visit):
    hour = visit["start_hour"]
    return f"{hour:02}:00–{hour + 1:02}:00"


def set_preset():
    st.session_state.responses = PRESETS[st.session_state.preset]


def clear_result():
    st.session_state.pop("request", None)
    st.session_state.pop("result", None)


def execute_request(request):
    st.session_state.request = request
    try:
        with st.spinner("Running the customer workflow…"):
            st.session_state.result = run_call(workflow_graph(), request["visit_id"], request["responses"],
                                               language=request["language"], attempt_id=request["attempt_id"])
    except Exception:
        st.session_state.result = {"attempt_id": request["attempt_id"], "execution": "unverified",
                                   "decision": {"outcome": "workflow_error", "reason": "The workflow could not finish. Retry the same attempt."}}
    st.rerun()


def transcript(turns):
    if not turns:
        st.caption("No automated conversation was sent.")
    for turn in turns:
        st.caption(turn["speaker"].title())
        st.text(turn["text"] or "[No answer]")


def show_result(result, visits):
    request = st.session_state.request
    decision = result["decision"]
    before = request["before"]
    st.subheader("Workflow result")
    st.caption(f"Visit #{request['visit_id']} · {before['customer']} · Attempt {result['attempt_id']}")
    st.badge(decision["outcome"].replace("_", " ").title(), color="blue")
    st.write(decision["reason"])

    after = next((v for v in visits if v["visit_id"] == request["visit_id"]), None)
    if after:
        st.caption(f"Booking at call start → current · {before['status'].title()} at {window(before)} → {after['status'].title()} at {window(after)} · "
                   f"Dispatch {'ready' if after['dispatch_ready'] else 'withheld'}")
    if decision.get("promoted_visit_id"):
        st.caption(f"Waitlist promoted · Visit #{decision['promoted_visit_id']}")
    if decision.get("opted_out"):
        st.caption("Future automated contact suppressed.")
    handoff = result.get("handoff", {})
    if handoff.get("required"):
        st.warning(f"{handoff['priority'].title()} human review · {handoff['reason']}")
    if faq := decision.get("faq"):
        st.markdown("**FAQ answer**")
        st.write(faq["answer"])
        st.caption("Source · " + ", ".join(faq["source_ids"]) if faq["source_ids"] else
                   f"Abstention · {faq['abstention_reason'].replace('_', ' ')}")

    turns = result.get("transcript", [])
    customer_turns = [turn for turn in turns if turn["speaker"] == "customer"]
    if customer_turns:
        outcomes = " → ".join(turn["outcome"].replace("_", " ") for turn in customer_turns)
        st.caption(f"Calling agent · {outcomes}")
    with st.expander("Conversation transcript", expanded=True):
        transcript(turns)
    with st.expander("Extracted details and decision JSON"):
        st.json({"extractions": result.get("extractions", []), "decision": decision}, expanded=False)

    retryable = result["execution"] == "unverified" or bool(result.get("audit_errors"))
    for error in result.get("audit_errors", []):
        st.warning(error)
    if retryable and st.button("Retry the same attempt", key="retry_attempt"):
        execute_request(request)


def simulator(visits, open_nines):
    appointments = {v["visit_id"]: v for v in visits}
    visit_id = None
    controls, output = st.columns([1, 1.45], gap="large")
    with controls:
        st.subheader("Call simulator")
        if appointments:
            st.selectbox("Scenario preset", PRESETS, key="preset", on_change=set_preset)
            visit_id = st.selectbox("Mock appointment", appointments, key="visit", on_change=clear_result, format_func=lambda id_: (
                f"#{id_} · {appointments[id_]['customer']} · {window(appointments[id_])}"
            ))
            selected = appointments[visit_id]
            unavailable = selected["opted_out"] or selected["status"] == "cancelled"
            if unavailable:
                st.info("This customer opted out of calls." if selected["opted_out"] else "This appointment was cancelled.")
            if st.session_state.preset.startswith("5 ·") and (
                selected["start_hour"] == 9 or selected["service_date"] in open_nines or
                not any(v["service_date"] == selected["service_date"] and v["start_hour"] == 9
                        and v["status"] != "cancelled" for v in visits)
            ):
                st.info("This script requests 9 AM. To demonstrate a full replacement, select a booking at another hour on a day when every 9 AM slot is occupied.")
            with st.form("call_form"):
                language = st.selectbox("Agent language", ("en", "hi"), key="language",
                                        format_func=lambda code: "English" if code == "en" else "Hindi")
                text = st.text_area("Customer responses", key="responses", height=145,
                                    help="Enter one reply per line. Use [no answer] for silence.")
                if st.form_submit_button("Run workflow", type="primary", disabled=unavailable):
                    replies = [None if line.strip().casefold() == "[no answer]" else line
                               for line in text.splitlines() if line.strip()]
                    if not replies:
                        st.error("Enter a reply or use [no answer].")
                    else:
                        payload = {"visit_id": visit_id, "responses": replies, "language": language}
                        previous = st.session_state.get("request", {})
                        if all(previous.get(key) == value for key, value in payload.items()):
                            st.info("This submission already has an attempt. Its result is shown beside the form.")
                        else:
                            execute_request({**payload, "attempt_id": str(uuid4()), "before": selected})
        else:
            st.info("No appointments are eligible for simulated contact. Use the demo reset to restore the seed.")
    with output:
        if "result" in st.session_state and st.session_state.request["visit_id"] == visit_id:
            show_result(st.session_state.result, visits)
        else:
            st.info("Run a scripted call to see its transcript, booking decision, and audit details here.")


def admin_panel(cases, visits):
    st.subheader("Resolve a review case")
    if not cases:
        st.info("No pending reviews for the current seed.")
        return

    by_id = {str(case["attempt_id"]): case for case in cases}
    selected = st.selectbox("Review attempt", by_id, key="admin_attempt", format_func=lambda key: (
        f"Visit #{by_id[key]['visit_id']} · {by_id[key]['result']['handoff']['priority'].title()} · {key}"
    ))
    case = by_id[selected]
    visit = next((row for row in visits if row["visit_id"] == case["visit_id"]), None)
    if visit is None:
        st.info("This visit is no longer in the current seed.")
        return
    st.write(case["result"]["handoff"]["reason"])
    st.caption(f"{visit['customer']} · {visit['technician']} · {visit['service_date']} · {window(visit)} · {visit['status'].title()}")
    if visit["review_reason"]:
        st.caption(f"Current booking hold · {visit['review_reason']}")
    with st.expander("Original conversation", expanded=True):
        transcript(case["result"]["transcript"])

    if st.session_state.get("admin_seen", (None,))[0] != selected:
        st.session_state.admin_seen = (selected, case["version"], uuid4())
    _, version, action_id = st.session_state.admin_seen
    if version != case["version"]:
        st.warning("The booking changed after this case was opened.")
        if st.button("Reload review"):
            st.session_state.pop("admin_seen")
            st.rerun()
        return
    actions = review_actions(case)
    if not actions:
        st.warning("This urgent case cannot be acknowledged while its reservation is active. The booking stays as it is.")
        return
    st.caption("Allowed actions · " + ", ".join(actions))
    if actions == ("acknowledge",):
        st.info("This case does not own the current booking hold. Acknowledgement leaves the booking as it is.")
    draft_key = f"{action_id}_{'_'.join(actions)}"
    action = st.selectbox("Resolution action", actions, index=None, key=f"admin_action_{draft_key}")
    target = None
    if action == "reschedule" and action in actions:
        try:
            with postgres_connection() as conn:
                slots = {row["id"]: row for row in available_slots(conn, visit["service_date"])}
        except (PostgresError, KeyError):
            st.error("PostgreSQL could not load replacement slots.")
            return
        target = st.selectbox("Replacement slot", slots, index=None, key=f"admin_target_{draft_key}",
                              format_func=lambda key: f"{slots[key]['technician']} · {window(slots[key])}")
    with st.form(f"admin_resolution_{draft_key}_{action}"):
        reason = st.text_area("Operator reason", max_chars=500, key=f"admin_reason_{draft_key}_{action}")
        if st.form_submit_button("Apply resolution", disabled=action not in actions or (action == "reschedule" and target is None)):
            try:
                with postgres_connection() as conn:
                    result = resolve_review(conn, action_id=action_id, attempt_id=case["attempt_id"],
                                            version=version, action=action, reason=reason, target_slot_id=target)
            except ValueError as error:
                st.error(str(error))
            except (PostgresError, KeyError):
                st.error("PostgreSQL could not verify the action. Reload the case before making another decision.")
            else:
                st.session_state.admin_result = result
                st.rerun()


def main():
    st.set_page_config(page_title="RepairFlow AI", layout="wide")
    load_dotenv(Path(__file__).resolve().with_name(".env"))
    st.title("RepairFlow AI")
    st.caption("Repair operations demo · All customer information, policies and prices are fictional.")

    with st.sidebar:
        st.header("Demo data")
        st.caption("Reset replaces mock SQL bookings, customers, the waitlist and call events in repairflow_demo. Historical attempt records and MongoDB snapshots are preserved.")
        with st.form("demo_reset", clear_on_submit=True):
            confirmed = st.checkbox("I confirm the RepairFlow demo reset")
            if st.form_submit_button("Reset demo seed"):
                if not confirmed:
                    st.error("Confirm the scoped reset first.")
                else:
                    try:
                        with postgres_connection() as conn:
                            seed_database(conn, DEMO_SCHEMA, tomorrow(), reset=True)
                    except (PostgresError, KeyError):
                        st.error("PostgreSQL could not reset the demo. Check the local database setup.")
                    else:
                        for key in ("request", "result", "preset", "visit", "responses", "language", "admin_seen", "admin_result"):
                            st.session_state.pop(key, None)
                        st.session_state.reset_notice = True
                        st.rerun()
    if st.session_state.pop("reset_notice", False):
        st.success("Demo seed restored.")

    try:
        with postgres_connection() as conn:
            visits = visit_rows(conn)
            open_nines = {day for day in {v["service_date"] for v in visits}
                          if any(slot["start_hour"] == 9 for slot in available_slots(conn, day))}
            technicians = conn.execute("SELECT count(*) AS n FROM technicians").fetchone()["n"]
            waitlist = conn.execute("""SELECT c.name AS customer, w.service_date, w.acceptable_hours, w.status,
                                     w.auto_book_consent AS consent, c.opted_out_at IS NOT NULL AS opted_out
                              FROM waitlist_entries w JOIN customers c ON c.id = w.customer_id
                              ORDER BY w.queued_at, w.id""").fetchall()
            admin_ready = conn.execute("SELECT to_regclass('admin_actions') IS NOT NULL AS ready").fetchone()["ready"]
            cases = pending_reviews(conn) if admin_ready else []
            manual_audit = conn.execute(
                "SELECT action_id, attempt_id, action, reason, result, recorded_at FROM admin_actions ORDER BY recorded_at DESC"
            ).fetchall() if admin_ready else []
    except UndefinedTable:
        st.info("The demo schema is empty. Use the confirmed reset in the sidebar to create the seed.")
        return
    except (PostgresError, KeyError):
        st.error("PostgreSQL is unavailable. Check DATABASE_URL and the local service.")
        return

    audit = None
    try:
        with mongo_call_runs() as collection:
            audit = list(collection.find().sort("_id", 1))
    except (PyMongoError, OSError, KeyError, ValueError):
        st.warning("MongoDB is unavailable. Booking data is still available, and a workflow result will report any audit write issue.")

    current_ids = {v["visit_id"] for v in visits}
    handoffs = ([{"_id": str(case["attempt_id"]), "visit_id": case["visit_id"], "handoff": case["result"]["handoff"]}
                 for case in cases] if admin_ready else
                [doc for doc in (audit or []) if doc["visit_id"] in current_ids and doc["handoff"].get("required")])
    handoffs.sort(key=lambda doc: doc["handoff"]["priority"] != "urgent")
    for col, (label, count) in zip(st.columns(5), (
        ("Visits", len(visits)), ("Technicians", technicians), ("Waitlisted", sum(w["status"] == "waiting" for w in waitlist)),
        ("Confirmed", sum(v["dispatch_ready"] for v in visits)),
        ("Pending review attempts", len(handoffs) if admin_ready or audit is not None else "—"),
    )):
        col.metric(label, count)

    call_tab, schedule_tab, queues_tab, audit_tab, admin_tab = st.tabs(
        ["Call simulator", "Technician schedule", "Waitlist & review", "Audit log", "Admin Operations"]
    )
    with call_tab:
        simulator(visits, open_nines)
    with schedule_tab:
        st.subheader("Technician schedule")
        st.caption("All seeded appointment states · Times in Asia/Kolkata")
        for col, (status, color) in zip(st.columns(4), STATUS_COLORS.items()):
            col.badge(status.title(), color=color)
        rows = [{"Visit": v["visit_id"], "Technician": v["technician"], "Date": v["service_date"], "Time": window(v),
                 "Mock customer": v["customer"], "Status": v["status"].title(), "Dispatch ready": v["dispatch_ready"],
                 "Review reason": v["review_reason"]} for v in visits]
        st.dataframe(rows, hide_index=True)
    with queues_tab:
        st.subheader("Waitlist")
        st.dataframe(waitlist, hide_index=True)
        st.subheader("Human review queue")
        st.caption("One row per flagged attempt. A visit can have several attempts.")
        if admin_ready or audit is not None:
            if handoffs:
                st.dataframe([{"Attempt": doc["_id"], "Visit": doc["visit_id"], **doc["handoff"]} for doc in handoffs], hide_index=True)
            else:
                st.info("No human reviews for the current seed.")
    with audit_tab:
        st.subheader("Call audit log")
        if audit is not None:
            archived = st.checkbox("Include archived attempts from earlier seeds")
            visible = [doc for doc in audit if archived or doc["visit_id"] in current_ids]
            if visible:
                selected = st.selectbox("Audit attempt", range(len(visible)), format_func=lambda index: (
                    f"Visit #{visible[index]['visit_id']} · {visible[index]['_id']}"
                ))
                doc = visible[selected]
                with st.expander("Transcript"):
                    transcript(doc["transcript"])
                with st.expander("Extraction, decisions and audit JSON"):
                    st.json(doc, expanded=False)
            else:
                st.info("No saved call attempts in this view.")
        if admin_ready:
            st.subheader("Manual action audit")
            if manual_audit:
                entries = {str(row["action_id"]): row for row in manual_audit}
                key = st.selectbox("Manual action", entries, format_func=lambda id_: (
                    f"Visit #{entries[id_]['result']['visit_id']} · {entries[id_]['action'].title()} · {id_}"
                ))
                entry = entries[key]
                st.write(entry["reason"])
                st.caption(f"Source attempt {entry['attempt_id']} · {entry['recorded_at']}")
                with st.expander("Booking changes"):
                    st.json(entry["result"], expanded=False)
            else:
                st.info("No manual actions have been recorded.")
    with admin_tab:
        if result := st.session_state.get("admin_result"):
            st.success(f"Recorded {result['action']} for visit #{result['visit_id']}.")
        if admin_ready:
            admin_panel(cases, visits)
        else:
            st.info("Run python -m repairflow init-admin to enable review resolution without resetting the demo.")


if __name__ == "__main__":
    main()
