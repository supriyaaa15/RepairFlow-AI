"""Database connections and call audit writes."""

import os
from contextlib import contextmanager

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from pymongo import MongoClient

DEMO_SCHEMA = "repairflow_demo"


@contextmanager
def postgres_connection(schema=DEMO_SCHEMA):
    with psycopg.connect(
        os.environ["DATABASE_URL"], connect_timeout=5, autocommit=True, row_factory=dict_row
    ) as conn:
        conn.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
        yield conn


@contextmanager
def mongo_call_runs():
    with MongoClient(os.environ["MONGODB_URI"], serverSelectionTimeoutMS=5000) as client:
        yield client.get_default_database(default="repairflow").call_runs


def record_call_response(conn, event_id, attempt_id, visit_id, kind, *, keypad_value=None, reason=None):
    return conn.execute(
        """INSERT INTO call_responses (event_id, attempt_id, visit_id, response_kind, keypad_value, reason)
           VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (event_id) DO NOTHING""",
        (event_id, attempt_id, visit_id, kind, keypad_value, reason),
    ).rowcount == 1


def save_call_run(collection, attempt_id, visit_id, *, transcript, extractions, decisions, handoff=None):
    """Write one complete attempt snapshot. Retrying the same snapshot is safe."""
    document = {
        "_id": str(attempt_id),
        "visit_id": visit_id,
        "transcript": transcript,
        "extractions": extractions,
        "decisions": decisions,
        "handoff": handoff or {"required": False},
    }
    collection.replace_one({"_id": document["_id"]}, document, upsert=True)


def human_handoffs(collection):
    return collection.find({"handoff.required": True})
