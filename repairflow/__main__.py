"""Seed the demo and display tomorrow's technician schedule."""

import argparse
import json
from uuid import UUID
from pathlib import Path

from dotenv import load_dotenv

from .scheduling import tomorrow
from .seed import ADMIN_SQL, seed_database
from .storage import DEMO_SCHEMA, human_handoffs, mongo_call_runs, postgres_connection

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    seed = commands.add_parser("seed", help="Seed the isolated demo schema for tomorrow")
    seed.add_argument("--reset", action="store_true", help="Replace mock SQL data in repairflow_demo")
    commands.add_parser("schedule", help="Show tomorrow's bookings grouped by technician")
    commands.add_parser("handoffs", help="List saved human review cases in MongoDB")
    commands.add_parser("init-admin", help="Install the admin audit table in the existing demo schema")
    call = commands.add_parser("call", help="Simulate a call using mock customer replies")
    call.add_argument("--response", action="append", nargs="?", required=True, help="Repeat per turn; omit the value for no answer")
    call.add_argument("--language", choices=("en", "hi"), default="en", help="Language of the simulated agent")
    call.add_argument("--visit-id", type=int, help="Run the scheduling workflow for this demo visit; omit for a preview")
    call.add_argument("--attempt-id", type=UUID, help="Reuse this UUID to retry an identical workflow request")
    args = parser.parse_args()
    load_dotenv(ROOT / ".env")
    if args.command == "call":
        if args.visit_id is None:
            if args.attempt_id is not None:
                call.error("--attempt-id requires --visit-id")
            from .simulation import simulate_call

            attempt = simulate_call(args.response, language=args.language)
        else:
            from .workflow import build_workflow, run_call

            result = run_call(build_workflow(), args.visit_id, args.response, language=args.language, attempt_id=args.attempt_id)
            attempt = {key: result[key] for key in ("attempt_id", "visit_id", "transcript", "extractions", "decision",
                                                  "handoff", "execution", "replayed", "audit_errors") if key in result}
        print(json.dumps(attempt, indent=2))
        if attempt.get("execution", "committed") != "committed":
            return 1
        return
    if args.command == "handoffs":
        with mongo_call_runs() as collection:
            for case in human_handoffs(collection):
                print(f"Visit {case['visit_id']} | {case['handoff'].get('reason', 'Review required')}")
        return

    with postgres_connection() as conn:
        if args.command == "init-admin":
            if conn.execute("SELECT current_schema() AS name").fetchone()["name"] != DEMO_SCHEMA:
                parser.exit(1, "Seed the RepairFlow demo before installing the admin ledger.\n")
            conn.execute(ADMIN_SQL.read_text(encoding="utf-8"))
            print("Admin ledger ready.")
        elif args.command == "seed":
            service_date = tomorrow()
            try:
                created = seed_database(conn, DEMO_SCHEMA, service_date, reset=args.reset)
            except ValueError as error:
                parser.exit(1, f"{error}\n")
            print(f"Demo data for {service_date}: {'seeded' if created else 'already seeded'}")
        else:
            query = ROOT / "sql" / "tomorrow_schedule.sql"
            for row in conn.execute(query.read_text(encoding="utf-8")):
                readiness = "dispatch-ready" if row["dispatch_ready"] else row["status"]
                reason = f" ({row['review_reason']})" if row["review_reason"] else ""
                print(f"{row['technician']} | {row['starts_at']:%H:%M}-{row['ends_at']:%H:%M} | "
                      f"Visit {row['visit_id']} | {row['customer']} | {readiness}{reason}")


if __name__ == "__main__":
    raise SystemExit(main())
