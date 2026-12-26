"""Milestone 1 service checks using read-only queries and mock inputs."""

import argparse
import asyncio
import os
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter
from typing import Literal
from uuid import uuid4

from dotenv import load_dotenv


def check_postgres():
    import psycopg
    from psycopg.conninfo import conninfo_to_dict

    url = os.environ["DATABASE_URL"]
    if url.lstrip().startswith("DATABASE_URL="):
        print("FAIL PostgreSQL: remove the duplicate DATABASE_URL= prefix from the value in .env")
        return False
    try:
        options = conninfo_to_dict(url)
    except psycopg.ProgrammingError:
        print("FAIL PostgreSQL: invalid connection string. Check URI syntax and percent-encode reserved characters.")
        return False
    if not options.get("dbname"):
        print("FAIL PostgreSQL: DATABASE_URL must explicitly name the intended database")
        return False

    with psycopg.connect(url, connect_timeout=5) as connection:
        connection.read_only = True
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_database() = %s", (options["dbname"],))
            if cursor.fetchone() != (True,):
                print("FAIL PostgreSQL: connected database differs from the requested database")
                return False
    print("PASS PostgreSQL: authenticated read-only query against the requested database")


def check_mongo():
    from pymongo import MongoClient

    with MongoClient(os.environ["MONGODB_URI"], serverSelectionTimeoutMS=5000) as client:
        client.admin.command("ping")
    print("PASS MongoDB: ping")


def check_groq():
    started = perf_counter()
    from langchain_core.prompts import ChatPromptTemplate
    from langchain_groq import ChatGroq
    from langsmith import tracing_context
    from pydantic import BaseModel, ConfigDict

    print(f"Groq SDK imports completed in {perf_counter() - started:.1f}s", flush=True)

    class SmokeResponse(BaseModel):
        model_config = ConfigDict(extra="forbid")

        intent: Literal["confirm", "reschedule"]
        appliance: Literal["refrigerator", "washing_machine"]
        landmark: str
        start_hour: int

    prompt = ChatPromptTemplate.from_messages([
        ("system", "Extract the repair visit intent and appliance category. "
         "Copy the landmark exactly and give the start hour in 24-hour time."),
        ("human", "{reply}"),
    ])
    model = ChatGroq(
        model=os.getenv("GROQ_MODEL") or "openai/gpt-oss-20b",
        temperature=0,
        timeout=20,
        max_retries=0,
    )
    chain = prompt | model.with_structured_output(SmokeResponse, method="json_schema", strict=True)
    examples = (
        ("English", "I confirm the refrigerator visit at 10 AM. Landmark: Blue Gate.",
         SmokeResponse(intent="confirm", appliance="refrigerator", landmark="Blue Gate", start_hour=10)),
        ("Romanized Hindi", "Washing machine ki visit ka time badal kar dopahar 3 baje kar dijiye. Landmark: Green Gate.",
         SmokeResponse(intent="reschedule", appliance="washing_machine", landmark="Green Gate", start_hour=15)),
    )
    with tracing_context(enabled=False):
        for language, reply, expected in examples:
            if chain.invoke({"reply": reply}) != expected:
                print(f"FAIL Groq: {language} fields differed from the expected mock result")
                return False
            print(f"PASS Groq: {language} structured output")
    return True


async def check_langsmith():
    from langsmith import Client, NotFoundError
    from langsmith.utils import LangSmithNotFoundError

    client = Client(timeout_ms=5000, auto_batch_tracing=False)
    project_name = os.getenv("LANGSMITH_PROJECT") or "repairflow-ai"
    run_id = uuid4()
    now = datetime.now(timezone.utc)
    client.create_run(
        name="repairflow-milestone-1-smoke",
        run_type="chain",
        inputs={"case": "mock_setup_ping"},
        outputs={"status": "ok"},
        id=run_id,
        start_time=now,
        end_time=now,
        project_name=project_name,
    )
    for attempt in range(6):
        try:
            project = await client.aread_project(project_name=project_name)
            run = await client.runs.retrieve(
                str(run_id), project_id=str(project.id), start_time=now, selects=["OUTPUTS"]
            )
        except (LangSmithNotFoundError, NotFoundError):
            if attempt == 5:
                raise
            await asyncio.sleep(1)
        else:
            if run.outputs != {"status": "ok"}:
                print("FAIL LangSmith: the saved trace did not contain the expected mock result")
                return False
            print(f"PASS LangSmith: mock trace written and read ({run_id})")
            return


def failure_hint(service, error):
    # Never return raw exception text, URLs, or response bodies.
    kind = type(error).__name__
    if isinstance(error, ImportError):
        return "SDK import failed. Run pip check in the project .venv."
    if service == "postgres":
        message = str(error).casefold()
        if "database" in message and "does not exist" in message:
            return "The requested database does not exist on the configured server."
        if getattr(error, "sqlstate", None) in {"28000", "28P01"} or "authentication failed" in message:
            return "Authentication failed. Check the PostgreSQL role and password in .env."
        if "no pg_hba.conf entry" in message:
            return "The server rejected this connection under its authentication rules."
        if kind == "OperationalError":
            return "Could not connect. Check the PostgreSQL host, port, and server status."
    if service == "mongo":
        if kind in {"ConfigurationError", "InvalidURI"}:
            return "Check the format and connection options in MONGODB_URI."
        if kind in {"ServerSelectionTimeoutError", "ConnectionFailure", "NetworkTimeout"}:
            return "Could not reach MongoDB. Check the Compose service and MONGODB_URI."
        if getattr(error, "code", None) in {13, 18}:
            return "MongoDB rejected the credentials or permissions for this connection."
    cause = error.__cause__ or error.__context__
    response = getattr(cause, "response", None)
    status = getattr(error, "status_code", None) or getattr(response, "status_code", None)
    if status in {401, 403} or kind in {"AuthenticationError", "LangSmithAuthError", "PermissionDeniedError"}:
        if service == "langsmith" and status == 403:
            return "HTTP 403 Forbidden. Check the LangSmith API key, workspace access, and regional endpoint."
        return "Service rejected access. Check the API key and its workspace or model access."
    if status == 429 or kind in {"RateLimitError", "LangSmithRateLimitError"}:
        return "Service rate limit reached. Retry after the quota resets."
    if kind in {"APITimeoutError", "APIConnectionError", "LangSmithConnectionError"}:
        return "The provider request timed out or could not connect. Check network access."
    if service == "groq":
        if status in {400, 404, 422}:
            return "Groq rejected the model or structured-output request. Check GROQ_MODEL and its availability."
        if kind in {"OutputParserException", "ValidationError"}:
            return "Groq returned a response that could not be validated against the schema."
    if service == "langsmith" and kind in {"LangSmithNotFoundError", "NotFoundError"}:
        return "The mock trace was not visible after retries. Check the workspace, project, and endpoint."
    return "Unexpected failure. Rerun this service with --only to isolate it."


def main():
    load_dotenv(Path(__file__).with_name(".env"))
    checks = {
        "postgres": ("DATABASE_URL", check_postgres),
        "mongo": ("MONGODB_URI", check_mongo),
        "groq": ("GROQ_API_KEY", check_groq),
        "langsmith": ("LANGSMITH_API_KEY", lambda: asyncio.run(check_langsmith())),
    }
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--only", choices=checks, help="Run a single service check")
    selected = parser.parse_args().only
    success = True
    for name in (selected,) if selected else checks:
        key, check = checks[name]
        if not os.getenv(key, "").strip():
            print(f"BLOCKED {name}: set {key} in the local .env file")
            success = False
            continue
        print(f"Checking {name}...", flush=True)
        try:
            if check() is False:
                success = False
        except KeyboardInterrupt:
            print(f"INTERRUPTED {name}: stopped by user. Run --only to check any remaining service.")
            return 130
        except Exception as error:
            print(f"FAIL {name} ({type(error).__name__}): {failure_hint(name, error)}")
            success = False
    return 0 if success else 1


if __name__ == "__main__":
    raise SystemExit(main())
