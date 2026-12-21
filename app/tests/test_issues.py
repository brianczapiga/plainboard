"""Issues (#252): issues of GitHub and own systems, turned into linked tickets (services/issues.py). GitHub is mocked."""

import hashlib
import hmac
import json
from datetime import timedelta

import httpx
from conftest import idle, wait_for
from test_flow import chat, flow_events, manager_of, runner
from test_signals import bearer, inbox_of, manager_tool

API = "/api/v1/issues"


def tick(client, minutes: float = 0) -> int:
    from plainboard.models import utcnow

    async def run() -> int:
        return await client.app_ref.state.issues.tick(utcnow() + timedelta(minutes=minutes))

    return client.portal.call(run)


def source(client, pid: int, **body) -> dict:
    resp = client.post(f"/api/projects/{pid}/issue-sources", json=body)
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_a_bot_sends_issues_and_reads_back_replies_and_the_ticket_status(client, project):
    pid = project["id"]
    src = source(client, pid, kind="api", name="Discord")
    key = src["secret"]
    assert key.startswith("pbi_") and src["hint"] == key[-4:]
    assert client.get(f"/api/projects/{pid}/issue-sources").json()[0]["secret"] is None

    cookies = dict(client.cookies)
    client.cookies.clear()  # a bot has no login
    assert client.post(API, json={"external_id": "1", "title": "x"}).status_code == 401
    assert client.post(API, json={"external_id": "1", "title": "x"}, headers=bearer("pbi_nonsense")).status_code == 401
    assert client.post(API, json={"title": "x"}, headers=bearer(key)).status_code == 422
    made = client.post(API, json={"external_id": "d-1", "title": "Login broken", "body": "It fails", "author": "anna", "labels": ["bug"]}, headers=bearer(key))
    assert made.status_code == 201 and made.json()["created"] is True
    again = client.post(API, json={"external_id": "d-1", "title": "Login broken on mobile"}, headers=bearer(key))
    assert again.status_code == 200 and again.json() == {"id": made.json()["id"], "created": False}
    resp = client.post(f"{API}/d-1/comments", headers=bearer(key), data={"body": "Still happens", "author": "ben", "external_id": "c1"}, files=[("file", ("shot.png", b"\x89PNG\r\n\x1a\nxx", "image/png"))])
    assert resp.status_code == 201 and resp.json()["files"] == 1
    assert client.post(f"{API}/nope/comments", json={"body": "x"}, headers=bearer(key)).status_code == 404
    client.cookies.update(cookies)

    page = client.get(f"/api/projects/{pid}/issues").json()
    (item,) = page["items"]
    assert (item["title"], item["body"] if "body" in item else None, item["new"], item["comment_count"], item["labels"]) == ("Login broken on mobile", None, True, 1, ["bug"])
    assert page["counts"] == {"attention": 1, "new": 1, "open": 1, "linked": 0, "closed": 0}
    assert client.get(f"/api/projects/{pid}/issues/count").json() == {"attention": 1, "pull_attention": 0, "new": 1, "open": 1, "total": 1}
    detail = client.get(f"/api/projects/{pid}/issues/{item['id']}").json()
    assert detail["body"] == "It fails" and detail["comments"][0]["author"] == "ben" and detail["comments"][0]["attachments"][0]["filename"] == "shot.png"
    assert client.get(f"/api/projects/{pid}/issues?filter=new").json()["total"] == 0  # a person looked at it

    # Made a ticket: linked, with its text and files; later comments come to the ticket.
    task = client.post(f"/api/projects/{pid}/issues/{item['id']}/ticket", json={}).json()
    assert task["issue"]["id"] == item["id"] and task["issue"]["source_name"] == "Discord"
    full = client.get(f"/api/tasks/{task['id']}").json()
    assert "It fails" in full["description"] and "outside reporter" in full["description"] and [a["filename"] for a in full["attachments"]] == ["shot.png"]
    assert client.post(f"/api/projects/{pid}/issues/{item['id']}/ticket", json={}).status_code == 400
    client.cookies.clear()
    client.post(f"{API}/d-1/comments", json={"body": "Any news?", "author": "anna"}, headers=bearer(key))
    client.cookies.update(cookies)
    comments = client.get(f"/api/tasks/{task['id']}").json()["comments"]
    assert "Any news?" in comments[-1]["body"] and comments[-1]["author_kind"] == "system"

    # A person's reply and the ticket's status go back to the bot; no template reply while that is off.
    assert client.post(f"/api/projects/{pid}/issues/{item['id']}/reply", json={"body": "Looking into it"}).status_code == 201
    client.patch(f"/api/tasks/{task['id']}", json={"status": "in_progress"})
    tick(client)
    client.cookies.clear()
    events = client.get("/api/v1/issue-events", headers=bearer(key)).json()
    kinds = [(e["kind"], e.get("body"), (e.get("ticket") or {}).get("status")) for e in events["events"]]
    assert kinds == [("ticket", None, "backlog"), ("comment", "Looking into it", None), ("ticket", None, "in_progress")]
    assert all(e["issue_external_id"] == "d-1" for e in events["events"])
    assert client.get(f"/api/v1/issue-events?after={events['cursor']}", headers=bearer(key)).json() == {"events": [], "cursor": events["cursor"]}
    read = client.get(f"{API}/d-1", headers=bearer(key)).json()
    assert read["ticket"] == {"number": task["number"], "status": "in_progress"} and [c["outgoing"] for c in read["comments"]] == [False, False, True]
    client.cookies.update(cookies)
    assert client.get(f"/api/projects/{pid}/issues/{item['id']}").json()["comments"][-1]["sent"] is True

    # Template replies when the project wants them.
    put = client.put(f"/api/projects/{pid}/issue-settings", json={"auto_reply": True, "templates": {"done": "Fixed in {ticket}: {title}"}}).json()
    assert put["auto_reply"] and not put["manager_manages"] and put["templates"]["accepted"]
    client.patch(f"/api/tasks/{task['id']}", json={"status": "done"})
    tick(client)
    client.cookies.clear()
    later = client.get(f"/api/v1/issue-events?after={events['cursor']}", headers=bearer(key)).json()["events"]
    assert [e.get("body") for e in later if e["kind"] == "comment"] == [f"Fixed in #{task['number']}: Login broken on mobile"]
    client.cookies.update(cookies)


def gh_transport(calls: list, *, fail: bool = False):
    issues = [
        {"number": 7, "title": "Crash on start", "body": "Trace", "state": "open", "user": {"login": "octo"}, "html_url": "https://github.com/o/r/issues/7",
         "labels": [{"name": "bug"}], "assignees": [], "created_at": "2026-12-01T10:00:00Z", "updated_at": "2026-12-02T10:00:00Z"},
        {"number": 8, "title": "A pull request", "pull_request": {}, "state": "open", "updated_at": "2026-12-02T11:00:00Z"},
    ]  # fmt: skip
    comments = [
        {"id": 501, "issue_url": "https://api.github.com/repos/o/r/issues/7", "body": "Me too", "user": {"login": "cat"}, "html_url": "x", "created_at": "2026-12-02T12:00:00Z", "updated_at": "2026-12-02T12:00:00Z"},
        {"id": 502, "issue_url": "https://api.github.com/repos/o/r/issues/8", "body": "On the PR", "user": {"login": "cat"}, "created_at": "2026-12-02T12:00:00Z", "updated_at": "2026-12-02T12:00:00Z"},
    ]  # fmt: skip

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path, request.headers.get("if-none-match"), request.headers.get("authorization")))
        if fail:
            return httpx.Response(502, json={"message": "Bad gateway"})
        if request.method == "GET" and request.url.path == "/repos/o/r/issues":
            if request.headers.get("if-none-match") == '"i1"':
                return httpx.Response(304)
            return httpx.Response(200, json=issues, headers={"etag": '"i1"'})
        if request.method == "GET" and request.url.path == "/repos/o/r/issues/comments":
            if request.headers.get("if-none-match") == '"c1"':
                return httpx.Response(304)
            return httpx.Response(200, json=comments, headers={"etag": '"c1"'})
        if request.method == "POST" and request.url.path == "/repos/o/r/issues/7/comments":
            return httpx.Response(201, json={"id": 900, "html_url": "https://github.com/o/r/issues/7#c900"})
        if request.method == "GET" and request.url.path == "/user":
            return httpx.Response(200, json={"login": "plainboard-bot"})
        if request.method == "POST" and request.url.path == "/repos/o/r/issues/7/assignees":
            return httpx.Response(201, json={})
        return httpx.Response(404, json={"message": "Not Found"})

    return httpx.MockTransport(handle)


def test_one_closed_before_anyone_saw_it_is_not_new_in_the_counter_nor_the_list(client, project):
    """The menu's counter and the "New" list agree: a pull request merged before the user looked showed as 1 (#265)."""
    pid = project["id"]
    key = source(client, pid, kind="api", name="Bot")["secret"]
    for n in ("1", "2"):
        assert client.post(API, json={"external_id": n, "title": f"Issue {n}"}, headers=bearer(key)).status_code == 201
    assert client.post(API, json={"external_id": "2", "title": "Issue 2", "state": "closed"}, headers=bearer(key)).status_code == 200
    page = client.get(f"/api/projects/{pid}/issues?filter=all").json()
    assert {i["title"]: i["new"] for i in page["items"]} == {"Issue 1": True, "Issue 2": False} and page["counts"]["new"] == 1
    assert [i["title"] for i in client.get(f"/api/projects/{pid}/issues?filter=new").json()["items"]] == ["Issue 1"]
    assert client.get(f"/api/projects/{pid}/issues/count").json()["new"] == 1
    assert client.get(f"/api/projects/{pid}/issue-sources").json()[0]["new_count"] == 1


def test_github_is_read_with_etags_and_written_only_through_the_outbox(client, project):
    pid = project["id"]
    client.patch(f"/api/projects/{pid}", json={"github_token": "ghp_test"})
    src = source(client, pid, kind="github", repo="https://github.com/o/r")
    assert src["repo"] == "o/r" and src["webhook_url"].endswith(f"/api/v1/issue-sources/{src['id']}/github") and src["secret"].startswith("pbw_")
    calls: list = []
    watcher = client.app_ref.state.issues
    watcher.transport = gh_transport(calls)

    tick(client)
    (issue,) = client.get(f"/api/projects/{pid}/issues").json()["items"]  # the pull request is left out
    assert (issue["number"], issue["author"], issue["labels"], issue["comment_count"]) == ("7", "octo", ["bug"], 1)
    assert [(m, p) for m, p, *_ in calls] == [("GET", "/repos/o/r/issues"), ("GET", "/repos/o/r/issues/comments")]

    # Not due yet: nothing asked; due: asked with the ETags, nothing changed.
    calls.clear()
    tick(client, 1)
    assert calls == []
    tick(client, 3)
    assert [c[2] for c in calls] == ['"i1"', '"c1"']

    # GitHub down: recorded on the source, later tries wait longer, nothing else stops.
    watcher.transport = gh_transport(calls, fail=True)
    tick(client, 6)
    listed = client.get(f"/api/projects/{pid}/issue-sources").json()[0]
    assert "502" in listed["last_error"] and listed["issue_count"] == 1
    calls.clear()
    tick(client, 8)
    assert calls == []  # backing off

    # A reply goes out once GitHub is back; the manager may not reply while that is off.
    watcher.transport = gh_transport(calls)
    assert "manager_manages is off" in manager_tool(client, pid, f'TOOL reply_issue {{"issue_id": {issue["id"]}, "text": "hi"}}')
    client.post(f"/api/projects/{pid}/issues/{issue['id']}/reply", json={"body": "Thanks, on it"})
    client.put(f"/api/projects/{pid}/issue-settings", json={"manager_manages": True})
    assert "queued" in manager_tool(client, pid, f'TOOL assign_issue {{"issue_id": {issue["id"]}}}')
    calls.clear()
    tick(client, 30)
    posted = [(m, p) for m, p, *_ in calls if m == "POST" or p == "/user"]
    assert posted == [("POST", "/repos/o/r/issues/7/comments"), ("GET", "/user"), ("POST", "/repos/o/r/issues/7/assignees")]
    assert all(c[3] == "Bearer ghp_test" for c in calls)
    detail = client.get(f"/api/projects/{pid}/issues/{issue['id']}").json()
    assert detail["comments"][-1]["sent"] is True and detail["assignee"] == "plainboard-bot"

    # The webhook only makes the next read come at once, and only when signed.
    body = json.dumps({"action": "opened"}).encode()
    signature = "sha256=" + hmac.new(src["secret"].encode(), body, hashlib.sha256).hexdigest()
    client.cookies.clear()
    hook = f"/api/v1/issue-sources/{src['id']}/github"
    assert client.post(hook, content=body, headers={"x-github-event": "issues", "x-hub-signature-256": "sha256=00"}).status_code == 401
    assert client.post(hook, content=body, headers={"x-github-event": "issues", "x-hub-signature-256": signature, "content-type": "application/json"}).status_code == 204


def test_the_manager_hears_of_issues_in_bundles_and_makes_tickets_of_them(client, project):
    pid = project["id"]
    key = source(client, pid, kind="api", name="Helpdesk")["secret"]
    manager = manager_of(client, pid)
    fake = runner(client)
    wait_for(lambda: idle(client, pid))
    turns = len(fake.specs)
    cookies = dict(client.cookies)
    client.cookies.clear()
    for n in range(2):
        client.post(API, json={"external_id": f"h-{n}", "title": f"Question {n}", "body": "secret details", "author": "x"}, headers=bearer(key))
    client.cookies.update(cookies)

    assert tick(client) == 1
    (note,) = [t for t in inbox_of(client, manager["id"]) if t.startswith("Issues:")]
    assert "2 new" in note and "Question 0" in note and "secret details" not in note
    wait_for(lambda: idle(client, pid) and len(fake.specs) == turns + 1)  # new issues wake him
    client.cookies.clear()
    client.post(f"{API}/h-0/comments", json={"body": "more", "author": "x"}, headers=bearer(key))
    client.cookies.update(cookies)
    assert tick(client, 5) == 0  # gathers into the next bundle
    assert tick(client, 11) == 1
    assert "1 new comments on 1 issues without a ticket" in inbox_of(client, manager["id"])[-1]

    ids = [i["id"] for i in client.get(f"/api/projects/{pid}/issues").json()["items"]]
    listed = manager_tool(client, pid, "TOOL list_issues {}")
    assert "Question 1" in listed and "Helpdesk" in listed
    assert "secret details" in manager_tool(client, pid, f'TOOL get_issue {{"ids": [{ids[0]}]}}')
    made = manager_tool(client, pid, f'TOOL issue_to_ticket {{"issue_id": {ids[0]}, "labels": ["support"]}}')
    assert "linked to #" in made
    number = int(made.split("#")[1].split(" ")[0].rstrip("."))
    task = next(t for t in client.get(f"/api/projects/{pid}/tasks").json() if t["number"] == number)
    assert task["labels"] == ["support"] and task["issue"]["id"] == ids[0]

    assert "1 issues marked seen" in manager_tool(client, pid, f'TOOL dismiss_issues {{"ids": {json.dumps(ids)}}}')
    assert client.get(f"/api/projects/{pid}/issues/count").json() == {"attention": 1, "pull_attention": 0, "new": 0, "open": 2, "total": 2}


def test_a_wake_up_held_back_by_the_quiet_time_comes_later_while_the_note_is_unread(client, project):
    pid = project["id"]
    key = source(client, pid, kind="api", name="Helpdesk")["secret"]
    manager = manager_of(client, pid)
    fake = runner(client)
    wait_for(lambda: idle(client, pid))
    cookies = dict(client.cookies)

    def issue(n: int) -> None:
        client.cookies.clear()
        client.post(API, json={"external_id": f"q-{n}", "title": f"Question {n}"}, headers=bearer(key))
        client.cookies.update(cookies)

    issue(0)
    assert tick(client) == 1
    wait_for(lambda: idle(client, pid))
    turns = len(fake.specs)
    issue(1)
    assert tick(client, 11) == 1  # told, but within the quiet time: no turn yet
    assert tick(client, 25) == 0
    wait_for(lambda: idle(client, pid))
    assert len(fake.specs) == turns
    client.app_ref.state.issues._woken.clear()  # a restart: the held wake-up is kept on the note
    assert tick(client, 25) == 0
    tick(client, 31)
    wait_for(lambda: idle(client, pid) and len(fake.specs) == turns + 1)
    assert "Question 1" in fake.specs[-1].prompt
    assert tick(client, 40) == 0
    wait_for(lambda: idle(client, pid))
    assert len(fake.specs) == turns + 1  # once

    # Read meanwhile: no turn of its own any more.
    issue(2)
    assert tick(client, 45) == 1
    chat(client, manager["id"], "SAY ok")
    wait_for(lambda: idle(client, pid) and len(fake.specs) == turns + 2)
    tick(client, 70)
    wait_for(lambda: idle(client, pid))
    assert len(fake.specs) == turns + 2


def test_a_github_source_uses_its_own_token_which_is_never_shown(client, project):
    pid = project["id"]
    client.patch(f"/api/projects/{pid}", json={"github_token": "ghp_project"})
    calls: list = []
    watcher = client.app_ref.state.issues
    watcher.transport = gh_transport(calls)
    src = source(client, pid, kind="github", repo="o/r", token="ghp_own")
    assert (src["token_set"], src["token_login"]) == (True, "plainboard-bot") and "ghp_own" not in json.dumps(src)
    assert calls[-1][1:] == ("/user", None, "Bearer ghp_own")
    listed = client.get(f"/api/projects/{pid}/issue-sources").json()[0]
    assert listed["token_set"] and "ghp_own" not in json.dumps(listed)

    calls.clear()
    tick(client)
    assert calls and all(c[3] == "Bearer ghp_own" for c in calls)

    # A token GitHub refuses is not saved; removed, the project's token is used again.
    watcher.transport = gh_transport(calls, fail=True)
    refused = client.patch(f"/api/projects/{pid}/issue-sources/{src['id']}", json={"token": "ghp_bad"})
    assert refused.status_code == 422 and "ghp_bad" not in refused.text
    watcher.transport = gh_transport(calls)
    removed = client.patch(f"/api/projects/{pid}/issue-sources/{src['id']}", json={"token": ""}).json()
    assert (removed["token_set"], removed["token_login"]) == (False, "")
    calls.clear()
    tick(client)
    assert calls and all(c[3] == "Bearer ghp_project" for c in calls)
    api = source(client, pid, kind="api", name="Bot")
    assert client.patch(f"/api/projects/{pid}/issue-sources/{api['id']}", json={"token": "x"}).status_code == 422


def pulls_transport(calls: list, state: dict):
    """A repository with issue 7 and pull request 8; ``state`` changes what GitHub answers (merged, checks)."""

    def handle(request: httpx.Request) -> httpx.Response:
        path, etag = request.url.path, request.headers.get("if-none-match")
        calls.append((request.method, path, etag, request.content.decode() if request.method == "POST" else None))
        merged = state.get("merged")
        pr = {"number": 8, "title": "Add dark mode", "body": "Adds it", "state": "closed" if merged else "open", "user": {"login": "dev"}, "html_url": "https://github.com/o/r/pull/8",
              "labels": [], "assignees": [], "draft": False, "pull_request": {"merged_at": "2026-12-03T10:00:00Z" if merged else None},
              "created_at": "2026-12-01T10:00:00Z", "updated_at": "2026-12-03T10:00:00Z" if merged else "2026-12-02T11:00:00Z"}  # fmt: skip
        if path == "/repos/o/r/issues":
            return httpx.Response(200, json=[{"number": 7, "title": "Crash", "state": "open", "updated_at": "2026-12-02T10:00:00Z"}, pr], headers={"etag": f'"i{merged}"'})
        if path == "/repos/o/r/issues/comments":
            return httpx.Response(200, json=[{"id": state.get("comment", 502), "issue_url": "https://api.github.com/repos/o/r/issues/8", "body": "Looks good", "user": {"login": "cat"},
                                              "created_at": "2026-12-02T12:00:00Z", "updated_at": "2026-12-02T12:00:00Z"}], headers={"etag": '"c1"'})  # fmt: skip
        if path == "/repos/o/r/pulls":
            if etag == '"p1"':
                return httpx.Response(304)
            body = [] if merged else [{**pr, "head": {"ref": "dark-mode", "sha": "abc"}, "base": {"ref": "main"}}]
            return httpx.Response(200, json=body, headers={"etag": '"p1"'})
        if path == "/repos/o/r/pulls/8/reviews":
            return httpx.Response(200, json=[{"id": 70, "state": "APPROVED", "body": "", "user": {"login": "lead"}, "submitted_at": "2026-12-02T13:00:00Z"}])
        if path == "/repos/o/r/commits/abc/check-runs":
            checks = state.get("checks", "in_progress")
            if etag == f'"k{checks}"':
                return httpx.Response(304)
            run = {"status": "completed", "conclusion": checks} if checks in ("success", "failure") else {"status": "in_progress", "conclusion": None}
            return httpx.Response(200, json={"total_count": 1, "check_runs": [run]}, headers={"etag": f'"k{checks}"'})
        if request.method == "POST" and path == "/repos/o/r/issues/8/comments":
            return httpx.Response(201, json={"id": 901, "html_url": "x"})
        return httpx.Response(404, json={"message": "Not Found"})

    return httpx.MockTransport(handle)


def test_pull_requests_are_read_when_wanted_told_to_the_manager_and_taken_over_by_a_person(client, project):
    pid = project["id"]
    client.patch(f"/api/projects/{pid}", json={"github_token": "ghp_test"})
    manager = manager_of(client, pid)
    calls: list = []
    state: dict = {}
    client.app_ref.state.issues.transport = pulls_transport(calls, state)
    src = source(client, pid, kind="github", repo="o/r")
    assert src["pulls"] is False
    tick(client)
    assert client.get(f"/api/projects/{pid}/issues?kind=pull&filter=all").json()["total"] == 0  # off by default
    assert not any(p.startswith("/repos/o/r/pulls") for _, p, *_ in calls)

    assert client.patch(f"/api/projects/{pid}/issue-sources/{src['id']}", json={"pulls": True}).json()["pulls"] is True
    tick(client, 11)
    page = client.get(f"/api/projects/{pid}/issues?kind=pull").json()
    (pr,) = page["items"]
    assert (pr["kind"], pr["number"], pr["pull"]) == ("pull", "8", {"head": "dark-mode", "base": "main", "draft": False, "merged": False, "checks": "pending"})
    assert page["counts"]["open"] == 1 and [i["number"] for i in client.get(f"/api/projects/{pid}/issues").json()["items"]] == ["7"]
    assert client.get(f"/api/projects/{pid}/issues/count").json()["total"] == 2
    detail = client.get(f"/api/projects/{pid}/issues/{pr['id']}").json()
    assert [c["body"] for c in detail["comments"]] == ["Looks good", "**Review: approved**"]
    note = [t for t in inbox_of(client, manager["id"]) if "Pull requests:" in t][-1]
    assert "Add dark mode" in note and "Never write" in note

    assert client.get(f"/api/projects/{pid}/issues/count").json()["pull_attention"] == 1
    assert client.put(f"/api/projects/{pid}/issues/{pr['id']}/attention", json={"pending": False}).status_code == 204

    # The manager reads them but never writes to them (taking one over is his too: see the next test).
    client.put(f"/api/projects/{pid}/issue-settings", json={"manager_manages": True})
    assert "dark-mode into main" in manager_tool(client, pid, f'TOOL get_issue {{"ids": [{pr["id"]}]}}')
    assert "never write" in manager_tool(client, pid, f'TOOL reply_issue {{"issue_id": {pr["id"]}, "text": "hi"}}')
    assert "never write" in manager_tool(client, pid, f'TOOL assign_issue {{"issue_id": {pr["id"]}}}')
    assert "Add dark mode" in manager_tool(client, pid, 'TOOL list_issues {"kind": "pull"}')

    # Checks passing and the merge reach him as changes in the next bundles.
    state["checks"] = "success"
    tick(client, 22)
    assert f"Changed: {pr['id']} #8 checks passed." in inbox_of(client, manager["id"])[-1]
    assert client.get(f"/api/projects/{pid}/issues/{pr['id']}").json()["pull"]["checks"] == "success"

    assert client.get(f"/api/projects/{pid}/issues/count").json()["pull_attention"] == 0
    state["checks"] = "failure"
    tick(client, 25)
    assert client.get(f"/api/projects/{pid}/issues/count").json()["pull_attention"] == 1

    state["checks"] = "success"
    tick(client, 28)
    assert client.get(f"/api/projects/{pid}/issues/count").json()["pull_attention"] == 0

    # A new comment keeps the item pending even if the next rerun succeeds.
    state["checks"] = "failure"
    tick(client, 31)
    state.update(checks="success", comment=503)
    tick(client, 34)
    assert client.get(f"/api/projects/{pid}/issues/count").json()["pull_attention"] == 1

    # Taken over by a person: a linked ticket, the manager told; only the set template goes to GitHub.
    put = client.put(f"/api/projects/{pid}/issue-settings", json={"pull_templates": {"accepted": "We take {title} over."}}).json()
    assert put["pull_templates"] == {"accepted": "We take {title} over.", "in_progress": "", "done": ""}
    task = client.post(f"/api/projects/{pid}/issues/{pr['id']}/take-over").json()
    assert task["issue"]["id"] == pr["id"] and task["status"] == "todo"
    assert "Branch `dark-mode` into `main`" in client.get(f"/api/tasks/{task['id']}").json()["description"]
    assert f"wants pull request o/r #8 Add dark mode (branch `dark-mode` into `main`) taken over: ticket #{task['number']}" in inbox_of(client, manager["id"])[-1]
    assert client.post(f"/api/projects/{pid}/issues/{(client.get(f'/api/projects/{pid}/issues').json()['items'][0]['id'])}/take-over").status_code == 422
    calls.clear()
    state["merged"] = True
    client.patch(f"/api/tasks/{task['id']}", json={"status": "in_progress"})  # no in_progress template: nothing sent
    tick(client, 46)
    posted = [json.loads(c[3])["body"] for c in calls if c[0] == "POST"]
    assert posted == ["We take Add dark mode over."]
    assert client.get(f"/api/projects/{pid}/issues/{pr['id']}").json()["pull"]["merged"] is True
    assert any("Pull request #8 was merged" in c["body"] for c in client.get(f"/api/tasks/{task['id']}").json()["comments"])


def test_the_manager_takes_a_pull_request_over_like_a_person(client, project):
    """#278: issue_to_ticket takes a pull request over (also with manager_manages off): a linked ticket, only the
    set "accepted" template goes to GitHub; with set_assignee on, PlainBoard becomes its assignee once an agent works on it."""
    from plainboard.db import sessionmaker
    from plainboard.models import Assignment

    pid = project["id"]
    client.patch(f"/api/projects/{pid}", json={"github_token": "ghp_test"})
    manager = manager_of(client, pid)
    calls: list = []
    inner = pulls_transport(calls, {})

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/user":
            return httpx.Response(200, json={"login": "plainboard-bot"})
        if request.url.path == "/repos/o/r/issues/8/assignees":
            calls.append((request.method, request.url.path, None, request.content.decode()))
            return httpx.Response(201, json={})
        return inner.handler(request)

    client.app_ref.state.issues.transport = httpx.MockTransport(handle)
    source(client, pid, kind="github", repo="o/r", pulls=True)
    tick(client)
    (pr,) = client.get(f"/api/projects/{pid}/issues?kind=pull").json()["items"]
    client.put(f"/api/projects/{pid}/issue-settings", json={"pull_templates": {"accepted": "We take {title} over."}})
    out = manager_tool(client, pid, f'TOOL issue_to_ticket {{"issue_id": {pr["id"]}, "ticket_status": "todo"}}')
    assert f"Pull request {pr['id']} linked to #" in out and "(made)" in out
    detail = client.get(f"/api/projects/{pid}/issues/{pr['id']}").json()
    task = client.get(f"/api/tasks/{detail['task_id']}").json()
    assert task["status"] == "todo" and "Branch `dark-mode` into `main`" in task["description"]
    calls.clear()
    tick(client, 2)
    assert [json.loads(c[3])["body"] for c in calls if c[0] == "POST"] == ["We take Add dark mode over."]

    client.put(f"/api/projects/{pid}/issue-settings", json={"set_assignee": True})

    async def work_on_it() -> None:
        async with sessionmaker()() as s:
            s.add(Assignment(project_id=pid, task_id=task["id"], agent_id=manager["id"], title="Review it", instructions="x", status="done"))
            await s.commit()

    client.portal.call(work_on_it)
    tick(client, 4)  # follows the ticket: the assignee queued
    calls.clear()
    tick(client, 5)
    assert [(c[1], json.loads(c[3])) for c in calls if c[0] == "POST"] == [("/repos/o/r/issues/8/assignees", {"assignees": ["plainboard-bot"]})]
    assert client.get(f"/api/projects/{pid}/issues/{pr['id']}").json()["assignee"] == "plainboard-bot"


def gone_transport(calls: list, state: dict):
    def item(number: int, updated: str = "2026-12-02T10:00:00Z", st: str = "open") -> dict:
        return {"number": number, "title": f"Issue {number}", "state": st, "user": {"login": "octo"}, "created_at": "2026-12-01T10:00:00Z", "updated_at": updated}

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        calls.append((request.method, path))
        if path == "/repos/o/r/issues":
            if "since" in request.url.params:  # the regular read: what changed
                return httpx.Response(200, json=[item(n, state["updated"].get(n, "2026-12-02T10:00:00Z")) for n in state["changed"]])
            return httpx.Response(200, json=[item(n) for n in state["open"]])
        if path == "/repos/o/r/issues/comments":
            return httpx.Response(200, json=[])
        if path == "/repos/o/r":
            return httpx.Response(200, json={"id": 1, "full_name": "o/r", "has_issues": True}) if state["repo"] else httpx.Response(404, json={"message": "Not Found"})
        if path.startswith("/repos/o/r/issues/"):
            number = int(path.rsplit("/", 1)[-1])
            if number in state["deleted"]:
                return httpx.Response(410, json={"message": "This issue was deleted"})
            if number in state["closed"]:
                return httpx.Response(200, json=item(number, "2026-12-03T10:00:00Z", "closed"))
        return httpx.Response(404, json={"message": "Not Found"})

    return httpx.MockTransport(handle)


def test_issues_deleted_on_github_go_and_a_person_removes_one_that_stays_away_while_unchanged(client, project):
    pid = project["id"]
    client.patch(f"/api/projects/{pid}", json={"github_token": "ghp_test"})
    source(client, pid, kind="github", repo="o/r")
    calls: list = []
    state = {"open": [7, 9, 10, 11], "changed": [], "updated": {}, "repo": True, "deleted": {7}, "closed": {11}}
    client.app_ref.state.issues.transport = gone_transport(calls, state)
    tick(client)
    ids = {i["number"]: i["id"] for i in client.get(f"/api/projects/{pid}/issues?filter=all").json()["items"]}
    assert set(ids) == {"7", "9", "10", "11"}
    task = client.post(f"/api/projects/{pid}/issues/{ids['7']}/ticket", json={}).json()

    # 7 deleted (410), 9 not there (404), 11 closed: but the repository can't be read with the token, so nothing goes.
    state.update(open=[10], repo=False)
    calls.clear()
    tick(client, 61)
    assert ("GET", "/repos/o/r") in calls and not any(m == "GET" and p.startswith("/repos/o/r/issues/") and p[-1].isdigit() for m, p in calls)
    assert len(client.get(f"/api/projects/{pid}/issues?filter=all").json()["items"]) == 4

    # Readable: the deleted and missing ones go, the closed one is updated, the linked ticket stays without its link.
    state["repo"] = True
    tick(client, 122)
    left = {i["number"]: i["state"] for i in client.get(f"/api/projects/{pid}/issues?filter=all").json()["items"]}
    assert left == {"10": "open", "11": "closed"}
    ticket = client.get(f"/api/tasks/{task['id']}").json()
    assert ticket["issue"] is None and any("Issue #7 of o/r was deleted on GitHub" in c["body"] for c in ticket["comments"])
    calls.clear()
    tick(client, 150)
    assert ("GET", "/repos/o/r") not in calls  # once an hour

    # Removed by a person: it stays away while unchanged on GitHub, and comes back once it changes.
    assert client.delete(f"/api/projects/{pid}/issues/{ids['10']}").status_code == 204
    state["changed"] = [10]
    tick(client, 153)
    assert [i["number"] for i in client.get(f"/api/projects/{pid}/issues?filter=all").json()["items"]] == ["11"]
    state["updated"][10] = "2099-01-01T00:00:00Z"
    tick(client, 156)
    assert {i["number"] for i in client.get(f"/api/projects/{pid}/issues?filter=all").json()["items"]} == {"10", "11"}


def test_a_finished_tickets_open_issue_is_told_to_the_manager_who_closes_it_where_allowed(client, project):
    """#266: an open issue or pull request whose linked ticket is done comes in the manager's note (not a closed
    issue's) and wakes him; close_issue closes it on GitHub only where the project lets him write (#278: a pull
    request unmerged and without a comment)."""
    pid = project["id"]
    client.patch(f"/api/projects/{pid}", json={"github_token": "ghp_test"})
    manager = manager_of(client, pid)
    fake = runner(client)
    calls: list = []
    state: dict = {}
    inner = pulls_transport(calls, state)

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path in ("/repos/o/r/issues/7", "/repos/o/r/issues/7/comments", "/repos/o/r/pulls/8") and request.method in ("PATCH", "POST"):
            calls.append((request.method, request.url.path, None, request.content.decode()))
            if state.get("forbidden"):
                return httpx.Response(403, json={"message": "Resource not accessible by integration"})
            return httpx.Response(200 if request.method == "PATCH" else 201, json={"id": 950, "html_url": "https://github.com/o/r/issues/7#c950", "state": "closed"})
        return inner.handler(request)

    client.app_ref.state.issues.transport = httpx.MockTransport(handle)
    source(client, pid, kind="github", repo="o/r", name="Main repo", pulls=True)
    key = source(client, pid, kind="api", name="Helpdesk")["secret"]
    cookies = dict(client.cookies)
    client.cookies.clear()
    assert client.post(API, json={"external_id": "h-1", "title": "Old question", "state": "closed"}, headers=bearer(key)).status_code == 201
    assert client.post(API, json={"external_id": "h-2", "title": "Open question"}, headers=bearer(key)).status_code == 201
    client.cookies.update(cookies)
    tick(client)
    wait_for(lambda: idle(client, pid))
    every = {i["title"]: i for kind in ("issue", "pull") for i in client.get(f"/api/projects/{pid}/issues?filter=all&kind={kind}").json()["items"]}
    crash, pr, old, helpdesk = every["Crash"], every["Add dark mode"], every["Old question"], every["Open question"]
    tasks = [client.post(f"/api/projects/{pid}/issues/{i['id']}/ticket", json={}).json() for i in (crash, old, helpdesk)]
    tasks.append(client.post(f"/api/projects/{pid}/issues/{pr['id']}/take-over").json())
    for task in tasks:
        assert client.patch(f"/api/tasks/{task['id']}", json={"status": "done"}).json()["status"] == "done"
    wait_for(lambda: idle(client, pid))

    turns = len(fake.specs)
    assert tick(client, 31) == 1
    note = [t for t in inbox_of(client, manager["id"]) if "ticket is done" in t][-1]
    assert f"- {crash['id']} Main repo #7 Crash (ticket #{tasks[0]['number']})" in note and "close_issue" in note
    assert f"{helpdesk['id']} Helpdesk" in note and "Old question" not in note
    assert f"- {pr['id']} Main repo pull request #8 Add dark mode (ticket #{tasks[3]['number']})" in note and "Changed:" not in note
    wait_for(lambda: idle(client, pid) and len(fake.specs) > turns)  # it wakes him
    assert "ticket is done" in fake.specs[turns].prompt
    assert tick(client, 45) == 0  # told once

    # Only where the project lets him write; never an api source; a pull request without a comment; GitHub's refusal comes back.
    close = 'TOOL close_issue {"issue_id": %d%s}'
    assert "manager_manages is off" in manager_tool(client, pid, close % (crash["id"], ""))
    assert "manager_manages is off" in manager_tool(client, pid, close % (pr["id"], ""))
    client.put(f"/api/projects/{pid}/issue-settings", json={"manager_manages": True})
    assert "without a comment" in manager_tool(client, pid, close % (pr["id"], ', "comment": "Thanks"'))
    calls.clear()
    assert f"Pull request {pr['id']} closed without merging." in manager_tool(client, pid, close % (pr["id"], ""))
    assert [(m, p, json.loads(b)) for m, p, _, b in calls] == [("PATCH", "/repos/o/r/pulls/8", {"state": "closed"})]
    assert client.get(f"/api/projects/{pid}/issues/{pr['id']}").json()["state"] == "closed"
    assert "Pull request" in manager_tool(client, pid, close % (pr["id"], "")) and "already closed" in manager_tool(client, pid, close % (pr["id"], ""))
    assert "cannot close it there" in manager_tool(client, pid, close % (helpdesk["id"], ""))
    state["forbidden"] = True
    refused = manager_tool(client, pid, close % (crash["id"], ""))
    assert "GitHub did not close" in refused and "403" in refused and "Resource not accessible" in refused
    assert client.get(f"/api/projects/{pid}/issues/{crash['id']}").json()["state"] == "open"
    state["forbidden"] = False
    calls.clear()
    done = manager_tool(client, pid, close % (crash["id"], ', "comment": "Fixed in the last release.", "reason": "not_planned"'))
    assert "closed (not_planned) with the comment" in done
    assert [(m, p, json.loads(b)) for m, p, _, b in calls] == [
        ("POST", "/repos/o/r/issues/7/comments", {"body": "Fixed in the last release."}),
        ("PATCH", "/repos/o/r/issues/7", {"state": "closed", "state_reason": "not_planned"}),
    ]
    detail = client.get(f"/api/projects/{pid}/issues/{crash['id']}").json()
    assert detail["state"] == "closed" and detail["comments"][-1]["body"] == "Fixed in the last release." and detail["comments"][-1]["sent"] is True
    assert "already closed" in manager_tool(client, pid, close % (crash["id"], ""))


def test_a_linked_tickets_status_becomes_the_github_issues_status_the_last_one_only(client, project):
    """#269: an open GitHub issue gets its linked ticket's status as GitHub's issue status, once it settled (quick changes
    send only the last); done sends nothing (the manager closes it). GitHub's refusals hold up nothing and show."""
    pid = project["id"]
    client.patch(f"/api/projects/{pid}", json={"github_token": "ghp_test"})
    calls: list = []
    state: dict = {}
    inner = pulls_transport(calls, state)

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "PATCH" and request.url.path == "/repos/o/r/issues/7":
            wanted = json.loads(request.content)["status"]
            calls.append(("PATCH", wanted, request.headers.get("x-github-api-version")))
            if state.get("status") == "forbidden":
                return httpx.Response(403, json={"message": "Resource not accessible by integration"})
            status = None if state.get("status") == "off" else {"id": 3, "name": wanted, "category": "started"}
            return httpx.Response(200, json={"number": 7, "state": "open", "status": status})
        if request.method == "POST" and request.url.path == "/repos/o/r/issues/7/comments":
            return httpx.Response(201, json={"id": 902, "html_url": "x"})
        return inner.handler(request)

    client.app_ref.state.issues.transport = httpx.MockTransport(handle)
    source(client, pid, kind="github", repo="o/r")
    tick(client)
    (crash,) = client.get(f"/api/projects/{pid}/issues").json()["items"]
    task = client.post(f"/api/projects/{pid}/issues/{crash['id']}/ticket", json={}).json()
    detail = lambda: client.get(f"/api/projects/{pid}/issues/{crash['id']}").json()  # noqa: E731
    assert detail()["github_status"] == {"status": "Backlog", "sent": False, "error": ""}

    def status(to: str) -> None:
        assert client.patch(f"/api/tasks/{task['id']}", json={"status": to}).json()["status"] == to
        wait_for(lambda: idle(client, pid))
        tick(client)  # the watcher follows it

    def sent(minutes: float) -> list:
        calls.clear()
        tick(client, minutes)
        return [c for c in calls if c[0] == "PATCH"]

    status("todo")
    status("in_progress")
    assert sent(0) == []  # not settled yet
    assert sent(2) == [("PATCH", "In progress", "2026-03-10")]  # Backlog and Todo never went
    assert detail()["github_status"] == {"status": "In progress", "sent": True, "error": ""}
    status("review")
    status("in_progress")
    assert sent(4) == []  # GitHub has it already

    # No issue statuses in the repository (GitHub ignores it) and no rights: shown, in the flow log, a reply still goes.
    state["status"] = "off"
    status("review")
    assert sent(6) == [("PATCH", "In review", "2026-03-10")]
    assert "issue statuses are not on" in detail()["github_status"]["error"]
    state["status"] = "forbidden"
    status("todo")
    client.post(f"/api/projects/{pid}/issues/{crash['id']}/reply", json={"body": "Thanks"})
    assert sent(8) == [("PATCH", "Todo", "2026-03-10")]
    shown = detail()
    assert "403" in shown["github_status"]["error"] and shown["github_status"]["sent"] is False and shown["comments"][-1]["sent"] is True
    failed = [e for e in flow_events(client, pid) if e["kind"] == "issue.status_failed"]
    assert [(e["data"]["status"], "403" in e["data"]["error"]) for e in failed] == [("In review", False), ("Todo", True)]

    # Done sends nothing and drops what still waits.
    state["status"] = ""
    status("in_progress")
    status("done")
    assert sent(10) == [] and detail()["github_status"]["status"] == "In review"  # the last one GitHub answered


def test_attention_is_shared_and_independent_of_manager_delivery(client, project):
    pid = project["id"]
    base = f"/api/projects/{pid}"
    key = source(client, pid, kind="api", name="Reports")["secret"]
    manager = manager_of(client, pid)
    wait_for(lambda: idle(client, pid))
    turns = len(runner(client).specs)

    def send(path, **data):
        cookies = dict(client.cookies)
        client.cookies.clear()
        response = client.post(API + path, json=data, headers=bearer(key))
        client.cookies.update(cookies)
        assert response.is_success, response.text
        return response.json()

    def pending():
        return client.get(base + "/issues?filter=attention").json()["items"]

    assert client.put(base + "/issue-settings", json={"manager_notifications": "off"}).is_success
    first = send("", external_id="a", title="First")["id"]
    url = f"{base}/issues/{first}"
    assert tick(client) == 0
    assert client.get(url).json()["attention_since"]
    assert pending()[0]["new"] is False
    assert client.put(url + "/attention", json={"pending": False}).status_code == 204
    assert pending() == []
    assert client.put(base + "/issue-settings", json={"manager_notifications": "inbox"}).is_success
    send("", external_id="b", title="Second")
    assert tick(client, 11) == 1
    note = inbox_of(client, manager["id"])[-1]
    assert "Second" in note and "First" not in note
    assert len(runner(client).specs) == turns
    send("/a/comments", external_id="c", body="Follow up")
    assert [x["title"] for x in pending()] == ["Second", "First"]
    client.put(url + "/attention", json={"pending": False})
    send("/a/comments", external_id="c", body="Follow up")
    assert len(pending()) == 1
    client.put(url + "/attention", json={"pending": True})
    assert len(pending()) == 2
    send("", external_id="a", state="closed")
    assert len(pending()) == 1
    send("", external_id="a", state="open")
    assert len(pending()) == 2
    assert client.post(url + "/ticket", json={}).is_success
    assert len(pending()) == 1
    assert client.put(url + "/attention", json={"pending": True}).status_code == 409


def test_a_gitea_source_on_a_trusted_installation_is_read_and_written_like_github(client, project):
    """#283: an admin trusts Gitea installations; a source there is read with its own token (issues, pull requests,
    reviews, commit statuses), poked by its signed webhook, written through the outbox and closed by the manager.
    Nothing is asked anywhere but the trusted base URL, and none once it is no longer trusted."""
    pid = project["id"]
    calls: list = []
    state: dict = {"statuses": [{"status": "pending"}]}
    issue = {"number": 3, "title": "Login fails", "body": "Since 1.2", "state": "open", "user": {"login": "ann"}, "html_url": "https://git.example.com/sub/o/r/issues/3",
             "labels": [{"name": "bug"}], "assignees": None, "pull_request": None, "created_at": "2026-12-01T10:00:00+01:00", "updated_at": "2026-12-02T10:00:00+01:00"}  # fmt: skip
    pr = {"number": 4, "title": "WIP: Fix login", "body": "", "state": "open", "user": {"login": "bob"}, "html_url": "https://git.example.com/sub/o/r/pulls/4",
          "labels": [], "assignees": [], "head": {"ref": "fix-login", "sha": "f00"}, "base": {"ref": "main"}, "merged": False,
          "created_at": "2026-12-02T10:00:00Z", "updated_at": "2026-12-02T11:00:00Z"}  # fmt: skip

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/sub/api/v1")
        calls.append((request.method, request.url.host, path, request.headers.get("authorization"), request.content.decode() if request.method != "GET" else ""))
        if path == "/user":
            return httpx.Response(200, json={"login": "pb-bot"})
        if path == "/repos/o/r/issues" and request.method == "GET":
            items = [issue] if request.url.params.get("type") == "issues" else [issue, {**pr, "pull_request": {"merged": False, "draft": True}}]
            return httpx.Response(200, json=items if request.url.params.get("page") == "1" else [])
        if path == "/repos/o/r/issues/comments":
            return httpx.Response(200, json=[{"id": 77, "issue_url": "", "pull_request_url": "https://git.example.com/sub/o/r/pulls/4", "body": "Please rebase", "user": {"login": "lead"},
                                              "created_at": "2026-12-02T12:00:00Z", "updated_at": "2026-12-02T12:00:00Z"}] if request.url.params.get("page") == "1" else [])  # fmt: skip
        if path == "/repos/o/r/pulls":
            return httpx.Response(200, json=[pr] if request.url.params.get("page") == "1" else [])
        if path == "/repos/o/r/pulls/4/reviews":
            return httpx.Response(200, json=[{"id": 9, "state": "REQUEST_CHANGES", "body": "Tests missing", "user": {"login": "lead"}, "submitted_at": "2026-12-02T13:00:00Z"}])
        if path == "/repos/o/r/commits/f00/status":
            return httpx.Response(200, json={"state": "", "statuses": state["statuses"]})
        if path == "/repos/o/r/issues/3" and request.method == "GET":
            return httpx.Response(200, json={**issue, "assignees": [{"login": "ann"}]})
        if path == "/repos/o/r/issues/3/comments" and request.method == "POST":
            return httpx.Response(201, json={"id": 600, "html_url": "https://git.example.com/sub/o/r/issues/3#issuecomment-600"})
        if path in ("/repos/o/r/issues/3", "/repos/o/r/pulls/4") and request.method == "PATCH":
            return httpx.Response(201, json={"number": 3, "state": "closed"})
        return httpx.Response(404, json={"message": "Not Found"})

    client.app_ref.state.issues.transport = httpx.MockTransport(handle)
    body = {"kind": "gitea", "base_url": "https://git.example.com/sub/", "repo": "https://git.example.com/sub/o/r", "token": "gt_secret", "pulls": True}
    assert client.get(f"/api/projects/{pid}/issue-sources/gitea-instances").json() == []
    assert client.post(f"/api/projects/{pid}/issue-sources", json=body).status_code == 422  # not trusted: nothing asked
    assert calls == []
    assert client.put("/api/settings", json={"values": {"gitea_instances": ["ftp://x"]}}).status_code == 422
    assert client.put("/api/settings", json={"values": {"gitea_instances": ["https://Git.Example.com/sub/", ""]}}).json()["values"]["gitea_instances"] == ["https://git.example.com/sub"]
    assert client.get(f"/api/projects/{pid}/issue-sources/gitea-instances").json() == ["https://git.example.com/sub"]
    src = source(client, pid, **body)
    assert (src["repo"], src["base_url"], src["token_set"], src["token_login"]) == ("o/r", "https://git.example.com/sub", True, "pb-bot")
    assert src["webhook_url"].endswith(f"/api/v1/issue-sources/{src['id']}/gitea") and "gt_secret" not in json.dumps(src)

    tick(client)
    (found,) = client.get(f"/api/projects/{pid}/issues").json()["items"]
    assert (found["number"], found["author"], found["labels"], found["source_kind"]) == ("3", "ann", ["bug"], "gitea")
    (pull,) = client.get(f"/api/projects/{pid}/issues?kind=pull").json()["items"]
    assert pull["pull"] == {"head": "fix-login", "base": "main", "draft": True, "merged": False, "checks": "pending"}
    assert [c["body"] for c in client.get(f"/api/projects/{pid}/issues/{pull['id']}").json()["comments"]] == ["Please rebase", "**Review: changes requested**\n\nTests missing"]
    state["statuses"] = [{"status": "success"}, {"status": "failure", "context": "ci / test"}]
    tick(client, 3)
    assert client.get(f"/api/projects/{pid}/issues/{pull['id']}").json()["pull"]["checks"] == "failure"

    # The webhook: signed like Gitea signs (hex HMAC of the body), it makes the next read come at once.
    hook, raw = f"/api/v1/issue-sources/{src['id']}/gitea", b'{"action": "opened"}'
    cookies = dict(client.cookies)
    client.cookies.clear()
    assert client.post(hook, content=raw, headers={"x-gitea-event": "issues", "x-gitea-signature": "00"}).status_code == 401
    signed = hmac.new(src["secret"].encode(), raw, hashlib.sha256).hexdigest()
    assert client.post(hook, content=raw, headers={"x-gitea-event": "issues", "x-gitea-signature": signed}).status_code == 204
    client.cookies.update(cookies)
    calls.clear()
    tick(client, 4)
    assert any(p == "/repos/o/r/issues" for _, _, p, *_ in calls)

    # A person's reply and the assignee go out through the outbox; the manager closes with the project's consent.
    client.post(f"/api/projects/{pid}/issues/{found['id']}/reply", json={"body": "Thanks, on it"})
    client.put(f"/api/projects/{pid}/issue-settings", json={"manager_manages": True})
    assert "queued" in manager_tool(client, pid, f'TOOL assign_issue {{"issue_id": {found["id"]}}}')
    calls.clear()
    tick(client, 30)
    writes = [(m, p, json.loads(b)) for m, _, p, _, b in calls if m != "GET"]
    assert writes == [("POST", "/repos/o/r/issues/3/comments", {"body": "Thanks, on it"}), ("PATCH", "/repos/o/r/issues/3", {"assignees": ["ann", "pb-bot"]})]
    assert client.get(f"/api/projects/{pid}/issues/{found['id']}").json()["comments"][-1]["sent"] is True
    calls.clear()
    assert f"Pull request {pull['id']} closed without merging." in manager_tool(client, pid, f'TOOL close_issue {{"issue_id": {pull["id"]}}}')
    assert "closed (completed)" in manager_tool(client, pid, f'TOOL close_issue {{"issue_id": {found["id"]}}}')
    assert [(m, p, json.loads(b)) for m, _, p, _, b in calls] == [("PATCH", "/repos/o/r/pulls/4", {"state": "closed"}), ("PATCH", "/repos/o/r/issues/3", {"state": "closed"})]
    assert {h for _, h, *_ in calls} == {"git.example.com"} and {a for _, _, _, a, _ in calls} == {"token gt_secret"}

    # No longer trusted: nothing more is asked, the source says why.
    client.put("/api/settings", json={"values": {"gitea_instances": []}})
    calls.clear()
    tick(client, 60)
    assert calls == [] and "not trusted" in client.get(f"/api/projects/{pid}/issue-sources").json()[0]["last_error"]
