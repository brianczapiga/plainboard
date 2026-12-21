import pytest

from plainboard.config import get_config


def test_runnerless_meta_does_not_probe_the_builtin_runner(client, monkeypatch):
    monkeypatch.setenv("PLAINBOARD_RUNNERLESS", "true")
    get_config.cache_clear()

    async def unexpected_probe():
        raise AssertionError("Runnerless installations should not probe the built-in runner")

    monkeypatch.setattr(client.app_ref.state.runner, "providers", unexpected_probe)
    response = client.get("/api/meta")
    assert response.status_code == 200
    meta = response.json()
    assert meta["runnerless"] is True
    assert meta["runner_ok"] is False
    assert meta["providers"] == []


def test_runnerless_is_opt_in(client):
    response = client.get("/api/meta")
    assert response.status_code == 200
    assert response.json()["runnerless"] is False
    assert response.json()["runner_ok"] is True


def test_runnerless_mcp_uses_the_board_without_dispatching(request, monkeypatch):
    from test_mcp_server import call, make_token, mcp

    monkeypatch.setenv("PLAINBOARD_RUNNERLESS", "true")
    client = request.getfixturevalue("client")
    project = request.getfixturevalue("project")
    token = make_token(client)

    init = mcp(client, token, "initialize", {
        "protocolVersion": "2025-11-25", "capabilities": {},
        "clientInfo": {"name": "external-agent", "version": "1"},
    }).json()["result"]
    assert "your own agent harness" in init["instructions"]
    tools = {tool["name"] for tool in mcp(client, token, "tools/list").json()["result"]["tools"]}
    assert tools.isdisjoint({"chat", "start_ticket", "wait_for_reply"})
    assert {"list_projects", "create_ticket", "update_ticket"} <= tools

    async def unexpected_handoff(*args):
        raise AssertionError("A runnerless status change must not dispatch the ticket")

    monkeypatch.setattr(client.app_ref.state.runs, "hand_ticket", unexpected_handoff)
    assert call(client, token, "create_ticket", project=project["slug"], title="External work")[0]
    assert not call(client, token, "start_ticket", project=project["slug"], number=1)[0]
    assert call(client, token, "update_ticket", project=project["slug"], number=1, status="in_progress")[0]
    ticket, = client.get(f"/api/projects/{project['id']}/tasks").json()
    assert ticket["status"] == "in_progress"


@pytest.fixture
def runnerless_project(request, monkeypatch):
    monkeypatch.setenv("PLAINBOARD_RUNNERLESS", "true")
    client = request.getfixturevalue("client")
    return client, request.getfixturevalue("project")["id"]


def test_runnerless_keeps_triage_without_notifying_or_waking_agents(runnerless_project):
    from test_docs import db
    from test_flow import manager_of, runner
    from test_issues import pulls_transport, source, tick
    from test_signals import inbox_of, make_key, send, tick as signal_tick

    client, pid = runnerless_project
    state = client.app_ref.state
    base = f"/api/projects/{pid}"
    manager = manager_of(client, pid)
    assert manager["enabled"]
    before = inbox_of(client, manager["id"])
    state.issues.transport = pulls_transport([], {"checks": "failure"})
    source(client, pid, kind="github", repo="o/r", pulls=True)
    key = make_key(client, pid)
    cookies = dict(client.cookies)
    client.cookies.clear()
    send(client, key, title="Nightly build failed", severity="error")
    client.cookies.update(cookies)
    assert tick(client) == signal_tick(client) == 0
    assert client.get(base + "/signals").json()["total"] == 1
    assert client.get(base + "/issues/count").json()["attention"] == 2
    pull, = client.get(base + "/issues?kind=pull").json()["items"]
    assert pull["pull"]["checks"] == "failure"
    assert client.post(f"{base}/issues/{pull['id']}/take-over").json()["issue"]["id"] == pull["id"]
    assert inbox_of(client, manager["id"]) == before
    db(client, lambda s: state.runs.request_wake(s, manager["id"]))
    assert client.get(base + "/runs").json() == []
    assert not runner(client).specs


def test_runnerless_rejects_explicit_turns_before_changing_tickets(runnerless_project):
    from test_flow import manager_of

    client, pid = runnerless_project
    manager = manager_of(client, pid)
    base = f"/api/projects/{pid}"
    task = client.post(base + "/tasks", json={"title": "External work", "status": "backlog"}).json()
    url = f"/api/tasks/{task['id']}"
    assert client.post(url + "/start").status_code == 409
    assert client.get(url).json()["status"] == "backlog"
    assert client.post(f"/api/agents/{manager['id']}/messages", json={"text": "Hello"}).status_code == 409
    assert client.post(base + "/questions", json={"text": "Hello"}).status_code == 409
    assert client.patch(url, json={"status": "in_progress"}).status_code == 200
    assert client.get(base + "/runs").json() == []
    assert client.app_ref.state.runs._dispatcher is None
    assert client.app_ref.state.cleanup._task is not None  # retention goes on


def test_runnerless_leaves_due_schedules_pending(runnerless_project):
    from test_flow import manager_of

    client, pid = runnerless_project
    base = f"/api/projects/{pid}"
    assert not client.app_ref.state.runs.runners.accepts(pid)
    schedule = client.post(base + "/schedules", json={
        "name": "Report", "agent_id": manager_of(client, pid)["id"], "prompt": "Report",
        "kind": "once", "run_at": "2020-01-01T12:00:00",
    }).json()
    assert schedule["next_run_at"]
    assert client.portal.call(client.app_ref.state.scheduler.tick) == 0
    assert schedule in client.get(base + "/schedules").json()
    assert client.get(base + "/runs").json() == []


def test_runnerless_assistants_can_store_messages_without_answering(runnerless_project):
    from test_docs_assistant import ask as ask_docs, shop
    from test_support import ask, make, post

    client, pid = runnerless_project
    shop(client, pid)
    assert ask_docs(client, "handbook", "Payments?")[0] == 409
    key = make(client, pid)["key"]
    assert ask(client, key, "Hello").status_code == 409
    messages = [{"id": "1", "author": "ann", "text": "Hello"}]
    assert post(client, key, "thread", messages).status_code == 409
    assert post(client, key, "thread", messages, answer=False).json()["stored"] == 1
    assert not client.app_ref.state.runner.specs
