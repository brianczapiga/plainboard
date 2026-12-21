"""Signed workflow runs on repository sources, including runs without a pull request."""

import hashlib
import hmac
import json

import pytest
from test_issues import source
from test_signals import tick


def deliver(client, src, payload, *, opt_in=True, secret=None):
    kind = src["kind"]
    url = f"/api/v1/issue-sources/{src['id']}/{kind}"
    body = json.dumps(payload).encode()
    signature = hmac.new((secret or src["secret"]).encode(), body, hashlib.sha256).hexdigest()
    headers = {f"x-{kind}-event": "workflow_run"}
    if kind == "github":
        headers["x-hub-signature-256"] = "sha256=" + signature
    else:
        headers["x-gitea-signature"] = signature
    return client.post(url + ("?pipelines=true" if opt_in else ""), content=body, headers=headers).status_code


def failed(**fields):
    run = {"id": 234, "run_number": 17, "status": "completed", "conclusion": "failure", "head_branch": "main",
           "event": "push", "head_sha": "a" * 40, **fields}
    return {"action": "completed", "repository": {"full_name": "o/r"}, "workflow": {"name": "Build"}, "workflow_run": run}


@pytest.mark.parametrize("kind", ["github", "gitea"])
def test_signed_failure_without_a_pr_reaches_people_once(client, project, kind):
    base = f"/api/projects/{project['id']}"
    instance = "https://git.example.com/sub"
    if kind == "gitea":
        client.put("/api/settings", json={"values": {"gitea_instances": [instance]}})
    src = source(client, project["id"], kind=kind, repo="o/r", pulls=True, base_url=instance if kind == "gitea" else "")
    assert client.put(base + "/issue-settings", json={"manager_notifications": "off"}).is_success
    payload = failed(html_url="https://unrelated.example/run")
    assert deliver(client, src, payload, secret="wrong") == 401
    assert deliver(client, src, payload, opt_in=False) == 204
    for ignored in [failed(conclusion="success"), failed(conclusion="cancelled"), failed(status="in_progress"),
                    failed(id=None),
                    {**payload, "repository": {"full_name": "other/repo"}}, {}, {"workflow_run": []}]:
        assert deliver(client, src, ignored) == 204
    assert client.get(base + "/signals").json()["total"] == 0
    assert deliver(client, src, payload) == deliver(client, src, payload) == 204
    item, = client.get(base + "/signals").json()["items"]
    assert item["category"] == "pipeline" and item["severity"] == "error"
    assert "Build" in item["title"] and "main" in item["title"]
    body = client.get(f"{base}/signals/{item['id']}").json()["body"]
    link = "https://github.com/o/r/actions/runs/234" if kind == "github" else instance + "/o/r/actions/runs/234"
    assert link in body and "unrelated" not in body and "aaaaaaa" in body
    assert tick(client) == 0
    assert client.get(base + "/tasks").json() == []
    assert client.get(base + "/runs").json() == []


def test_scheduled_failure_respects_inbox_only_delivery(client, project):
    base = f"/api/projects/{project['id']}"
    src = source(client, project["id"], kind="github", repo="o/r")
    assert client.put(base + "/issue-settings", json={"manager_notifications": "inbox"}).is_success
    assert deliver(client, src, failed(event="schedule", conclusion="timed_out")) == 204
    assert tick(client) == 1
    assert client.get(base + "/runs").json() == []


def test_runnerless_pipeline_failure_stays_visible_without_a_turn(request, monkeypatch):
    monkeypatch.setenv("PLAINBOARD_RUNNERLESS", "true")
    client = request.getfixturevalue("client")
    pid = request.getfixturevalue("project")["id"]
    src = source(client, pid, kind="github", repo="o/r")
    assert deliver(client, src, failed()) == 204
    assert tick(client) == 0
    assert client.get(f"/api/projects/{pid}/signals").json()["total"] == 1
    assert client.get(f"/api/projects/{pid}/runs").json() == []


def test_ordinary_errors_still_wake_when_pipeline_notifications_are_off(client, project):
    from conftest import idle, wait_for
    from test_flow import runner
    from test_signals import make_key, send

    pid = project["id"]
    src = source(client, pid, kind="github", repo="o/r")
    assert client.put(f"/api/projects/{pid}/issue-settings", json={"manager_notifications": "off"}).is_success
    assert deliver(client, src, failed()) == 204
    send(client, make_key(client, pid), title="Disk full", severity="error", category="pipeline", dedupe_key=f"workflow-run:{src['id']}:234")
    assert tick(client) == 1
    wait_for(lambda: idle(client, pid) and runner(client).specs)
    prompt = runner(client).specs[-1].prompt
    assert "Disk full" in prompt and "Build failed" not in prompt


def test_default_notification_wakes_once_for_a_failed_run(client, project):
    from conftest import idle, wait_for
    from test_flow import runner

    pid = project["id"]
    src = source(client, pid, kind="github", repo="o/r")
    assert deliver(client, src, failed()) == 204
    assert tick(client) == 1
    wait_for(lambda: idle(client, pid) and runner(client).specs)
    assert "Build failed" in runner(client).specs[-1].prompt
    assert deliver(client, src, failed()) == 204
    assert tick(client, 20) == 0
    assert len(runner(client).specs) == 1


def test_only_suppress_a_failure_already_visible_on_a_matching_pr(client, project):
    from test_issues import pulls_transport, tick as sync

    pid = project["id"]
    base = f"/api/projects/{pid}"
    src = source(client, pid, kind="github", repo="o/r", pulls=True)
    client.app_ref.state.issues.transport = pulls_transport([], {"checks": "failure"})
    payload = failed(event="pull_request", pull_requests=[{"number": 8}], head_sha="abc")
    assert deliver(client, src, payload) == 204  # before the first sync
    assert client.get(base + "/signals").json()["total"] == 1
    sync(client)
    pr, = client.get(base + "/issues?kind=pull").json()["items"]
    assert pr["pull"]["checks"] == "failure"
    payload["workflow_run"]["id"] = 235
    assert deliver(client, src, payload) == 204
    assert client.get(base + "/signals").json()["total"] == 1
    payload["workflow_run"]["head_sha"] = "def"
    assert deliver(client, src, payload) == 204
    assert client.get(base + "/signals").json()["total"] == 2


def test_off_suppresses_pipeline_reminders_and_expiry_notes(client, project):
    from test_docs import db
    from test_flow import manager_of
    from test_signals import inbox_of

    from plainboard.services.signals import turn_counts

    pid = project["id"]
    base = f"/api/projects/{pid}"
    manager = manager_of(client, pid)["id"]
    src = source(client, pid, kind="github", repo="o/r")
    assert client.put(base + "/issue-settings", json={"manager_notifications": "off"}).is_success
    before = inbox_of(client, manager)
    assert deliver(client, src, failed()) == 204
    assert tick(client) == 0
    assert db(client, lambda s: turn_counts(s, pid)) == ({}, [])
    tick(client, 25 * 60)
    assert inbox_of(client, manager) == before
    assert client.get(base + "/signals").json()["total"] == 1
    tick(client, 31 * 24 * 60)
    assert client.get(base + "/signals").json()["total"] == 0
    assert inbox_of(client, manager) == before


def test_revoking_a_key_keeps_its_signals_separate_from_workflows(client, project):
    from test_signals import send

    pid = project["id"]
    base = f"/api/projects/{pid}"
    src = source(client, pid, kind="github", repo="o/r")
    key = client.post(base + "/signal-keys", json={"label": "nightly"}).json()
    send(client, key["key"], title="Disk full", severity="error", dedupe_key=f"workflow-run:{src['id']}:234")
    assert client.delete(f"{base}/signal-keys/{key['id']}").is_success
    assert deliver(client, src, failed()) == 204
    items = client.get(base + "/signals").json()["items"]
    assert len(items) == 2 and any(item["title"] == "Disk full" for item in items)
