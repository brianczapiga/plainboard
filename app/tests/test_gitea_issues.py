"""Gitea issue sources exercise the same watcher, outbox and triage as GitHub."""

import hashlib
import hmac
import json

import httpx

from plainboard.config import get_config
from test_issues import source, tick

SERVER = "https://git.example.org/team"
SHA = "a" * 40


def test_gitea_server_and_credentials_are_bound_to_the_source(client, project, monkeypatch):
    config = get_config()
    monkeypatch.setattr(config, "gitea_servers", SERVER + "/, https://other.example.org")
    pid = project["id"]
    base = f"/api/projects/{pid}/issue-sources"
    assert client.get(base + "/gitea-servers").json() == [SERVER, "https://other.example.org"]
    client.patch(f"/api/projects/{pid}", json={"github_token": "github-only"})
    calls = []

    def handle(request):
        calls.append((request.url.host, request.headers.get("authorization")))
        return httpx.Response(200, json=[])

    client.app_ref.state.issues.transport = httpx.MockTransport(handle)
    for server, repo in [("https://unknown.example.org", "o/r"), (SERVER, "../r"), (SERVER, "o/..")]:
        assert client.post(base, json={"kind": "gitea", "server": server, "repo": repo, "token": "secret"}).status_code == 422
    assert not calls
    source(client, pid, kind="gitea", server=SERVER, repo="o/r")
    tick(client)
    assert calls == [("git.example.org", None)] * 2
    monkeypatch.setattr(config, "gitea_servers", "https://other.example.org")
    tick(client, 5)
    assert len(calls) == 2
    assert "not enabled" in client.get(base).json()[0]["last_error"]


def test_gitea_pull_reviews_actions_comments_webhook_and_outbox(client, project, monkeypatch):
    monkeypatch.setattr(get_config(), "gitea_servers", SERVER)
    pid = project["id"]
    base = f"/api/projects/{pid}"
    paths, writes = [], []
    result = "failure"
    pr = {"number": 8, "title": "Fix", "state": "open", "updated_at": "2026-12-02T10:00:00Z"}

    def handle(request):
        assert request.url.host == "git.example.org"
        assert request.headers["authorization"] == "token source-token"
        if request.url.path == "/team/api/v1/user":
            return httpx.Response(200, json={"login": "triage"})
        path = request.url.path.removeprefix("/team/api/v1/repos/o/r")
        paths.append(path)
        if request.method == "POST":
            writes.append((path, json.loads(request.content)))
            return httpx.Response(201, json={"id": 900})
        if path == "/issues":
            if request.url.params["page"] == "1":
                return httpx.Response(200, json=[{**pr, "pull_request": {"merged": False}}],
                                      headers={"Link": '<https://other.example.org/page2>; rel="next"'})
            return httpx.Response(200, json=[{"number": 7, "title": "Bug", "pull_request": None}])
        if path == "/issues/comments":
            return httpx.Response(200, json=[{"id": 31, "body": "Problem", "issue_url": SERVER + "/o/r/issues/7"}])
        if path == "/pulls":
            return httpx.Response(200, json=[{**pr, "head": {"ref": "fix", "sha": SHA}, "base": {"ref": "main"}}])
        if path == "/pulls/8/reviews":
            return httpx.Response(200, json=[{"id": 55, "state": "REQUEST_CHANGES", "body": "Please test"}])
        if path == f"/commits/{SHA}/status":
            return httpx.Response(200, json={"total_count": 1, "state": "success"})
        if path == "/actions/runs":
            assert request.url.params["head_sha"] == SHA
            run = {"id": 1, "path": "ci.yaml", "head_sha": SHA, "status": "completed", "conclusion": "failure"}
            return httpx.Response(200, json={"workflow_runs": [run, {**run, "id": 2, "conclusion": result}]})
        raise AssertionError(path)

    client.app_ref.state.issues.transport = httpx.MockTransport(handle)
    src = source(client, pid, kind="gitea", server=SERVER, repo="o/r", token="source-token", pulls=True)
    assert src["token_login"] == "triage" and "source-token" not in json.dumps(src)
    assert src["webhook_url"].endswith("/gitea")
    tick(client)
    assert not client.get(base + "/issue-sources").json()[0]["last_error"]
    (issue,) = client.get(base + "/issues").json()["items"]
    assert issue["source_kind"] == "gitea" and issue["comment_count"] == 1
    (pull,) = client.get(base + "/issues?kind=pull&filter=attention").json()["items"]
    url = f"{base}/issues/{pull['id']}"
    assert pull["pull"]["checks"] == "failure"
    assert "Please test" in client.get(url).json()["comments"][0]["body"]
    assert client.post(f"{base}/issues/{issue['id']}/reply", json={"body": "Thanks"}).status_code == 201
    assert not writes
    result = "success"
    hook = f"/api/v1/issue-sources/{src['id']}/gitea"
    headers = {"X-Gitea-Event": "pull_request", "X-Gitea-Signature": "bad"}
    assert client.post(hook, content=b"{}", headers=headers).status_code == 401
    headers["X-Gitea-Signature"] = hmac.new(src["secret"].encode(), b"{}", hashlib.sha256).hexdigest()
    assert client.post(hook, content=b"{}", headers=headers).status_code == 204
    tick(client, 1)
    assert writes == [("/issues/7/comments", {"body": "Thanks"})]
    detail = client.get(url).json()
    assert detail["pull"]["checks"] == "success" and len(detail["comments"]) == 1
    assert detail["attention_since"] and detail["task_id"] is None


async def test_gitea_commit_status_without_actions_and_write_payloads(monkeypatch):
    from plainboard.services.gitea_issues import Gitea
    from plainboard.services.issues import checks_state

    monkeypatch.setattr(get_config(), "gitea_servers", SERVER)
    writes = []

    def handle(request):
        path = request.url.path.removeprefix("/team/api/v1/repos/o/r")
        if path == "/actions/runs":
            return httpx.Response(404)
        if path == f"/commits/{SHA}/status":
            return httpx.Response(200, json={"state": "error", "total_count": 1})
        writes.append((request.method, path, json.loads(request.content)))
        return httpx.Response(200, json={"state": "closed"})

    async with Gitea(SERVER, "source-token", httpx.MockTransport(handle)) as host:
        runs, _ = await host.checks("o/r", SHA)
        assert checks_state(runs) == "failure"
        await host.assign("o/r", "7", "triage")
        await host.close("o/r", "7")
        await host.close("o/r", "8", pull=True)
    assert writes == [
        ("POST", "/issues/7/assignees", {"assignees": ["triage"]}),
        ("PATCH", "/issues/7", {"state": "closed"}),
        ("PATCH", "/pulls/8", {"state": "closed"}),
    ]
