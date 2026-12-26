"""Seed the demo and display tomorrow's technician schedule."""

import argparse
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
    args = parser.parse_args()
    load_dotenv(ROOT / ".env")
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
