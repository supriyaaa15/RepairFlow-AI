import json
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import Mock

import streamlit as st
from streamlit.testing.v1 import AppTest

from repairflow import storage, workflow
from test_workflow import extraction


def test_dashboard_presets_and_scoped_reset(pg, call_runs, monkeypatch):
    conn, schema, day = pg
    connect = storage.postgres_connection
    responses = {
        "Actually, I will not be home": extraction(intent="confirm"),
        "Come sometime after lunch, maybe": extraction(preferred_time_text="after lunch, maybe"),
        "The washer leaks. Landmark: Blue Gate. Please come at 9 AM.": extraction(
            appliance_problem="washer leaks", landmark="Blue Gate", preferred_time_text="9 AM"),
        "The washer has a burning smell": extraction(),
        "How much will the repair cost?": extraction(intent="question"),
        "Do not call me again": extraction(),
    }
    model = Mock()
    model.invoke.side_effect = lambda prompt: responses[json.loads(prompt["customer_data"])["message"]]
    graph = workflow.build_workflow(postgres=lambda: connect(schema), mongo=lambda: nullcontext(call_runs),
                                    extractor=model)
    monkeypatch.setattr(storage, "postgres_connection", lambda: connect(schema))
    monkeypatch.setattr(storage, "mongo_call_runs", lambda: nullcontext(call_runs))
    monkeypatch.setattr(storage, "DEMO_SCHEMA", schema)
    monkeypatch.setattr(workflow, "build_workflow", lambda **_: graph)
    st.cache_resource.clear()

    def count(table):
        return conn.execute(f"SELECT count(*) AS n FROM {table}").fetchone()["n"]

    app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "app.py"), default_timeout=30).run()

    def click(label):
        next(button for button in app.button if button.label == label).click().run()
        assert not app.exception

    expected = ["invalid_key", "no_answer", "clarification_required", "clarification_required",
                "slot_unavailable", "human_review", "faq_abstained", "opted_out"]
    assert not app.exception
    assert [metric.value for metric in app.metric] == ["10", "3", "4", "0", "0"]
    for index, (preset, outcome) in enumerate(zip(app.selectbox(key="preset").options[1:], expected), 1):
        selected = app.selectbox(key="visit").value
        app.selectbox(key="preset").set_value(preset).run()
        assert app.selectbox(key="visit").value == selected
        app.selectbox(key="visit").set_value(index).run()
        assert app.selectbox(key="visit").value == index
        click("Run workflow")
        result = app.session_state["result"]
        assert result["decision"]["outcome"] == outcome
        assert any(f"Visit #{index} · Mock customer {index:02} · Attempt" in c.value for c in app.caption)
        saved = call_runs.find_one({"_id": result["attempt_id"]})
        assert saved["visit_id"] == index and saved["decisions"][-1]["outcome"] == outcome
        if index == 1:
            first_attempt = result["attempt_id"]
            click("Run workflow")
            assert app.session_state["result"]["attempt_id"] == first_attempt
        app.run()
        assert count("workflow_attempts") == index
        if index == 7:
            app.selectbox(key="visit").set_value(1).run()
            assert "result" not in app.session_state
            assert not next(b for b in app.button if b.label == "Run workflow").disabled
            assert not any("Visit #7 · Mock customer 07 · Attempt" in c.value for c in app.caption)
            assert count("workflow_attempts") == 7
        if index == 8:
            assert app.selectbox(key="visit").value == 8
            assert next(b for b in app.button if b.label == "Run workflow").disabled
            assert any("opted out of calls" in item.value for item in app.info)
    assert model.invoke.call_count == len(responses)
    assert [metric.value for metric in app.metric] == ["10", "3", "4", "0", "5"]
    assert conn.execute("SELECT count(*) AS n FROM visits WHERE status = 'review'").fetchone()["n"] == 4
    assert conn.execute("SELECT count(*) AS n FROM customers WHERE opted_out_at IS NOT NULL").fetchone()["n"] == 1

    app.run()
    app.selectbox(key="preset").set_value(app.selectbox(key="preset").options[7]).run()
    app.selectbox(key="visit").set_value(1).run()
    click("Run workflow")
    audit = call_runs.find_one({"_id": app.session_state["result"]["attempt_id"]})
    assert audit["visit_id"] == 1 and audit["decisions"][-1]["outcome"] == "faq_abstained"
    workflow.run_call(graph, 7, ["How much will the repair cost?"])
    app.run()
    assert app.metric[-1].label == "Pending review attempts" and app.metric[-1].value == "7"
    queue = next(table.value for table in app.dataframe if "Attempt" in table.value.columns)
    assert list(queue["Visit"]).count(7) == 2 and len(queue) == 7

    click("Reset demo seed")
    assert any("Confirm the scoped reset" in error.value for error in app.error)
    assert count("call_responses") > 0

    conn.execute("CREATE TABLE dashboard_reset_sentinel (value int)")
    try:
        conn.execute("INSERT INTO dashboard_reset_sentinel VALUES (42)")
        next(box for box in app.checkbox if box.label.startswith("I confirm")).check()
        click("Reset demo seed")
        assert any("Demo seed restored" in message.value for message in app.success)
        assert count("visits") == 10 and count("technicians") == 3 and count("waitlist_entries") == 4
        assert count("call_responses") == 0 and count("workflow_attempts") == 10
        assert conn.execute("SELECT DISTINCT status, service_date FROM visits").fetchall() == [
            {"status": "held", "service_date": day}]
        assert conn.execute("SELECT opted_out_at FROM customers WHERE opted_out_at IS NOT NULL").fetchall() == []
        assert conn.execute("SELECT * FROM dashboard_reset_sentinel").fetchone()["value"] == 42
        assert call_runs.count_documents({}) == 10
        assert [metric.value for metric in app.metric] == ["10", "3", "4", "0", "0"]

        new_visit = conn.execute("SELECT min(id) AS id FROM visits").fetchone()["id"]
        assert new_visit > 10
        replay = workflow.run_call(graph, 1, ["7"], attempt_id=first_attempt)
        assert replay["replayed"] and replay["decision"]["outcome"] == "invalid_key"
        conflict = workflow.run_call(graph, new_visit, ["7"], attempt_id=first_attempt)
        assert conflict["decision"]["outcome"] == "attempt_conflict"
        assert count("call_responses") == 0 and count("workflow_attempts") == 10
        assert call_runs.count_documents({}) == 10
    finally:
        conn.execute("DROP TABLE dashboard_reset_sentinel")
        st.cache_resource.clear()


def test_dashboard_review_action_updates_queue_and_audit(pg, call_runs, monkeypatch):
    conn, schema, _ = pg
    connect = storage.postgres_connection
    model = Mock()
    model.invoke.return_value = extraction(preferred_time_text="after lunch")
    graph = workflow.build_workflow(postgres=lambda: connect(schema), mongo=lambda: nullcontext(call_runs), extractor=model)
    workflow.run_call(graph, 1, ["3", "Come after lunch"])
    monkeypatch.setattr(storage, "postgres_connection", lambda: connect(schema))
    monkeypatch.setattr(storage, "mongo_call_runs", lambda: nullcontext(call_runs))
    app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "app.py"), default_timeout=30).run()
    assert not app.exception and app.metric[-1].value == "1"
    next(widget for widget in app.selectbox if widget.label == "Resolution action").set_value("confirm").run()
    next(widget for widget in app.text_area if widget.label == "Operator reason").set_value("Confirmed by mock customer")
    next(widget for widget in app.button if widget.label == "Apply resolution").click().run()
    assert not app.exception
    assert app.metric[-1].value == "0" and app.metric[-2].value == "1"
    assert any("Recorded confirm for visit #1" in message.value for message in app.success)
    app.run()
    assert conn.execute("SELECT count(*) AS n FROM admin_actions").fetchone()["n"] == 1
    assert call_runs.count_documents({"handoff.required": True}) == 1


def test_switching_review_cases_clears_draft_and_shows_only_allowed_actions(pg, call_runs, monkeypatch):
    conn, schema, _ = pg
    connect = storage.postgres_connection
    model = Mock()
    model.invoke.return_value = extraction(preferred_time_text="after lunch")
    graph = workflow.build_workflow(postgres=lambda: connect(schema), mongo=lambda: nullcontext(call_runs), extractor=model)
    booking = workflow.run_call(graph, 1, ["3", "Come after lunch"])["attempt_id"]
    informational = workflow.run_call(graph, 2, ["7", "7"])["attempt_id"]
    monkeypatch.setattr(storage, "postgres_connection", lambda: connect(schema))
    monkeypatch.setattr(storage, "mongo_call_runs", lambda: nullcontext(call_runs))
    app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "app.py"), default_timeout=30).run()

    def action():
        return next(widget for widget in app.selectbox if widget.label == "Resolution action")

    def reason():
        return next(widget for widget in app.text_area if widget.label == "Operator reason")

    assert app.selectbox(key="admin_attempt").value == booking
    action().set_value("confirm").run()
    reason().set_value("Draft for visit one")
    assert action().value == "confirm" and reason().value == "Draft for visit one"
    app.selectbox(key="admin_attempt").set_value(informational).run()
    assert not app.exception
    assert action().options == ["acknowledge"] and action().value is None
    assert reason().value == ""
    assert next(widget for widget in app.button if widget.label == "Apply resolution").disabled
    action().set_value("acknowledge").run()
    assert not next(widget for widget in app.button if widget.label == "Apply resolution").disabled
    app.selectbox(key="admin_attempt").set_value(booking).run()
    assert action().value is None and reason().value == ""
    assert conn.execute("SELECT count(*) AS n FROM admin_actions").fetchone()["n"] == 0
