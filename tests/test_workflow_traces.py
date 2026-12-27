"""Opt-in evidence capture using LangSmith's normal LangGraph tracing."""

import asyncio
import os
from contextlib import nullcontext
from uuid import uuid4

import pytest
from langchain_core.tracers.langchain import wait_for_all_tracers
from langsmith import Client, NotFoundError, tracing_context

from repairflow.storage import postgres_connection
from repairflow.workflow import build_workflow


def test_capture_workflow_traces(request, pg, call_runs):
    if not request.config.getoption("--live-groq"):
        pytest.skip("Run explicitly with --live-groq to capture remote traces")
    conn, schema, _ = pg
    client = Client()
    project_name = os.getenv("LANGSMITH_PROJECT") or "repairflow-ai"

    def postgres():
        return postgres_connection(schema)

    def inject_audit_failure():
        raise RuntimeError("Controlled mock failure in the MongoDB audit node")

    successful_run, failed_run = uuid4(), uuid4()
    success_attempt, failure_attempt = str(uuid4()), str(uuid4())
    with tracing_context(enabled=True, client=client, project_name=project_name, tags=["milestone-5", "mock-data"]):
        graph = build_workflow(postgres=postgres, mongo=lambda: nullcontext(call_runs))
        success = graph.invoke(
            {"visit_id": 1, "attempt_id": success_attempt, "responses": ["What is the inspection fee?"], "language": "en"},
            config={"run_id": successful_run, "run_name": "RepairFlow FAQ success"},
        )
        graph = build_workflow(postgres=postgres, mongo=inject_audit_failure)
        with pytest.raises(RuntimeError, match="Controlled mock failure in the MongoDB audit node"):
            graph.invoke(
                {"visit_id": 2, "attempt_id": failure_attempt, "responses": ["7"], "language": "en"},
                config={"run_id": failed_run, "run_name": "RepairFlow controlled audit failure"},
            )

    wait_for_all_tracers()
    client.flush(timeout=15)

    async def verify_remote():
        project = await client.aread_project(project_name=project_name)
        for run_id, label in ((successful_run, "success"), (failed_run, "failure")):
            for attempt in range(12):
                try:
                    run = await client.runs.retrieve(str(run_id), project_id=str(project.id),
                                                    selects=["ID", "TRACE_ID", "ERROR", "OUTPUTS"])
                    if run.error or run.outputs:
                        break
                except NotFoundError:
                    if attempt == 11:
                        raise
                await asyncio.sleep(1)
            if label == "success":
                assert not run.error and run.outputs["decision"]["outcome"] == "faq_answered"
            else:
                assert run.error and "Controlled mock failure" in str(run.error)
            response = await client.runs.get_url(str(run_id), project_id=str(project.id), trace_id=str(run.trace_id))
            print(f"Verified {label} trace {run_id}: {response.url}")

    assert success["decision"]["outcome"] == "faq_answered" and not success["audit_errors"]
    assert call_runs.count_documents({"_id": success_attempt}) == 1
    failed_sql = conn.execute("SELECT result FROM workflow_attempts WHERE attempt_id = %s", (failure_attempt,)).fetchone()
    assert failed_sql["result"]["decision"]["outcome"] == "invalid_key"
    assert call_runs.count_documents({"_id": failure_attempt}) == 0
    asyncio.run(verify_remote())
