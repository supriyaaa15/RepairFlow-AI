"""Seed the demo and display tomorrow's technician schedule."""

import argparse
import json
from pathlib import Path

from dotenv import load_dotenv

from .scheduling import tomorrow
from .seed import seed_database
from .storage import DEMO_SCHEMA, human_handoffs, mongo_call_runs, postgres_connection

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    seed = commands.add_parser("seed", help="Seed the isolated demo schema for tomorrow")
    seed.add_argument("--reset", action="store_true", help="Replace mock SQL data in repairflow_demo")
    commands.add_parser("schedule", help="Show tomorrow's bookings grouped by technician")
    commands.add_parser("handoffs", help="List saved human review cases in MongoDB")
    call = commands.add_parser("call", help="Simulate a call using mock customer replies")
    call.add_argument("--response", action="append", nargs="?", required=True, help="Repeat per turn; omit the value for no answer")
    call.add_argument("--language", choices=("en", "hi"), default="en", help="Language of the simulated agent")
    call.add_argument("--visit-id", type=int, help="Persist the attempt for this demo visit; omit for a preview")
    args = parser.parse_args()
    load_dotenv(ROOT / ".env")
    if args.command == "call":
        from .simulation import save_attempt, simulate_call

        attempt = simulate_call(args.response, language=args.language)
        print(json.dumps(attempt, indent=2))
        if args.visit_id is not None:
            failures = save_attempt(args.visit_id, attempt)
            if failures:
                parser.exit(1, "\n".join(failures) + "\n")
        return
    if args.command == "handoffs":
        with mongo_call_runs() as collection:
            for case in human_handoffs(collection):
                print(f"Visit {case['visit_id']} | {case['handoff'].get('reason', 'Review required')}")
        return

    with postgres_connection() as conn:
        if args.command == "seed":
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
                      f"{row['customer']} | {readiness}{reason}")


if __name__ == "__main__":
    main()
