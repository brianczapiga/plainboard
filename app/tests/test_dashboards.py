"""Dashboards (#217): the spec, its versions and drafts, sources, rights and the watcher that fills them."""

import json
from datetime import timedelta

import pytest
from conftest import agents_by_slug, idle, wait_for
from test_permissions import as_friend, friend, sign_in

from conftest import ADMIN_PASSWORD

SCRIPT = 'echo "{\\"cpu\\": $FILTER_HOST}"'
SPEC = {
    "filters": [{"key": "host", "type": "select", "options": [{"value": "1"}, {"value": "2"}], "default": "1"}],
    "tabs": [
        {
            "title": "Server",
            "blocks": [
                {"id": "cpu", "type": "kpi", "title": "CPU", "w": 3, "source": "load", "path": "cpu", "options": {"spark": True}},
                {"id": "tickets", "type": "tickets", "source": "open"},
                {"id": "deploy", "type": "action", "options": {"action_id": 1}},
            ],
        }
    ],
    "sources": {"load": {"kind": "script", "command": SCRIPT, "interval": 60}, "open": {"kind": "plainboard", "query": "ticket_counts"}, "note": {"kind": "static", "data": {"text": "hi"}}},
}


def tool(client, pid: int, name: str, args: dict) -> str:
    manager = agents_by_slug(client, pid)["manager"]
    assert client.post(f"/api/agents/{manager['id']}/messages", json={"text": f"TOOL {name} {json.dumps(args)}"}).status_code == 202
    wait_for(lambda: idle(client, pid))
    messages = client.get(f"/api/agents/{manager['id']}/conversation").json()["messages"]
    return [m["meta"]["result"] for m in messages if m["kind"] == "tool" and "result" in m["meta"]][-1]


def runner(client):
    return client.app_ref.state.runner


def tick(client) -> None:
    client.portal.call(client.app_ref.state.dashboards.tick)


def values(client, pid: int, did: int, **filters) -> dict:
    params = {"filters": json.dumps(filters)} if filters else {}
    resp = client.get(f"/api/projects/{pid}/dashboards/{did}/values", params=params)
    assert resp.status_code == 200, resp.text
    return resp.json()["sources"]


def test_the_spec_is_checked_kept_in_versions_and_patched(client, project):
    pid = project["id"]
    bad = {"tabs": [{"title": "A", "blocks": [{"id": "x", "type": "kpi", "source": "nope"}]}]}
    resp = client.post(f"/api/projects/{pid}/dashboards", json={"name": "Bad", "spec": bad})
    assert resp.status_code == 400 and "no source nope" in resp.text
    resp = client.post(f"/api/projects/{pid}/dashboards", json={"name": "Twice", "spec": {"tabs": [{"title": "A", "blocks": [{"id": "x", "type": "kpi"}, {"id": "x", "type": "list"}]}]}})
    assert resp.status_code == 400 and "twice" in resp.text
    resp = client.post(f"/api/projects/{pid}/dashboards", json={"name": "Odd", "spec": {"tabs": [{"title": "A", "blocks": [{"id": "x", "type": "pacman"}]}]}})
    assert resp.status_code == 400

    d = client.post(f"/api/projects/{pid}/dashboards", json={"name": "Server", "spec": SPEC}).json()
    assert d["version"] == 1 and d["spec"]["sources"]["load"]["command"] == SCRIPT and d["draft"] is None  # a person's scripts apply at once
    assert "w" not in d["spec"]["tabs"][0]["blocks"][1]  # defaults are left out
    changed = {**SPEC, "history": True}
    assert client.patch(f"/api/projects/{pid}/dashboards/{d['id']}", json={"spec": changed, "name": "Servers"}).json()["version"] == 2
    versions = client.get(f"/api/projects/{pid}/dashboards/{d['id']}/versions").json()
    assert [v["version"] for v in versions] == [2, 1]
    assert client.post(f"/api/projects/{pid}/dashboards/{d['id']}/versions/1/restore").json()["spec"].get("history") is None
    assert client.get(f"/api/projects/{pid}/dashboards").json()[0] | {"updated_at": None} == {
        "id": d["id"], "project_id": pid, "name": "Servers", "version": 3, "created_by": "Admin", "updated_at": None, "has_draft": False,
    }  # fmt: skip

    from plainboard.services import dashboards as dash_service
    from plainboard.services.errors import ServiceError

    patched = dash_service.patch(SPEC, [
        {"op": "upsert_block", "block": {"id": "mem", "type": "progress", "source": "load", "path": "mem"}, "after": "cpu"},
        {"op": "upsert_block", "block": {"id": "cpu", "type": "kpi", "title": "Load"}},
        {"op": "remove_block", "id": "deploy"},
        {"op": "upsert_source", "id": "x", "source": {"kind": "static", "data": 1}},
        {"op": "set", "key": "history", "value": True},
    ])  # fmt: skip
    assert [b["id"] for b in patched["tabs"][0]["blocks"]] == ["cpu", "mem", "tickets"] and patched["tabs"][0]["blocks"][0]["title"] == "Load"
    assert patched["sources"]["x"] == {"kind": "static", "data": 1} and patched["history"] is True and "x" not in SPEC["sources"]
    with pytest.raises(ServiceError):
        dash_service.patch(SPEC, [{"op": "remove_block", "id": "none"}])


def test_an_agents_new_script_waits_as_a_draft_and_other_changes_apply_at_once(client, project):
    pid = project["id"]
    result = tool(client, pid, "save_dashboard", {"name": "Server", "spec": SPEC, "summary": "first"})
    assert "draft" in result
    d = client.get(f"/api/projects/{pid}/dashboards").json()[0]
    assert d["has_draft"] is True
    full = client.get(f"/api/projects/{pid}/dashboards/{d['id']}").json()
    assert full["spec"] == {} and full["draft"]["spec"]["sources"]["load"]["command"] == SCRIPT and full["draft"]["by"] == "Manager"
    drafted = client.get(f"/api/projects/{pid}/dashboards/{d['id']}/values", params={"draft": True}).json()["sources"]
    assert "runs once the draft is applied" in drafted["load"]["error"] and drafted["note"]["data"] == {"text": "hi"}
    tick(client)
    assert not [s for s in runner(client).job_specs if "PLAINBOARD_DASHBOARD_SCRIPT" in s.env]  # nothing of a draft runs

    assert client.post(f"/api/projects/{pid}/dashboards/{d['id']}/draft/apply").json()["spec"]["sources"]["load"]["command"] == SCRIPT
    # A change without a new script applies at once, as a new version; one with a changed script waits.
    assert "saved as version" in tool(client, pid, "save_dashboard", {"id": d["id"], "patch": [{"op": "upsert_block", "block": {"id": "md", "type": "markdown", "options": {"text": "x"}}}]})
    assert "draft" in tool(client, pid, "save_dashboard", {"id": d["id"], "patch": [{"op": "upsert_source", "id": "load", "source": {"kind": "script", "command": "rm -rf /"}}]})
    full = client.get(f"/api/projects/{pid}/dashboards/{d['id']}").json()
    assert full["spec"]["sources"]["load"]["command"] == SCRIPT and full["draft"]["spec"]["sources"]["load"]["command"] == "rm -rf /"
    assert any(b["id"] == "md" for b in full["draft"]["spec"]["tabs"][0]["blocks"])
    assert client.post(f"/api/projects/{pid}/dashboards/{d['id']}/draft/discard").json()["draft"] is None
    assert "Spec: {" in tool(client, pid, "get_dashboard", {"id": d["id"]})
    assert f"{d['id']}: Server" in tool(client, pid, "list_dashboards", {})


def test_viewers_see_members_refresh_only_owners_change(client, project):
    pid = project["id"]
    d = client.post(f"/api/projects/{pid}/dashboards", json={"name": "Server", "spec": SPEC}).json()
    olga, ben = friend(client, "olga"), friend(client, "ben")
    assert client.put(f"/api/projects/{pid}/members/{olga['id']}", json={"role": "viewer"}).status_code == 200
    assert client.put(f"/api/projects/{pid}/members/{ben['id']}", json={"role": "member"}).status_code == 200
    as_friend(client, "olga")
    assert client.get(f"/api/projects/{pid}/dashboards/{d['id']}").status_code == 200
    assert client.get(f"/api/projects/{pid}/dashboards/{d['id']}/values").status_code == 200
    assert client.post(f"/api/projects/{pid}/dashboards/{d['id']}/refresh", json={}).status_code == 403
    as_friend(client, "ben")
    assert client.post(f"/api/projects/{pid}/dashboards/{d['id']}/refresh", json={}).status_code == 202
    assert client.patch(f"/api/projects/{pid}/dashboards/{d['id']}", json={"name": "X"}).status_code == 403
    assert client.post(f"/api/projects/{pid}/dashboards", json={"name": "X"}).status_code == 403
    assert client.post(f"/api/projects/{pid}/dashboards/{d['id']}/share").status_code == 403
    sign_in(client, "admin", ADMIN_PASSWORD)


def test_the_watcher_fills_what_is_looked_at_shares_fetches_and_keeps_the_last_values_on_errors(client, project):
    pid = project["id"]
    fake = runner(client)
    fake.scripts[SCRIPT] = (0, '{"cpu": 1}')
    d = client.post(f"/api/projects/{pid}/dashboards", json={"name": "Server", "spec": {**SPEC, "history": False}}).json()
    tick(client)
    assert not [s for s in fake.job_specs if "PLAINBOARD_DASHBOARD_SCRIPT" in s.env]  # nobody looks: nothing runs

    first = values(client, pid, d["id"])
    assert first["note"]["data"] == {"text": "hi"} and first["load"]["interval"] == 60
    wait_for(lambda: values(client, pid, d["id"])["load"]["data"] == {"cpu": 1})
    wait_for(lambda: values(client, pid, d["id"])["open"]["data"] is not None)
    assert values(client, pid, d["id"])["open"]["data"]["backlog"] == 0
    jobs = [s for s in fake.job_specs if "PLAINBOARD_DASHBOARD_SCRIPT" in s.env]
    assert len(jobs) == 1 and jobs[0].env["FILTER_HOST"] == "1" and jobs[0].workspace.endswith("/_dashboards")
    assert jobs[0].id not in fake.jobs  # its log is gone at once

    tick(client)  # not due again yet, and two pages with the same filters are one fetch
    values(client, pid, d["id"], host="1")
    tick(client)
    assert len([s for s in fake.job_specs if "PLAINBOARD_DASHBOARD_SCRIPT" in s.env]) == 1

    fake.scripts[SCRIPT] = (3, "")
    assert client.post(f"/api/projects/{pid}/dashboards/{d['id']}/refresh", json={"source": "load"}).status_code == 202
    wait_for(lambda: values(client, pid, d["id"])["load"]["error"])
    failed = values(client, pid, d["id"])["load"]
    assert failed["data"] == {"cpu": 1} and "exit code 3" in failed["error"] and failed["error_at"]

    values(client, pid, d["id"], host="2")  # other filters: their own fetch
    wait_for(lambda: [s for s in fake.job_specs if s.env.get("FILTER_HOST") == "2"])
    assert "load" in tool(client, pid, "get_values", {"dashboard_id": d["id"], "block": "cpu"})


def test_history_of_chart_sources_is_kept_while_it_is_on_and_thinned(client, project):
    from plainboard.db import sessionmaker
    from plainboard.models import DashboardPoint, utcnow
    from plainboard.services import dashboards as dash_service
    from sqlalchemy import select

    pid = project["id"]
    runner(client).scripts[SCRIPT] = (0, '{"cpu": 7}')
    d = client.post(f"/api/projects/{pid}/dashboards", json={"name": "Server", "spec": {**SPEC, "history": True}}).json()
    tick(client)  # history on: the chart's source is kept fresh while nobody looks, the others are not
    wait_for(lambda: client.get(f"/api/projects/{pid}/dashboards/{d['id']}/history/load", params={"path": "cpu"}).json()["points"])
    point = client.get(f"/api/projects/{pid}/dashboards/{d['id']}/history/load", params={"path": "cpu"}).json()["points"][0]
    assert point["value"] == 7.0
    assert client.get(f"/api/usage").json()["projects"][0]["dashboards"] > 0

    async def thin():
        async with sessionmaker()() as s:
            old = utcnow() - timedelta(days=10)
            for minute in (1, 2, 3):
                s.add(DashboardPoint(dashboard_id=d["id"], source="load", params="", at=old.replace(minute=minute), grain=0, data={"cpu": minute}, size=10))
            await s.commit()
            assert await dash_service.thin(s) == 2
            kept = (await s.scalars(select(DashboardPoint).where(DashboardPoint.at < utcnow() - timedelta(days=7)))).all()
            assert [(p.data, p.grain) for p in kept] == [({"cpu": 3}, 1)]

    client.portal.call(thin)


def test_the_read_only_link_hides_commands_and_buttons_and_limits_calls(client, project):
    from plainboard.api import dashboards as api

    pid = project["id"]
    d = client.post(f"/api/projects/{pid}/dashboards", json={"name": "Server", "spec": SPEC}).json()
    token = client.post(f"/api/projects/{pid}/dashboards/{d['id']}/share").json()["share_token"]
    client.cookies.clear()
    shared = client.get(f"/api/public/dashboards/{token}").json()
    assert shared["name"] == "Server" and shared["spec"]["sources"]["load"] == {"kind": "script", "interval": 60}
    assert [b["id"] for b in shared["spec"]["tabs"][0]["blocks"]] == ["cpu", "tickets"]
    assert shared["values"]["sources"]["note"]["data"] == {"text": "hi"}
    assert client.get("/api/public/dashboards/wrong").status_code == 404
    api._calls.clear()
    codes = [client.get(f"/api/public/dashboards/{token}").status_code for _ in range(api.PUBLIC_CALLS + 1)]
    assert codes[-1] == 429 and codes[-2] == 200
    api._calls.clear()
    sign_in(client, "admin", ADMIN_PASSWORD)
    assert client.delete(f"/api/projects/{pid}/dashboards/{d['id']}/share").status_code == 204
    client.cookies.clear()
    assert client.get(f"/api/public/dashboards/{token}").status_code == 404
    sign_in(client, "admin", ADMIN_PASSWORD)


def test_sources_read_json_paths_script_output_and_refuse_private_addresses(client):
    from plainboard.schemas import DashboardSource
    from plainboard.services import dashboard_sources as sources

    data = {"items": [{"n": 1, "tags": {"a": 2}}, {"n": 3}], "x y": 4}
    assert sources.jsonpath(data, "$.items[*].n") == [1, 3]
    assert sources.jsonpath(data, "$.items[0].tags['a']") == 2
    assert sources.jsonpath(data, "items[-1]") == {"n": 3}
    assert sources.jsonpath(data, "$['x y']") == 4 and sources.jsonpath(data, "$.none") is None
    with pytest.raises(sources.SourceError):
        sources.jsonpath(data, "$..n")

    assert sources.parse('{"a": 1}\x1e8\x1e', 0, 30) == {"a": 1}
    for text, code, said in (("\x1e0\x1ewent wrong", 2, "exit code 2: went wrong"), ("\x1e0\x1e", 124, "within 30 s"), ("\x1e300000\x1e", 0, "more than 256 KB"), ("hello\x1e5\x1e", 0, "no JSON")):
        with pytest.raises(sources.SourceError, match=said):
            sources.parse(text, code, 30)

    async def check(url: str, allow: bool) -> str:
        try:
            await sources.check_host(url, allow)
        except sources.SourceError as exc:
            return str(exc)
        return ""

    assert "private" in client.portal.call(check, "http://127.0.0.1:8080/x", False)
    assert "private" in client.portal.call(check, "http://10.1.2.3/", False)
    assert client.portal.call(check, "http://127.0.0.1:8080/x", True) == ""
    assert "Only http" in client.portal.call(check, "file:///etc/passwd", False)
    with pytest.raises(ValueError):
        DashboardSource.model_validate({"kind": "http", "url": "ftp://x"})
