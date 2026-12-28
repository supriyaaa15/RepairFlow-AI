"""Install and seed only the RepairFlow demo or disposable test schema."""

import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from psycopg import sql

from .storage import DEMO_SCHEMA

SCHEMA_SQL = Path(__file__).resolve().parents[1] / "sql" / "schema.sql"
ADMIN_SQL = SCHEMA_SQL.with_name("admin_actions.sql")
HISTORY_TABLES = ("workflow_attempts", "admin_actions")
SEED_TABLES = (*HISTORY_TABLES, "call_responses", "visits", "waitlist_entries", "technician_slots", "technicians", "customers")


def seed_database(conn, schema, service_date, *, reset=False):
    if schema != DEMO_SCHEMA and not re.fullmatch(r"repairflow_test_[0-9a-f]{32}", schema):
        raise ValueError("Seeding is restricted to RepairFlow schemas")

    with conn.transaction():
        conn.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(schema)))
        conn.execute(sql.SQL("SET LOCAL search_path TO {}").format(sql.Identifier(schema)))
        conn.execute(SCHEMA_SQL.read_text(encoding="utf-8"))
        conn.execute(ADMIN_SQL.read_text(encoding="utf-8"))
        seeded_date = conn.execute("SELECT min(service_date) AS day FROM ONLY technician_slots").fetchone()["day"]
        if reset:
            tables = sql.SQL(", ").join(sql.SQL("ONLY {}.{}").format(sql.Identifier(schema), sql.Identifier(table))
                                        for table in SEED_TABLES if table not in HISTORY_TABLES)
            conn.execute(sql.SQL("TRUNCATE {} RESTRICT").format(tables))
        elif seeded_date is not None:
            if seeded_date != service_date:
                raise ValueError("Mock data is for a different day. Use seed --reset to refresh the demo.")
            return False

        customers = [
            conn.execute("INSERT INTO customers (name, language) VALUES (%s, %s) RETURNING id",
                         (f"Mock customer {number:02}", "hi" if number % 2 else "en")).fetchone()["id"]
            for number in range(1, 15)
        ]
        technicians = [
            conn.execute("INSERT INTO technicians (name) VALUES (%s) RETURNING id",
                         (f"Mock technician {number}",)).fetchone()["id"]
            for number in range(1, 4)
        ]
        slots = [
            conn.execute("""INSERT INTO technician_slots (technician_id, service_date, start_hour)
                            VALUES (%s, %s, %s) RETURNING id""",
                         (technician_id, service_date, hour)).fetchone()["id"]
            for hour in range(9, 14) for technician_id in technicians
        ]
        with conn.cursor() as cursor:
            cursor.executemany(
                "INSERT INTO visits (customer_id, service_date, slot_id) VALUES (%s, %s, %s)",
                [(customer_id, service_date, slot_id) for customer_id, slot_id in zip(customers[:10], slots[:10])],
            )
            queued_at = datetime.combine(service_date - timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc)
            preferences = ([9, 12], [9, 13], [10, 12], [11, 13])
            cursor.executemany(
                """INSERT INTO waitlist_entries
                       (customer_id, service_date, acceptable_hours, auto_book_consent, queued_at)
                   VALUES (%s, %s, %s, true, %s)""",
                [(customer_id, service_date, hours, queued_at + timedelta(minutes=index))
                 for index, (customer_id, hours) in enumerate(zip(customers[10:], preferences))],
            )
        return True
