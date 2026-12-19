import json

from conftest import agents_by_slug, idle, wait_for
from test_orchestration import chat, conversation, make_dev, runner


def add_repo(client, pid, url, **extra):
    resp = client.post(f"/api/projects/{pid}/repositories", json={"url": url, **extra})
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_repositories_and_agent_access(client, project):
    pid = project["id"]
    front = add_repo(client, pid, "https://github.com/acme/web-frontend.git", description="React UI")
    back = add_repo(client, pid, "https://github.com/acme/api.git", name="backend", default_branch="main")
    assert front["name"] == "web-frontend" and back["name"] == "backend"
    assert client.post(f"/api/projects/{pid}/repositories", json={"url": "https://x/y.git", "name": "backend"}).status_code == 400
    assert client.post(f"/api/projects/{pid}/repositories", json={"url": "https://x/y.git", "name": "../evil"}).status_code == 400

    dev = make_dev(client, pid)  # default: all repositories
    ui = client.post(f"/api/projects/{pid}/agents", json={"name": "UI", "all_repos": False, "repository_ids": [front["id"]]}).json()
    assert ui["all_repos"] is False and ui["repository_ids"] == [front["id"]]

    chat(client, dev["id"], "SAY hi")
    chat(client, ui["id"], "SAY hi")
    wait_for(lambda: idle(client, pid))
    specs = {s.bridge.run_id: s for s in runner(client).specs}
    by_agent = {}
    for spec in specs.values():
        by_agent[spec.workspace.path.rsplit("/", 1)[-1]] = spec
    assert {r.name for r in by_agent["dev"].workspace.repos} == {"web-frontend", "backend"}
    assert [r.name for r in by_agent["ui"].workspace.repos] == ["web-frontend"]
    assert next(r for r in by_agent["dev"].workspace.repos if r.name == "backend").branch == "main"
    assert "/workspaces/demo-project/ui/web-frontend" in by_agent["ui"].system_prompt
    assert "backend" not in by_agent["ui"].system_prompt.split("## Team")[0]

    # Deleting a repository removes it from every agent.
    assert client.delete(f"/api/repositories/{front['id']}").status_code == 204
    assert agents_by_slug(client, pid)["ui"]["repository_ids"] == []


def test_github_repo_picker_uses_project_token_override(client, project):
    pid = project["id"]
    assert client.get("/api/github/repos").json()["ok"] is False
    client.put("/api/settings", json={"values": {"github_token": "global-token"}})
    assert client.get("/api/github/repos").json()["repos"][0]["full_name"] == "acme/api"
    assert runner(client).github_token_used == "global-token"
    # A new repository is made with the same token, and with the project's own if it has one.
    made = client.post("/api/github/repos", json={"name": "shop", "owner": "acme"}).json()
    assert made["repos"][0]["clone_url"] == "https://github.com/acme/shop.git" and made["repos"][0]["private"] and runner(client).github_token_used == "global-token"
    assert client.post("/api/github/repos", json={"name": "a/b"}).status_code == 422
    client.patch(f"/api/projects/{pid}", json={"github_token": "project-token"})
    client.post(f"/api/projects/{pid}/github/repos", json={"name": "shop"})
    assert runner(client).github_token_used == "project-token"
    client.get(f"/api/projects/{pid}/github/repos")
    assert runner(client).github_token_used == "project-token"


def test_manager_manages_repositories(client, project):
    pid = project["id"]
    make_dev(client, pid)
    client.post(f"/api/projects/{pid}/agents", json={"name": "UI"})
    manager = agents_by_slug(client, pid)["manager"]
    lines = [
        "TOOL add_repository " + json.dumps({"url": "https://github.com/acme/web.git", "description": "Frontend"}),
        "TOOL add_repository " + json.dumps({"url": "https://github.com/acme/api.git", "name": "api"}),
        "TOOL set_agent_repositories " + json.dumps({"agent": "ui", "repositories": ["web"]}),
        "TOOL list_repositories {}",
    ]
    chat(client, manager["id"], "\n".join(lines))
    wait_for(lambda: idle(client, pid))
    tools = [m for m in conversation(client, manager["id"])["messages"] if m["kind"] == "tool"]
    assert not any(t["meta"]["is_error"] for t in tools), [t["meta"] for t in tools]
    listing = tools[-1]["meta"]["result"]
    assert "web: https://github.com/acme/web.git — Frontend | agents: dev, ui" in listing
    assert "api: https://github.com/acme/api.git | agents: dev" in listing

    # The manager sees which agent has which repositories.
    chat(client, manager["id"], "SAY ok")
    wait_for(lambda: idle(client, pid))
    spec = runner(client).specs[-1]
    # Same session: the changes arrive as a briefing update in the turn (system prompt stays frozen).
    assert "## Project repositories" in spec.prompt and "repos: web" in spec.prompt
    assert "## Project repositories" not in spec.system_prompt


def test_note_duplicates_are_rejected(client, project):
    pid = project["id"]
    manager = agents_by_slug(client, pid)["manager"]
    lines = [
        'TOOL create_note {"title": "Coding conventions", "content": "Use ruff"}',
        'TOOL create_note {"title": "coding conventions", "content": "dup"}',
        'TOOL create_note {"title": "Coding convention", "content": "near dup"}',
        'TOOL create_note {"title": "Deployment", "content": "Docker"}',
        'TOOL list_notes {}',
    ]
    chat(client, manager["id"], "\n".join(lines))
    wait_for(lambda: idle(client, pid))
    tools = [m["meta"] for m in conversation(client, manager["id"])["messages"] if m["kind"] == "tool"]
    assert [t["is_error"] for t in tools] == [False, True, True, False, False]
    assert "update_note" in tools[1]["result"]
    assert "updated today" in tools[4]["result"]
    assert len(client.get(f"/api/projects/{pid}/notes").json()) == 2


def test_pinned_notes_always_in_full_and_manager_told_once(client, project):
    from plainboard.models import Note
    from plainboard.orchestration.prompts import pinned_notes_block
    from plainboard.services.notes import PINNED_LARGE_CHARS

    notes = [Note(id=1, title="Small", content="a" * 100), Note(id=2, title="Huge", content="b" * PINNED_LARGE_CHARS)]
    block = pinned_notes_block(notes)
    assert "a" * 100 in block and "b" * PINNED_LARGE_CHARS in block

    pid = project["id"]
    small = client.post(f"/api/projects/{pid}/notes", json={"title": "Rules", "content": "r" * 100, "pinned": True}).json()
    client.patch(f"/api/projects/{pid}/notes/{small['id']}", json={"content": "r" * (PINNED_LARGE_CHARS + 1)})
    client.patch(f"/api/projects/{pid}/notes/{small['id']}", json={"content": "r" * (PINNED_LARGE_CHARS + 2)})  # still large: no second hint
    client.patch(f"/api/projects/{pid}", json={"description": "d" * 3000})
    client.patch(f"/api/projects/{pid}", json={"description": "e" * 3000})
    manager = agents_by_slug(client, pid)["manager"]
    chat(client, manager["id"], "SAY ok")
    wait_for(lambda: idle(client, pid))
    msg = next(m for m in conversation(client, manager["id"])["messages"] if m["role"] == "user")
    assert sum("Pinned notes now have" in item for item in msg["meta"]["inbox"]) == 1
    assert sum("project description now has 3000" in item for item in msg["meta"]["inbox"]) == 1


def test_many_notes_remind_manager(client, project):
    pid = project["id"]
    from plainboard.services.notes import TIDY_EVERY

    for i in range(TIDY_EVERY):
        client.post(f"/api/projects/{pid}/notes", json={"title": f"Note {i}", "content": "x"})
    manager = agents_by_slug(client, pid)["manager"]
    chat(client, manager["id"], "SAY ok")
    wait_for(lambda: idle(client, pid))
    msg = next(m for m in conversation(client, manager["id"])["messages"] if m["role"] == "user")
    assert any(f"{TIDY_EVERY} notes" in item for item in msg["meta"]["inbox"])


def test_secrets_reach_agents_but_never_the_user(client, project):
    from conftest import idle, wait_for

    pid = project["id"]
    assert client.post("/api/secrets", json={"name": "NPM_TOKEN", "value": "global-npm-value", "description": "npm publish"}).status_code == 201
    assert client.post("/api/secrets", json={"name": "SENTRY_TOKEN", "value": "global-sentry"}).status_code == 201
    created = client.post(f"/api/projects/{pid}/secrets", json={"name": "SENTRY_TOKEN", "value": "project-sentry-value"})
    assert created.status_code == 201 and "value" not in created.json()
    assert client.post("/api/secrets", json={"name": "NPM_TOKEN", "value": "x"}).status_code == 409
    assert client.post("/api/secrets", json={"name": "ANTHROPIC_API_KEY", "value": "x"}).status_code == 400
    assert client.post("/api/secrets", json={"name": "lower-case", "value": "x"}).status_code == 422
    assert [s["name"] for s in client.get("/api/secrets").json()] == ["NPM_TOKEN", "SENTRY_TOKEN"]
    assert [s["name"] for s in client.get(f"/api/projects/{pid}/secrets").json()] == ["SENTRY_TOKEN"]

    manager = client.get(f"/api/projects/{pid}/agents").json()[0]
    client.post(f"/api/agents/{manager['id']}/messages", json={"text": "SAY token is project-sentry-value"})
    wait_for(lambda: idle(client, pid))
    runner = client.app_ref.state.runs.runner
    spec = runner.specs[-1]
    assert spec.credentials.secrets == {"NPM_TOKEN": "global-npm-value", "SENTRY_TOKEN": "project-sentry-value"}  # the project wins
    assert "- NPM_TOKEN: npm publish" in spec.system_prompt and "global-npm-value" not in spec.system_prompt
    said = client.get(f"/api/agents/{manager['id']}/conversation").json()["messages"][-1]["content"]
    assert said == "token is [secret SENTRY_TOKEN]"

    secret_id = created.json()["id"]
    assert client.patch(f"/api/secrets/{secret_id}", json={"description": "errors"}).json()["description"] == "errors"
    assert client.delete(f"/api/secrets/{secret_id}").status_code == 204
    assert client.get(f"/api/projects/{pid}/secrets").json() == []


def test_a_repository_can_have_its_own_access(client, project):
    pid = project["id"]
    # A deploy key: PlainBoard creates the pair, shows the public key and switches to the SSH URL.
    keyed = add_repo(client, pid, "https://github.com/acme/api.git", auth="ssh")
    assert keyed["url"] == "git@github.com:acme/api.git" and keyed["ssh_public_key"].startswith("ssh-ed25519 ") and keyed["ssh_public_key"].endswith(" plainboard-api")
    # A token for any host, with the user name some hosts need.
    tokened = add_repo(client, pid, "https://gitlab.com/acme/web.git", auth="token", token="glpat-1", token_user="deploy")
    assert tokened["has_token"] and tokened["token_user"] == "deploy" and "glpat-1" not in json.dumps(tokened)
    plain = add_repo(client, pid, "https://github.com/acme/docs.git")
    assert (plain["auth"], plain["has_token"], plain["ssh_public_key"]) == ("default", False, "")
    assert client.post(f"/api/projects/{pid}/repositories", json={"url": "https://x/y.git", "auth": "token"}).status_code == 400
    assert client.post(f"/api/projects/{pid}/repositories", json={"url": "git@x:y.git", "name": "t", "auth": "token", "token": "a"}).status_code == 400
    assert client.post(f"/api/projects/{pid}/repositories", json={"url": "git@x:y.git", "name": "k", "auth": "ssh", "ssh_private_key": "nope"}).status_code == 400

    dev = make_dev(client, pid)
    chat(client, dev["id"], "SAY hi")
    wait_for(lambda: idle(client, pid))
    spec = runner(client).specs[-1]
    repos = {r.name: r for r in spec.workspace.repos}
    assert repos["api"].ssh_key.startswith("-----BEGIN OPENSSH PRIVATE KEY-----") and repos["api"].token is None
    assert (repos["web"].token, repos["web"].token_user, repos["web"].ssh_key) == ("glpat-1", "deploy", None)
    assert (repos["docs"].token, repos["docs"].ssh_key) == (None, None)
    assert "api: /workspaces/demo-project/dev/api (git@github.com:acme/api.git) · git over its own SSH key" in spec.system_prompt

    # Other edits keep the key; a new key or one's own key replaces it; "default" drops the secrets.
    same = client.patch(f"/api/repositories/{keyed['id']}", json={"description": "API"}).json()
    assert same["ssh_public_key"] == keyed["ssh_public_key"]
    fresh = client.patch(f"/api/repositories/{keyed['id']}", json={"new_ssh_key": True}).json()
    assert fresh["ssh_public_key"] not in ("", keyed["ssh_public_key"])
    own = client.patch(f"/api/repositories/{tokened['id']}", json={"auth": "ssh", "ssh_private_key": repos["api"].ssh_key}).json()
    assert own["ssh_public_key"].split()[1] == keyed["ssh_public_key"].split()[1] and not own["has_token"]
    assert own["url"] == "git@gitlab.com:acme/web.git"
    reset = client.patch(f"/api/repositories/{keyed['id']}", json={"auth": "default"}).json()
    assert (reset["auth"], reset["ssh_public_key"]) == ("default", "")


def test_one_ssh_key_for_all_repositories(client, project):
    pid = project["id"]
    assert client.get("/api/settings").json()["values"]["git_ssh_public_key"] == ""
    values = client.post("/api/settings/git-ssh-key", json={}).json()["values"]
    assert values["git_ssh_key"] is True and values["git_ssh_public_key"].startswith("ssh-ed25519 ") and values["git_ssh_public_key"].endswith(" plainboard")
    # The settings form sends back what it was given; that must not change the key.
    client.put("/api/settings", json={"values": {"git_ssh_public_key": "x", "git_ssh_key": "", "max_parallel_runs": 3}})
    assert client.get("/api/settings").json()["values"]["git_ssh_public_key"] == values["git_ssh_public_key"]

    add_repo(client, pid, "git@github.com:acme/api.git")
    dev = make_dev(client, pid)
    chat(client, dev["id"], "SAY hi")
    wait_for(lambda: idle(client, pid))
    spec = runner(client).specs[-1]
    assert spec.credentials.git_ssh_key.startswith("-----BEGIN OPENSSH PRIVATE KEY-----") and spec.workspace.repos[0].ssh_key is None

    own = client.post("/api/settings/git-ssh-key", json={"private_key": spec.credentials.git_ssh_key}).json()["values"]
    assert own["git_ssh_public_key"] == values["git_ssh_public_key"]
    assert client.post("/api/settings/git-ssh-key", json={"private_key": "nope"}).status_code == 400
    gone = client.delete("/api/settings/git-ssh-key").json()["values"]
    assert gone["git_ssh_key"] is False and gone["git_ssh_public_key"] == ""
