"""Database connections and call audit writes."""

import os
from contextlib import contextmanager

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from pymongo import MongoClient, ReturnDocument

DEMO_SCHEMA = "repairflow_demo"


class CallAuditConflict(ValueError):
    """An existing audit identifier was reused for different data."""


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
    values = (attempt_id, visit_id, kind, keypad_value, reason)
    inserted = conn.execute(
        """INSERT INTO call_responses (event_id, attempt_id, visit_id, response_kind, keypad_value, reason)
           VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (event_id) DO NOTHING""",
        (event_id, *values),
    ).rowcount == 1
    if not inserted:
        existing = conn.execute(
            """SELECT attempt_id, visit_id, response_kind, keypad_value, reason
               FROM call_responses WHERE event_id = %s""",
            (event_id,),
        ).fetchone()
        if existing is None or tuple(existing.values()) != values:
            raise CallAuditConflict("Call event ID already belongs to a different response")
    return inserted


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
    stored = collection.find_one_and_update(
        {"_id": document["_id"]}, {"$setOnInsert": document}, upsert=True, return_document=ReturnDocument.AFTER
    )
    if stored != document:
        raise CallAuditConflict("Call attempt ID already belongs to a different snapshot")


def human_handoffs(collection):
    return collection.find({"handoff.required": True})


def has_pending_urgent_review(conn, visit_id):
    ready = conn.execute("SELECT to_regclass('admin_actions') IS NOT NULL AS ready").fetchone()["ready"]
    unresolved = ("AND NOT EXISTS (SELECT 1 FROM admin_actions m WHERE m.attempt_id = a.attempt_id)"
                  if ready else "")
    return conn.execute(
        """SELECT EXISTS (
             SELECT 1 FROM workflow_attempts a WHERE a.visit_id = %s
             AND a.result @> '{"handoff":{"required":true,"priority":"urgent"}}'
        """ + unresolved + ") AS pending",
        (visit_id,),
    ).fetchone()["pending"]
