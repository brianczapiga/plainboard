"""Renaming a project's folder or a repository (services/renames.py): in place on the runner, never while
something of the project runs, and the manager hears what changed and where the old path is still named."""

from __future__ import annotations

from conftest import agents_by_slug, idle, runs_of, wait_for
from sqlalchemy import select, update

from plainboard.config import get_config
from plainboard.db import sessionmaker
from plainboard.models import Action, Conversation, InboxItem, Note, Project


def _db(client, fn):
    async def go():
        async with sessionmaker()() as session:
            result = await fn(session)
            await session.commit()
            return result

    return client.portal.call(go)


def _manager_notes(client, pid: int) -> list[str]:
    manager = agents_by_slug(client, pid)["manager"]["id"]
    return _db(client, lambda s: _texts(s, manager))


async def _texts(session, agent_id: int) -> list[str]:
    return list(await session.scalars(select(InboxItem.text).where(InboxItem.agent_id == agent_id, InboxItem.text.like("The %renamed%"))))


def test_a_project_folder_is_renamed_in_place_and_the_manager_hears_where_the_old_path_is_named(client, project):
    runner, pid = client.app_ref.state.runner, project["id"]
    root = get_config().workspaces_root.rstrip("/")
    ids = [a["id"] for a in agents_by_slug(client, pid).values()]

    async def prepare(session):
        session.add(Note(project_id=pid, title="Paths", content=f"Build in {root}/demo-project/dev/app"))
        session.add(Note(project_id=pid, title="Other", content=f"{root}/demo-projects is another one"))
        await session.execute(update(Conversation).where(Conversation.agent_id.in_(ids)).values(provider_session_id="old"))

    _db(client, prepare)
    resp = client.post(f"/api/projects/{pid}/rename", json={"name": "Vanilla", "folder": "vanilla"})
    assert resp.status_code == 200, resp.text
    out = resp.json()
    assert [(c["what"], c["old"], c["new"]) for c in out["changes"]] == [("name", "Demo Project", "Vanilla"), ("folder", f"{root}/demo-project", f"{root}/vanilla")]
    assert [(m.source, m.target) for m in runner.moves[-1].moves] == [(f"{root}/demo-project", f"{root}/vanilla")]
    assert len(out["mentions"]) == 1 and '"Paths"' in out["mentions"][0]
    project_now = _db(client, lambda s: s.get(Project, pid))
    assert (project_now.slug, project_now.name, project_now.paused_at) == ("vanilla", "Vanilla", None)
    assert set(_db(client, lambda s: s.scalars(select(Conversation.provider_session_id).where(Conversation.agent_id.in_(ids))))) == {None}
    (note,) = _manager_notes(client, pid)
    assert f"{root}/demo-project -> {root}/vanilla" in note and '"Paths"' in note and "setup script" in note

    other = client.post("/api/projects", json={"name": "Second"}).json()
    taken = client.post(f"/api/projects/{other['id']}/rename", json={"folder": "vanilla"})
    assert taken.status_code == 409 and "vanilla" in taken.json()["detail"]
    assert client.post(f"/api/projects/{pid}/rename", json={"folder": "Not A Folder!"}).status_code == 400


def test_nothing_is_renamed_while_a_turn_runs_or_when_the_runner_refuses(client, project):
    runner, pid = client.app_ref.state.runner, project["id"]
    manager = agents_by_slug(client, pid)["manager"]
    runner.released = False
    assert client.post(f"/api/agents/{manager['id']}/messages", json={"text": "HOLD"}).status_code == 202
    wait_for(lambda: [r["status"] for r in runs_of(client, pid)] == ["running"])
    refused = client.post(f"/api/projects/{pid}/rename", json={"folder": "elsewhere"})
    assert refused.status_code == 409 and "running turn" in refused.json()["detail"]
    assert not getattr(runner, "moves", [])
    runner.released = True
    wait_for(lambda: idle(client, pid))

    runner.move_fails = "/workspaces/elsewhere exists already"
    refused = client.post(f"/api/projects/{pid}/rename", json={"name": "Renamed", "folder": "elsewhere"})
    assert refused.status_code == 409 and "exists already" in refused.json()["detail"]
    project_now = _db(client, lambda s: s.get(Project, pid))
    assert (project_now.slug, project_now.name, project_now.paused_at) == ("demo-project", "Demo Project", None)
    assert not _manager_notes(client, pid)


def test_a_renamed_repository_moves_in_every_workspace_and_a_new_address_moves_nothing(client, project):
    runner, pid = client.app_ref.state.runner, project["id"]
    root = get_config().workspaces_root.rstrip("/")
    repo = client.post(f"/api/projects/{pid}/repositories", json={"url": "https://github.com/acme/vanillite.git"}).json()
    manager = agents_by_slug(client, pid)["manager"]["id"]

    async def prepare(session):
        session.add(Action(project_id=pid, agent_id=manager, name="Deploy", command="make deploy", repository="vanillite"))
        session.add(Note(project_id=pid, title="Clone", content="git clone git@github.com:acme/vanillite.git"))

    _db(client, prepare)
    resp = client.patch(f"/api/repositories/{repo['id']}", json={"name": "vanilla", "description": "The app"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["name"] == "vanilla" and resp.json()["description"] == "The app"
    assert [(c["what"], c["old"], c["new"]) for c in resp.json()["renamed"]["changes"]] == [("repository", "vanillite", "vanilla")]
    moves = [(m.source, m.target) for m in runner.moves[-1].moves]
    assert (f"{root}/demo-project/manager/vanillite", f"{root}/demo-project/manager/vanilla") in moves
    assert (f"{root}/demo-project/.ask/vanillite", f"{root}/demo-project/.ask/vanilla") in moves
    assert _db(client, lambda s: s.scalar(select(Action.repository).where(Action.project_id == pid))) == "vanilla"

    count = len(runner.moves)
    resp = client.patch(f"/api/repositories/{repo['id']}", json={"url": "https://github.com/acme/vanilla.git"})
    assert len(runner.moves) == count  # the clones stay where they are; origin follows with the next turn
    renamed = resp.json()["renamed"]
    assert renamed["changes"] == [{"what": "url", "old": "https://github.com/acme/vanillite.git", "new": "https://github.com/acme/vanilla.git"}]
    assert any('"Clone"' in m for m in renamed["mentions"])
    assert client.patch(f"/api/repositories/{repo['id']}", json={"description": "Only this"}).json()["renamed"] is None
    assert len(_manager_notes(client, pid)) == 2
