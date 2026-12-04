"""Actions (#213): one-click scripts that run as jobs, without a turn."""

import json

from conftest import agents_by_slug, idle, wait_for
from plainboard_protocol import JobState


def chat(client, agent_id: int, text: str) -> None:
    assert client.post(f"/api/agents/{agent_id}/messages", json={"text": text}).status_code == 202


def tool(client, pid: int, agent_id: int, name: str, args: dict) -> None:
    chat(client, agent_id, f"TOOL {name} {json.dumps(args)}")
    wait_for(lambda: idle(client, pid))


def runner(client):
    return client.app_ref.state.runner


def job_tick(client) -> None:
    client.portal.call(client.app_ref.state.job_watcher.tick)


def test_action_runs_with_options_as_env_chains_on_success_and_notes_a_failure_without_a_turn(client, project):
    pid = project["id"]
    manager = agents_by_slug(client, pid)["manager"]
    tool(client, pid, manager["id"], "save_action", {"name": "Deploy", "command": "./deploy.sh"})
    tool(client, pid, manager["id"], "save_action", {
        "name": "Release", "command": 'git tag "$VERSION"', "next": [1],
        "options": [{"key": "VERSION", "label": "Version"}, {"key": "DRY", "type": "switch", "default": "false"}],
    })  # fmt: skip
    listed = client.get(f"/api/projects/{pid}/actions").json()
    release = next(a for a in listed["actions"] if a["name"] == "Release")
    deploy = next(a for a in listed["actions"] if a["name"] == "Deploy")
    assert release["next_ids"] == [deploy["id"]] and release["changes"][0]["what"] == "created"

    tool(client, pid, manager["id"], "save_action", {"id": deploy["id"], "next": [release["id"]]})  # a cycle
    assert client.get(f"/api/projects/{pid}/actions").json()["actions"][0]["next_ids"] == []
    tool(client, pid, manager["id"], "save_action", {"id": deploy["id"], "command": "./deploy.sh --prod"})
    deploy = next(a for a in client.get(f"/api/projects/{pid}/actions").json()["actions"] if a["id"] == deploy["id"])
    assert any(c["what"] == "command" and c["before"] == "./deploy.sh" for c in deploy["changes"])

    assert client.post(f"/api/projects/{pid}/actions/{release['id']}/run", json={"values": {"NOPE": "x"}}).status_code == 400
    turns = len(runner(client).specs)
    resp = client.post(f"/api/projects/{pid}/actions/{release['id']}/run", json={"values": {"VERSION": "1.2; rm -rf /", "DRY": True}})
    assert resp.status_code == 201, resp.text
    spec = runner(client).job_specs[-1]
    assert spec.command == 'git tag "$VERSION"' and spec.env["VERSION"] == "1.2; rm -rf /" and spec.env["DRY"] == "true"

    runner(client).jobs[spec.id] = JobState(running=False, exit_code=0, tail="tagged")
    job_tick(client)
    chained = runner(client).job_specs[-1]
    assert chained.command == "./deploy.sh --prod"
    runner(client).jobs[chained.id] = JobState(running=False, exit_code=1, tail="deploy broke")
    job_tick(client)
    runs = client.get(f"/api/projects/{pid}/actions").json()["runs"]
    assert [(r["status"], r["output"]) for r in runs] == [("failed", "deploy broke"), ("succeeded", "tagged")]
    assert runs[0]["after_run_id"] == runs[1]["id"]
    wait_for(lambda: idle(client, pid))
    assert len(runner(client).specs) == turns  # no turn for any of it

    chat(client, manager["id"], "SAY ok")
    wait_for(lambda: idle(client, pid))
    assert 'Action "Deploy"' in runner(client).specs[-1].prompt and "deploy broke" in runner(client).specs[-1].prompt
