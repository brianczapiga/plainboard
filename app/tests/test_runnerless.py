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
