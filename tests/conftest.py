import os
from pathlib import Path
from uuid import uuid4

import pytest
from dotenv import load_dotenv
from psycopg import sql
from pymongo import MongoClient

from repairflow.scheduling import tomorrow
from repairflow.seed import SEED_TABLES, seed_database
from repairflow.storage import postgres_connection


def pytest_addoption(parser):
    parser.addoption("--live-groq", action="store_true", help="Run the opt-in Groq extraction checks")


@pytest.fixture(scope="session", autouse=True)
def database_config():
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")


@pytest.fixture(autouse=True)
def local_test_tracing(request, monkeypatch, database_config):
    if not request.config.getoption("--live-groq"):
        monkeypatch.setenv("LANGSMITH_TRACING", "false")


@pytest.fixture
def pg():
    schema = f"repairflow_test_{uuid4().hex}"
    service_date = tomorrow()
    with postgres_connection(schema) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            seed_database(conn, schema, service_date)
            yield conn, schema, service_date
        finally:
            tables = sql.SQL(", ").join(sql.Identifier(schema, table) for table in SEED_TABLES)
            with conn.transaction():
                conn.execute(sql.SQL("DROP TABLE IF EXISTS {} RESTRICT").format(tables))
                conn.execute(sql.SQL("DROP SCHEMA {} RESTRICT").format(sql.Identifier(schema)))


@pytest.fixture
def call_runs():
    name = f"repairflow_test_{uuid4().hex}"
    with MongoClient(os.environ["MONGODB_URI"], serverSelectionTimeoutMS=5000) as client:
        collection = client[name].create_collection("call_runs")
        try:
            yield collection
        finally:
            collection.drop()
