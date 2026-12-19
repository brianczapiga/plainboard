"""Disk space under the manager's control (services/storage.py, services/cleanup.py, orchestration/cleanup.py, tools/storage.py)."""

import json
import time
from datetime import datetime, timedelta

import pytest
from plainboard_protocol import CleanedItem, CleanupCandidate, CleanupResult, CompletionResult, FolderUsage, MachineUsage, VolumeUsage
from sqlalchemy import select

from plainboard.db import sessionmaker
from plainboard.models import Agent, Assignment, FlowEvent, InboxItem, Job, Project, Repository, Run, RunTrigger, utcnow
from plainboard.orchestration import cleanup_run, prompts
from plainboard.services import cleanup, storage

from conftest import agents_by_slug, idle, wait_for

GB = 2**30
SETTINGS = {"storage_notify_percent": 80, "storage_emergency_percent": 97}


@pytest.fixture(autouse=True)
def fresh_trend():
    storage.TREND.samples = []
    yield
    storage.TREND.samples = []


def test_folders_of_busy_agents_are_marked_and_removed_ones_are_orphans():
    own = Project(id=1, name="Own", slug="own", workspace_path=None)
    shared = Project(id=2, name="Shared", slug="shared", workspace_path="code/mine")
    agents = [
        Agent(id=10, project_id=1, name="Idle", slug="idle", created_at=datetime(2026, 1, 1)),
        Agent(id=11, project_id=1, name="Busy", slug="busy", created_at=datetime(2026, 1, 1)),
        Agent(id=20, project_id=2, name="Solo", slug="solo", created_at=datetime(2026, 1, 1)),
    ]
    measured = [
        FolderUsage(path=p, kind="workspace", bytes=1)
        for p in ("/workspaces/own/idle", "/workspaces/own/busy", "/workspaces/own/gone", "/workspaces/code/mine", "/workspaces/stray/x")
    ]
    turn = datetime(2026, 11, 1, 12)
    out = cleanup.folders([own, shared], agents, busy={11}, turns={10: turn}, measured=measured, root="/workspaces/")
    assert [(f.path, f.orphan, f.busy) for f in out] == [("/workspaces/own/idle", False, False), ("/workspaces/own/busy", False, True), ("/workspaces/own/gone", True, False)]
    assert out[0].idle_since == (turn - datetime(1970, 1, 1)).total_seconds()


def _tick(client, now=None):
    return client.portal.call(client.app_ref.state.cleanup.tick, now)


def _forecast(samples, now):
    trend = storage.Trend()
    for minutes, percent in samples:
        f = trend.add(now + timedelta(minutes=minutes), 1000 * GB, int((100 - percent) * 10 * GB))
    return f


def test_a_cleanup_run_starts_before_the_target_when_it_grows_fast():
    now = datetime(2026, 11, 20, 1)
    fast = _forecast([(0, 70), (30, 72), (60, 74)], now)  # 4 points an hour: 80 % in 1.5 h
    assert round(fast.rate / GB) == 40 and round(fast.hours_to(80), 1) == 1.5
    assert storage.notice_due(fast, SETTINGS, None, now) == "soon"
    text = storage.forecast_text(fast, SETTINGS)
    assert "growing 40.0 GB/h" in text and "80 % in about 1 h 30 min" in text and "full in about 6 h 30 min" in text
    assert round(cleanup_run.need(fast, SETTINGS) / GB) == 130  # to stay below the target for 4 h at 40 GB/h: 160 GB grown, 30 GB room
    assert storage.notice_due(_forecast([(0, 74), (60, 76)], now), SETTINGS, None, now) == "soon"  # 80 % in 2 h: early, a run is cheap
    assert storage.notice_due(_forecast([(0, 74), (60, 75)], now), SETTINGS, None, now) is None  # 80 % in 5 h: not yet

    slow = _forecast([(0, 73), (60, 74)], now)  # 80 % in 6 h: not yet, but it looks every few minutes
    assert storage.notice_due(slow, SETTINGS, None, now) is None
    assert storage.next_check(slow, SETTINGS, 3600) == storage.FAST_SECONDS
    calm = _forecast([(0, 60), (60, 60)], now)
    assert storage.notice_due(calm, SETTINGS, None, now) is None and storage.next_check(calm, SETTINGS, 3600) == 3600
    assert storage.notice_due(_forecast([(0, 81)], now), SETTINGS, None, now) == "over"  # at the target, growth unknown


def test_a_notice_is_repeated_only_when_it_gets_clearly_worse_or_as_a_reminder():
    now = datetime(2026, 11, 20, 1)
    soon = _forecast([(0, 70), (60, 74)], now)
    last = storage.notice_record("soon", soon, now, ["P"], SETTINGS)
    later = now + timedelta(minutes=10)
    assert storage.notice_due(_forecast([(0, 71), (60, 75)], later), SETTINGS, last, later) is None  # the same, told already
    assert storage.notice_due(_forecast([(0, 77), (60, 81)], later), SETTINGS, last, later) == "over"  # crossed it now

    last = storage.notice_record("over", _forecast([(0, 82)], now), now, ["P"], SETTINGS)
    half = now + timedelta(minutes=30)
    assert storage.notice_due(_forecast([(0, 82), (30, 82)], half), SETTINGS, last, half) is None
    assert storage.notice_due(_forecast([(0, 87)], half), SETTINGS, last, half) == "over"  # 5 points worse
    hour = now + timedelta(hours=1, minutes=5)
    assert storage.notice_due(_forecast([(0, 82)], hour), SETTINGS, last, hour) is None  # not growing: reminded only after 6 h
    assert storage.notice_due(_forecast([(0, 83)], hour), SETTINGS, last, hour) == "over"  # still growing: hourly
    assert storage.notice_due(_forecast([(0, 82)], now + timedelta(hours=6)), SETTINGS, last, now + timedelta(hours=6)) == "over"

    cleaned = _forecast([(0, 70)], hour)
    assert storage.closes(cleaned, SETTINGS, last) and not storage.closes(_forecast([(0, 78)], hour), SETTINGS, last)
    closed = {**last, "closed": True}
    assert not storage.closes(cleaned, SETTINGS, closed)
    assert storage.notice_due(_forecast([(0, 81)], half), SETTINGS, closed, half) is None
    assert storage.notice_due(_forecast([(0, 81)], hour), SETTINGS, closed, hour) == "over"  # a new time


def _volume(percent):
    return VolumeUsage(paths=["/workspaces", "/home/agent"], fsid=1, total=100 * GB, used=percent * GB, free=(100 - percent) * GB)


def _told(fake, text):
    return [s.prompt for s in fake.specs if text in s.prompt]


def _cleanup_runs(client):
    async def runs():
        async with sessionmaker()() as s:
            return list(await s.scalars(select(Run).where(Run.trigger == RunTrigger.CLEANUP)))

    return client.portal.call(runs)


def test_a_failed_cleanup_run_is_tried_again_and_the_manager_hears_it_once_without_a_turn(client, project):
    pid, slug = project["id"], project["slug"]
    wait_for(lambda: idle(client, pid))
    manager = agents_by_slug(client, pid)["manager"]
    fake = client.app_ref.state.runner
    fake.machine_usage = MachineUsage(volumes=[_volume(85)], folders=[FolderUsage(path=f"/workspaces/{slug}/manager", kind="workspace", bytes=40 * GB)], measured_at=time.time())
    fake.candidates = [
        CleanupCandidate(path=f"/workspaces/{slug}/manager/repo/target", what="build", bytes=30 * GB, safety="busy"),
        CleanupCandidate(path="/home/agent/fw-jobs", what="home", bytes=26 * GB, safety="unsure", why="fw-jobs/run.log is not in a clone"),
    ]
    cleanups = client.app_ref.state.cleanup.cleanups
    assert _tick(client) == storage.FAST_SECONDS
    client.portal.call(cleanups.wait)
    assert not getattr(fake, "cleanups", [])  # below the emergency level nothing goes by itself
    (note,) = [t for t in _inbox(client, manager["id"]) if "Disk space" in t]
    assert note.startswith("Disk space: 85 % used") and "Demo Project uses the most room: 40.0 GB in its folders." in note
    assert "No cleanup run: the cleanup model claude-haiku-5-5 (Claude) could not be used: its answer held no JSON. PlainBoard tries again in about 15 min; nothing to do." in note
    assert "Clean up" not in note and "delete_cleanup" not in note
    view = client.get("/api/usage").json()["storage"]
    assert view["notify_percent"] == 80 and view["emergency_percent"] == 97 and round(view["percent"]) == 85
    assert [n["reason"] for n in view["notices"]] == ["over"]

    _tick(client, utcnow() + timedelta(minutes=5))
    _tick(client, utcnow() + timedelta(minutes=10))
    client.portal.call(cleanups.wait)
    assert len(client.get("/api/usage").json()["storage"]["notices"]) == 1 and len(_cleanup_runs(client)) == 1  # no spam, no retry yet
    _tick(client, utcnow() + timedelta(minutes=20))
    client.portal.call(cleanups.wait)
    assert len(_cleanup_runs(client)) == 2  # tried again
    assert len([t for t in _inbox(client, manager["id"]) if "Disk space" in t]) == 1  # heard once
    wait_for(lambda: idle(client, pid))
    assert not _told(fake, "Disk space") and not getattr(fake, "cleanups", [])  # never a turn of the manager for it


def test_above_the_target_the_manager_is_woken_only_to_ask_about_work_only_a_person_can_free(client, project):
    pid, slug = project["id"], project["slug"]
    wait_for(lambda: idle(client, pid))
    fake = client.app_ref.state.runner
    ws, target, workdir = f"/workspaces/{slug}/manager", f"/workspaces/{slug}/manager/repo/target", f"/workspaces/{slug}/manager/ws-2"
    fake.machine_usage = MachineUsage(volumes=[_volume(70)], folders=[FolderUsage(path=ws, kind="workspace", bytes=10 * GB)], measured_at=time.time() - 1800)
    fake.candidates = [
        CleanupCandidate(path=target, what="build", bytes=GB, safety="safe"),
        CleanupCandidate(path=workdir, what="workdir", bytes=6 * GB, safety="unsure", why="uncommitted changes"),
    ]

    async def complete(spec):
        return CompletionResult(text=json.dumps({"delete": [target]}))

    fake.complete = complete
    cleanups = client.app_ref.state.cleanup.cleanups
    start = utcnow()
    _tick(client, start)
    fake.machine_usage = MachineUsage(volumes=[_volume(85)], folders=[FolderUsage(path=ws, kind="workspace", bytes=25 * GB)], measured_at=time.time())
    _tick(client, start + timedelta(minutes=15))
    client.portal.call(cleanups.wait)
    wait_for(lambda: idle(client, pid) and _told(fake, "Ask Manager"))
    (prompt,) = _told(fake, "Disk space")
    assert f"Growing fastest (in the 30 min between the last two measurements): {ws} +15.0 GB." in prompt
    assert f"Deleted 1.0 GB: {target} 1.0 GB." in prompt and "Clean up" not in prompt
    assert f"- Ask Manager to say whether it holds work (push it) or can go: 6.0 GB {workdir}: extra work folder of Manager; unsure: uncommitted changes" in prompt

    _tick(client, start + timedelta(hours=7))  # the reminder: nothing new to ask, no turn
    client.portal.call(cleanups.wait)
    wait_for(lambda: idle(client, pid))
    assert len(_told(fake, "Disk space")) == 1


def test_near_full_safe_things_go_by_themselves_and_the_manager_hears_what(client, project):
    pid, slug = project["id"], project["slug"]
    wait_for(lambda: idle(client, pid))
    fake = client.app_ref.state.runner
    fake.machine_usage = MachineUsage(volumes=[_volume(98)])
    fake.cleanup_result = CleanupResult(freed=10 * GB, items=[CleanedItem(path=f"/workspaces/{slug}/gone", what="folder", bytes=10 * GB)])
    _tick(client)
    (spec,) = fake.cleanups
    assert spec.level == "soft" and spec.need == 18 * GB  # down to the target
    manager = agents_by_slug(client, pid)["manager"]
    (prompt,) = [t for t in _inbox(client, manager["id"]) if "PlainBoard deleted by itself" in t]
    assert f"/workspaces/{slug}/gone (folder) 10.0 GB" in prompt and "Now about 88 % used" in prompt and "Disk space: 88 % used" in prompt
    assert "Nothing of your project can go now by the safety rules: no cleanup run." in prompt and not _told(fake, "Disk space")  # no turn for it
    (done,) = client.get("/api/usage").json()["cleanups"]
    assert done["level"] == "emergency" and done["freed"] == 10 * GB
    _tick(client, utcnow() + timedelta(minutes=5))
    assert len(fake.cleanups) == 1  # not again within the hour

    assert client.put("/api/settings", json={"values": {"cleanup": False}}).status_code < 300
    _tick(client, utcnow() + timedelta(hours=2))
    assert len(fake.cleanups) == 1  # switched off


def test_a_busy_agents_folder_is_left_to_the_manager(client, project):
    pid, slug = project["id"], project["slug"]
    wait_for(lambda: idle(client, pid))
    manager = agents_by_slug(client, pid)["manager"]

    async def running_job() -> None:
        async with sessionmaker()() as s:
            s.add(Job(project_id=pid, agent_id=manager["id"], runner_id="j-busy", command="cargo build"))
            await s.commit()

    client.portal.call(running_job)
    fake = client.app_ref.state.runner
    fake.machine_usage = MachineUsage(volumes=[_volume(98)])
    _tick(client)
    assert f"/workspaces/{slug}/manager" not in {f.path for f in fake.cleanups[-1].folders}  # the emergency cleanup leaves it alone
    assert next(f for f in fake.candidate_specs[-1].folders if f.path == f"/workspaces/{slug}/manager").busy  # the manager sees it, marked busy


def _inbox(client, agent_id):
    async def read():
        async with sessionmaker()() as s:
            return [i.text for i in await s.scalars(select(InboxItem).where(InboxItem.agent_id == agent_id))]

    return client.portal.call(read)


def test_a_cleanup_run_of_its_own_decides_and_the_manager_hears_it_without_a_turn(client, project):
    pid, slug = project["id"], project["slug"]
    wait_for(lambda: idle(client, pid))
    manager = agents_by_slug(client, pid)["manager"]
    fake = client.app_ref.state.runner
    target, workdir, kept = f"/workspaces/{slug}/manager/repo/target", f"/workspaces/{slug}/manager/ws-2", f"/workspaces/{slug}/gone"
    fake.machine_usage = MachineUsage(volumes=[_volume(85)])
    fake.candidates = [
        CleanupCandidate(path=target, what="build", bytes=30 * GB, safety="safe"),
        CleanupCandidate(path=workdir, what="workdir", bytes=6 * GB, safety="unsure", why="uncommitted changes"),
        CleanupCandidate(path=kept, what="folder", bytes=2 * GB, safety="keep", why="repo has unpushed commits"),
    ]
    asked = []

    async def complete(spec):
        asked.append(spec)
        return CompletionResult(text=json.dumps({"delete": [target, kept, "/etc"], "keep": [{"path": workdir, "why": "may hold work"}]}), input_tokens=300, output_tokens=40)

    fake.complete = complete
    assert client.patch(f"/api/projects/{pid}", json={"cleanup_model": "claude-sonnet-5-5", "cleanup_effort": "low"}).json()["cleanup_effort"] == "low"
    cleanups = client.app_ref.state.cleanup.cleanups
    _tick(client)
    client.portal.call(cleanups.wait)
    (spec,) = asked
    assert (spec.provider, spec.model, spec.effort, spec.system_prompt) == ("claude_code", "claude-sonnet-5-5", "low", prompts.CLEANUP_SYSTEM)
    assert spec.prompt.startswith("Disk space: 85 % used") and "free 8.0 GB." in spec.prompt  # to a little below the target
    assert f"Safe (made again when needed):\n- 30.0 GB {target}: build output of Manager; safe" in spec.prompt  # the same lines as list_cleanup
    assert workdir not in spec.prompt  # unsure ones are never the model's to delete
    assert kept not in spec.prompt  # kept ones are not even offered
    assert [(d.paths, d.force) for d in fake.deletes] == [([target], False)]  # only what was offered
    (note,) = [t for t in _inbox(client, manager["id"]) if "cleanup run" in t]
    assert "A cleanup run (claude-sonnet-5-5 (Claude)) decided for you" in note and f"Deleted 30.0 GB: {target} 30.0 GB." in note
    assert "Unsure, not deleted" in note and f"- 6.0 GB {workdir}: extra work folder of Manager; unsure: uncommitted changes" in note
    assert not _told(fake, "Disk space")  # no turn of the manager

    async def runs():
        async with sessionmaker()() as s:
            return list(await s.scalars(select(Run).where(Run.trigger == RunTrigger.CLEANUP)))

    (run,) = client.portal.call(runs)
    assert run.agent_id == manager["id"] and run.input_tokens == 300 and run.input_text == ""
    assert client.get("/api/usage").json()["cleanups"][0]["by"] == "Cleanup run (claude-sonnet-5-5 (Claude))"

    _tick(client, utcnow() + timedelta(hours=7))  # the reminder: what was left alone is not offered again, nothing new
    client.portal.call(cleanups.wait)
    assert len(asked) == 1 and len(client.get("/api/usage").json()["storage"]["notices"]) == 2


def _results(client, agent_id):
    messages = client.get(f"/api/agents/{agent_id}/conversation").json()["messages"]
    return [m["meta"]["result"] for m in messages if m["kind"] == "tool" and "result" in m["meta"]]


def test_the_manager_lists_and_deletes_only_his_projects_data_by_the_safety_rules(client, project):
    pid, slug = project["id"], project["slug"]
    other = client.post("/api/projects", json={"name": "Other Project", "description": "Someone else's"}).json()
    wait_for(lambda: idle(client, pid) and idle(client, other["id"]))
    manager = agents_by_slug(client, pid)["manager"]
    fake = client.app_ref.state.runner
    fake.machine_usage = MachineUsage(volumes=[_volume(85)])
    safe, busy, kept = f"/workspaces/{slug}/manager/repo/target", f"/workspaces/{slug}/manager/web/node_modules", f"/workspaces/{slug}/gone"
    theirs, shared = f"/workspaces/{other['slug']}/manager/repo/target", "/home/agent/scratch"
    workdir, gone = f"/workspaces/{slug}/manager/ws-2", f"/workspaces/{slug}/manager/ws-old/target"
    fake.candidates = [
        CleanupCandidate(path=workdir, what="workdir", bytes=6 * GB, safety="busy"),
        CleanupCandidate(path=safe, what="build", bytes=5 * GB, safety="safe"),
        CleanupCandidate(path=busy, what="build", bytes=3 * GB, safety="busy"),
        CleanupCandidate(path=kept, what="folder", bytes=2 * GB, safety="keep", why="repo has unpushed commits"),
        CleanupCandidate(path=theirs, what="build", bytes=9 * GB, safety="safe"),
        CleanupCandidate(path=shared, what="home", bytes=4 * GB, safety="safe"),
    ]
    calls = [
        "TOOL list_cleanup {}",
        "TOOL delete_cleanup " + json.dumps({"paths": [safe, busy, kept, theirs, shared, "/etc", gone + "/"]}),
        "TOOL delete_cleanup " + json.dumps({"paths": [workdir, busy, kept, theirs, shared], "force": True}),
    ]
    assert client.post(f"/api/agents/{manager['id']}/messages", json={"text": "\n".join(calls)}).status_code == 202
    wait_for(lambda: idle(client, pid) and len(_results(client, manager["id"])) >= 3)
    listed, first, forced = _results(client, manager["id"])[-3:]
    assert "Safe (made again when needed):\n- 5.0 GB " + safe in listed and "Kept (work that is nowhere else, or tools; delete_cleanup won't" in listed
    assert f"- 6.0 GB {workdir}: extra work folder of Manager; busy: Manager works now" in listed
    assert theirs not in listed  # another project's data is not even shown
    assert {s.wait for s in fake.candidate_specs} == {storage.LIST_WAIT}  # a tool call answers in time, with earlier sizes if need be
    assert "6 not measured yet (measuring goes on)" in listed
    assert "Shared, not yours (4.0 GB;" in listed and "- 4.0 GB /home/agent/scratch: home folder, shared: whose is unknown (no name, script, file, job or command of a project names it); safe" in listed
    assert first.startswith("Deleted 5.0 GB: " + safe) and f"{busy}: busy" in first and f"{kept}: keep" in first
    refused = f"Refused, not in your project's folders (only its own data can be deleted; give the paths as list_cleanup shows them): {theirs}, {shared}, /etc."
    assert refused in first and f"{gone}: gone already" in first  # in its own folders, but no candidate (any more): the runner says why
    assert forced.startswith(f"Deleted 9.0 GB: {workdir} 6.0 GB, {busy}") and f"{kept}: keep" in forced and f"{theirs}, {shared}." in forced  # force changes nothing about whose it is
    assert [d.paths for d in fake.deletes] == [[safe, busy, kept, gone], [workdir, busy, kept]]
    assert next(f for f in fake.candidate_specs[-1].folders if f.path == f"/workspaces/{slug}/manager").clones is not None  # extra work folders are offered
    assert any(c.path == theirs for c in fake.candidates)

    async def events():
        async with sessionmaker()() as s:
            return list(await s.scalars(select(FlowEvent).where(FlowEvent.kind == "storage.cleaned")))

    assert [e.data["level"] for e in client.portal.call(events)] == ["manager", "manager"]
    assert [c["by"] for c in client.get("/api/usage").json()["cleanups"]] == ["Manager", "Manager"]


def test_a_home_folder_is_a_projects_by_its_name_commands_scripts_or_clones_and_only_one_projects():
    mine, paw, pawtools = Project(id=1, name="Mine", slug="mine"), Project(id=2, name="PaperPaw", slug="paperpaw"), Project(id=3, name="Paw Tools", slug="pawtools")
    mine.setup_script = "mkdir -p $HOME/mine-venvs\n"
    repos = [
        Repository(project_id=2, name="paperpaw", url="https://github.com/acme/paperpaw.git", quick_check_command="CARGO_TARGET_DIR=~/.cache/ck-target cargo check", check_command=""),
        Repository(project_id=1, name="mine", url="https://github.com/acme/mine", check_command="", quick_check_command=""),
        Repository(project_id=3, name="paperpaw-tools", url="https://github.com/acme/paperpaw-tools", check_command="", quick_check_command=""),
    ]
    keys = {storage._repo_key(r.url): r.project_id for r in repos}
    o = storage.Owners([mine, paw, pawtools], repos, keys, "/workspaces")

    def owner(path, what="home", **kw):
        return storage.owner(CleanupCandidate(path=path, what=what, safety="safe", **kw), o)

    assert owner("/home/agent/.cache/paperpaw-quick-check", "cache") == (2, "its name")
    assert owner("/home/agent/paperpaw_scratch") == (2, "its name")
    assert owner("/home/agent/paperpawx")[0] is None  # not as a whole word
    assert owner("/home/agent/.cache/ck-target", "cache") == (2, "used by the quick check of paperpaw")
    assert owner("/home/agent/.cache/ck-target-old", "cache")[0] is None
    assert owner("/home/agent/mine-venvs") == (1, "its name, used by the setup script")
    assert owner("/home/agent/scripts-out", mentioned=["/workspaces/mine/dev"]) == (1, "named in files in your workspaces")
    assert owner("/home/agent/fw-jobs", remotes=["git@github.com:acme/paperpaw.git"]) == (2, "its clones are of your repositories")
    # ambiguous: shared
    assert owner("/home/agent/.cache/paperpaw-tools-build", "cache") == (None, "unclear whose: it matches PaperPaw and Paw Tools")
    assert owner("/home/agent/dt-jobs", remotes=["git@github.com:acme/paperpaw.git", "https://github.com/acme/mine.git"])[0] is None
    assert owner("/home/agent/tgt", remotes=["https://github.com/acme/paperpaw", "https://github.com/rust-lang/cargo"]) == (None, "unclear whose: it holds clones of other repositories too")
    assert owner("/home/agent/.cache/sccache", "cache", tool="sccache") == (None, "sccache's shared cache, PlainBoard trims it itself")
    assert owner("/home/agent/stuff") == (None, "")


def test_the_manager_deletes_a_cache_of_his_project_and_another_manager_cannot(client, project):
    pid, slug = project["id"], project["slug"]
    other = client.post("/api/projects", json={"name": "Other Project", "description": "Someone else's"}).json()
    wait_for(lambda: idle(client, pid) and idle(client, other["id"]))
    fake = client.app_ref.state.runner
    fake.machine_usage = MachineUsage(volumes=[_volume(85)])
    cache = f"/home/agent/.cache/{slug}-quick-check"
    fake.candidates = [CleanupCandidate(path=cache, what="cache", bytes=37 * GB, safety="safe", entries={"set1": 30 * GB, "set2": 7 * GB}, modified=time.time() - 7200)]
    theirs = agents_by_slug(client, other["id"])["manager"]
    call = "TOOL list_cleanup {}\nTOOL delete_cleanup " + json.dumps({"paths": [cache]})
    assert client.post(f"/api/agents/{theirs['id']}/messages", json={"text": call}).status_code == 202
    wait_for(lambda: idle(client, other["id"]) and len(_results(client, theirs["id"])) >= 2)
    listed, refused = _results(client, theirs["id"])[-2:]
    assert f"{cache}: cache, shared; safe" not in listed and cache not in listed  # another project's: not even shown
    assert refused == f"Refused, not in your project's folders (only its own data can be deleted; give the paths as list_cleanup shows them): {cache}."

    manager = agents_by_slug(client, pid)["manager"]
    assert client.post(f"/api/agents/{manager['id']}/messages", json={"text": call}).status_code == 202
    wait_for(lambda: idle(client, pid) and len(_results(client, manager["id"])) >= 2)
    listed, deleted = _results(client, manager["id"])[-2:]
    assert f"- 37.0 GB {cache}: cache, yours: its name; safe (last changed 2 h ago; holds set1 30.0 GB, set2 7.0 GB)" in listed
    assert deleted.startswith(f"Deleted 37.0 GB: {cache}")


def test_above_the_target_shared_caches_are_trimmed_and_their_users_hear_it(client, project):
    pid, slug = project["id"], project["slug"]
    other = client.post("/api/projects", json={"name": "Other Project", "description": "Someone else's"}).json()
    wait_for(lambda: idle(client, pid) and idle(client, other["id"]))
    manager, theirs = agents_by_slug(client, pid)["manager"], agents_by_slug(client, other["id"])["manager"]
    fake = client.app_ref.state.runner
    sccache = "/home/agent/.cache/sccache"
    fake.trim_result = CleanupResult(freed=8 * GB, items=[CleanedItem(path=sccache, what="cache", bytes=8 * GB, users=[f"/workspaces/{slug}/manager"])])
    fake.machine_usage = MachineUsage(volumes=[_volume(78)])
    _tick(client)
    assert not getattr(fake, "trims", [])  # below the target nothing is trimmed

    fake.machine_usage = MachineUsage(volumes=[_volume(84)])
    _tick(client, utcnow() + timedelta(minutes=5))
    (spec,) = fake.trims
    assert spec.need == 7 * GB and spec.large == storage.TRIM_LARGE and spec.keep == storage.TRIM_KEEP  # to a little below the target
    (told,) = [t for t in _inbox(client, manager["id"]) if "trimmed shared caches" in t]
    assert f"{sccache} by 8.0 GB" in told and "84 % used" in told
    assert not [t for t in _inbox(client, theirs["id"]) if "trimmed" in t]  # its project does not use it
    assert client.get("/api/usage").json()["cleanups"][0]["level"] == "trim"
    _tick(client, utcnow() + timedelta(minutes=10))
    assert len(fake.trims) == 1  # not again soon

    assert client.put("/api/settings", json={"values": {"cleanup": False}}).status_code < 300
    _tick(client, utcnow() + timedelta(hours=4))
    assert len(fake.trims) == 1  # switched off


def test_the_regular_cleanup_keeps_the_disk_small_below_the_target_and_the_manager_hears_it(client, project):
    pid, slug = project["id"], project["slug"]
    wait_for(lambda: idle(client, pid))
    manager = agents_by_slug(client, pid)["manager"]
    fake = client.app_ref.state.runner
    target, gone, extra, unsure, busy = (f"/workspaces/{slug}/manager/repo/target", f"/workspaces/{slug}/gone", f"/workspaces/{slug}/manager/ws-2", f"/workspaces/{slug}/manager/ws-3", f"/workspaces/{slug}/manager/web/node_modules")
    fake.machine_usage = MachineUsage(volumes=[_volume(60)])
    fake.cleanup_result = CleanupResult(freed=GB, items=[CleanedItem(path=f"/tmp/{slug}-parity1", what="tmp", bytes=GB)])
    fake.candidates = [
        CleanupCandidate(path=target, what="build", bytes=9 * GB, safety="safe"),
        CleanupCandidate(path=gone, what="folder", bytes=4 * GB, safety="safe"),
        CleanupCandidate(path=extra, what="workdir", bytes=3 * GB, safety="safe"),
        CleanupCandidate(path=unsure, what="workdir", bytes=2 * GB, safety="unsure", why="notes.txt is not in a clone"),
        CleanupCandidate(path=busy, what="build", bytes=2 * GB, safety="busy"),
    ]
    watcher = client.app_ref.state.cleanup
    _tick(client)
    client.portal.call(watcher.wait_regular)
    (spec,) = fake.cleanups
    assert spec.tmp_days == storage.TMP_DAYS and not spec.folders  # logs, old cache files, temp leftovers: no agent folder
    (trim,) = fake.trims
    assert trim.need == storage.ROUTINE_TRIM and trim.large == storage.TRIM_LARGE  # whatever the disk
    assert [d.paths for d in fake.deletes] == [[gone, extra]]  # the build output's agent worked just now: it stays for now
    assert not any(d.force for d in fake.deletes)
    (note,) = [t for t in _inbox(client, manager["id"]) if "Regular cleanup" in t]
    assert f"{gone} 4.0 GB" in note and f"{extra} 3.0 GB" in note and f"/tmp/{slug}-parity1 1.0 GB" in note
    assert f"- 2.0 GB {unsure}: extra work folder of Manager; unsure: notes.txt is not in a clone" in note and busy not in note
    assert not _told(fake, "Regular cleanup")  # no turn
    (done,) = client.get("/api/usage").json()["cleanups"]
    assert done["level"] == "routine" and done["freed"] == 8 * GB

    _tick(client, utcnow() + timedelta(hours=2))
    client.portal.call(watcher.wait_regular)
    assert len(fake.trims) == 1  # once a day

    _tick(client, utcnow() + timedelta(hours=25))
    client.portal.call(watcher.wait_regular)
    assert len(fake.trims) == 2 and fake.deletes[-1].paths == [target]  # idle long enough now
    note = [t for t in _inbox(client, manager["id"]) if "Regular cleanup" in t][-1]
    assert unsure not in note  # named once

    assert client.put("/api/settings", json={"values": {"cleanup": False}}).status_code < 300
    _tick(client, utcnow() + timedelta(hours=50))
    client.portal.call(watcher.wait_regular)
    assert len(fake.trims) == 2  # switched off


def test_the_regular_sweep_deletes_build_outputs_nobody_uses_while_their_agents_work_and_above_the_target_the_biggest_first(client, project):
    pid, slug = project["id"], project["slug"]
    wait_for(lambda: idle(client, pid))
    manager = agents_by_slug(client, pid)["manager"]
    fake = client.app_ref.state.runner
    watcher = client.app_ref.state.cleanup
    base = f"/workspaces/{slug}/manager"
    old, hot, deps, used, fresh = (f"{base}/repo/target", f"{base}/.scratch/target", f"{base}/web/node_modules", f"{base}/game/target", f"{base}/x/target")
    now = time.time()
    fake.machine_usage = MachineUsage(volumes=[_volume(60)])
    fake.candidates = [
        CleanupCandidate(path=old, what="build", bytes=9 * GB, safety="busy", unused=True, modified=now - 4 * 3600),
        CleanupCandidate(path=hot, what="build", bytes=12 * GB, safety="busy", unused=True, modified=now - 3600),
        CleanupCandidate(path=deps, what="build", bytes=6 * GB, safety="safe", unused=True, modified=now - 5 * 3600),
        CleanupCandidate(path=used, what="build", bytes=20 * GB, safety="busy", unused=False, modified=now - 5 * 3600),  # a process works in it
        CleanupCandidate(path=fresh, what="build", bytes=3 * GB, safety="safe", unused=True, modified=now),
    ]
    _tick(client)
    client.portal.call(watcher.wait_regular)
    assert [d.paths for d in fake.deletes if d.unused] == [[old]]  # below the target: compile results untouched for hours, also of a member at work
    (note,) = [t for t in _inbox(client, manager["id"]) if "PlainBoard deleted build outputs" in t]
    assert f"{old} 9.0 GB" in note and "untouched for 3 h" in note
    assert not _told(fake, "deleted build outputs")  # no turn
    assert client.get("/api/usage").json()["cleanups"][0]["level"] == "builds"

    storage.TREND.samples = []
    fake.machine_usage = MachineUsage(volumes=[_volume(84)])
    _tick(client, utcnow() + timedelta(minutes=25))
    assert [d.paths for d in fake.deletes if d.unused][-1] == [hot, deps]  # above: the biggest first until 10 points below the target
    note = [t for t in _inbox(client, manager["id"]) if "PlainBoard deleted build outputs" in t][-1]
    assert "84 % used" in note and f"{hot} 12.0 GB" in note and used not in note and fresh not in note


def test_the_regular_cleanup_after_an_assignment_deletes_only_that_agents_extra_work_folders(client, project):
    pid, slug = project["id"], project["slug"]
    wait_for(lambda: idle(client, pid))
    manager = agents_by_slug(client, pid)["manager"]
    fake = client.app_ref.state.runner
    watcher = client.app_ref.state.cleanup
    fake.machine_usage = MachineUsage(volumes=[_volume(50)])
    _tick(client)  # the daily one
    client.portal.call(watcher.wait_regular)
    extra, kept, target = f"/workspaces/{slug}/manager/wt", f"/workspaces/{slug}/manager/ws", f"/workspaces/{slug}/manager/repo/target"
    fake.candidates = [
        CleanupCandidate(path=extra, what="workdir", bytes=GB, safety="safe"),
        CleanupCandidate(path=kept, what="workdir", bytes=GB, safety="keep", why="ws has unpushed commits"),
        CleanupCandidate(path=target, what="build", bytes=5 * GB, safety="safe"),
        CleanupCandidate(path=f"/workspaces/{slug}/manager/.scratch", what="workdir", bytes=512, safety="safe"),  # an older runner
        CleanupCandidate(path=f"/workspaces/{slug}/manager/.scratch/tiny", what="workdir", bytes=4096, safety="safe"),
    ]

    async def ended(at=1):
        async with sessionmaker()() as s:
            s.add(Assignment(project_id=pid, agent_id=manager["id"], title="Done", instructions="x", status="done", finished_at=utcnow() + timedelta(minutes=at)))
            await s.commit()

    client.portal.call(ended)
    deletes = len(getattr(fake, "deletes", []))
    _tick(client, utcnow() + timedelta(minutes=5))
    client.portal.call(watcher.wait_regular)
    assert not fake.candidate_specs[-1].home and [f.path for f in fake.candidate_specs[-1].folders] == [f"/workspaces/{slug}/manager"]
    assert [d.paths for d in fake.deletes[deletes:]] == [[extra]]  # not the build output, not what is kept
    (note,) = [t for t in _inbox(client, manager["id"]) if "assignment ended" in t]
    assert f"{extra} 1.0 GB" in note and "Nothing to do." in note
    assert client.get("/api/usage").json()["cleanups"][0]["level"] == "after"
    _tick(client, utcnow() + timedelta(minutes=10))
    client.portal.call(watcher.wait_regular)
    assert len(fake.deletes) == deletes + 1  # each ended assignment once

    small = f"/workspaces/{slug}/manager/.scratch/wt"
    fake.candidates = [CleanupCandidate(path=small, what="workdir", bytes=5 * 2**20, safety="safe")]
    client.portal.call(ended, 12)
    _tick(client, utcnow() + timedelta(minutes=15))
    client.portal.call(watcher.wait_regular)
    assert fake.deletes[-1].paths == [small] and len([t for t in _inbox(client, manager["id"]) if "assignment ended" in t]) == 1  # no note for 5 MB
    assert client.get("/api/usage").json()["cleanups"][0]["level"] == "after"


def test_folders_of_the_home_go_to_the_project_whose_members_name_them_and_a_mixed_one_is_split():
    from plainboard.services import home_refs

    assert home_refs.named('{"command": "cd ~/scratch/k483 && cargo build --target-dir $HOME/work/a88-fp-target"}') == {"scratch", "scratch/k483", "work", "work/a88-fp-target"}
    assert home_refs.named("ls /home/agent/dt-jobs/b434/x ~/.cache/pp ~/.ssh/id /workspaces/p/home/x/y") == {"dt-jobs", "dt-jobs/b434", ".cache/pp"}
    mine, paw = Project(id=1, name="Mine", slug="mine"), Project(id=2, name="PaperPaw", slug="paperpaw")
    dev, fw = Agent(id=11, project_id=1, name="Dev"), Agent(id=21, project_id=2, name="Firmware")
    refs = home_refs.Refs()
    refs.add({"scratch", "scratch/k1", "dt-jobs/b1", "dt-jobs/b2"}, fw.id, utcnow())
    refs.add({"scratch"}, dev.id, utcnow())
    refs.add({"scratch/old"}, dev.id, utcnow() - timedelta(days=home_refs.DAYS + 1))  # too long ago
    o = storage.Owners([mine, paw], [], {}, "/workspaces", [dev, fw], refs)

    def home(path, parent="", **kw):
        return CleanupCandidate(path=f"/home/agent/{path}", what="home", safety="unsure", parent=f"/home/agent/{parent}" if parent else "", **kw)

    found = [
        home("scratch"),
        home("scratch/k1", "scratch"),
        home("scratch/k2", "scratch", agents=[dev.id]),  # a process of Dev works in it
        home("scratch/old", "scratch"),
        home("paperpaw-jobs"),
        home("paperpaw-jobs/x", "paperpaw-jobs"),
        home("dt-jobs"),
        home("dt-jobs/b1", "dt-jobs"),
        home("dt-jobs/b2", "dt-jobs"),
    ]
    homes = {p.removeprefix("/home/agent/"): (pid, why, used) for p, (pid, why, used) in storage.home_owners(found, o).items()}
    assert "scratch" not in homes  # of several projects: offered folder by folder
    assert homes["scratch/k1"] == (2, "used by Firmware", {fw.id})
    assert homes["scratch/k2"] == (1, "used by Dev", {dev.id})
    assert homes["scratch/old"] == (None, storage.UNKNOWN, set())
    assert homes["paperpaw-jobs"][0] == 2 and "paperpaw-jobs/x" not in homes  # all of it one project's: as a whole
    assert homes["dt-jobs"] == (2, "all folders in it are yours", {fw.id}) and "dt-jobs/b1" not in homes  # nothing else names it


def _job(client, agent_id, pid, status="running"):
    """A job an action waits for (not a server): its agent's folder is in use."""

    async def add():
        async with sessionmaker()() as s:
            job = Job(project_id=pid, agent_id=agent_id, runner_id=f"j-{time.monotonic_ns()}", command="cargo build", action_run_id=1, status=status)
            s.add(job)
            await s.commit()
            return job.id

    return client.portal.call(add)


def _end_job(client, job_id):
    async def end():
        async with sessionmaker()() as s:
            (await s.get(Job, job_id)).status = "succeeded"
            await s.commit()

    client.portal.call(end)


def test_nothing_a_turn_or_job_uses_is_deleted_not_even_forced_and_it_is_looked_at_again_right_before(client, project):
    pid, slug = project["id"], project["slug"]
    wait_for(lambda: idle(client, pid))
    manager = agents_by_slug(client, pid)["manager"]
    fake = client.app_ref.state.runner
    target = f"/workspaces/{slug}/manager/repo/target"
    fake.machine_usage = MachineUsage(volumes=[_volume(85)])
    fake.candidates = [CleanupCandidate(path=target, what="build", bytes=30 * GB, safety="busy", unused=True, modified=time.time() - 5 * 3600)]

    async def look():
        async with sessionmaker()() as s:
            return await storage.listing(s, fake)

    found = client.portal.call(look)  # nothing runs yet: offered
    assert client.app_ref.state.cleanup.cleanups.offer(found, pid) and storage.sweep_items(found, time.time(), 0)
    job = _job(client, manager["id"], pid)  # a job starts after the look

    async def delete():
        async with sessionmaker()() as s:
            project_row = await s.get(Project, pid)
            agent = await s.get(Agent, manager["id"])
            return await storage.delete(s, fake, project_row, agent, [target], True, by="Cleanup run", found=found, gate=client.app_ref.state.runs.gate)

    result, _ = client.portal.call(delete)
    assert not result.items and result.skipped == [f"{target}: in use (a turn or job runs there); never deleted while it does"]
    assert not [d for d in getattr(fake, "deletes", []) if target in d.paths]  # the runner was not even asked

    found = client.portal.call(look)
    assert found.folders[0].locked and next(i for i in found.items if i.candidate.path == target).locked
    assert not client.app_ref.state.cleanup.cleanups.offer(found, pid)  # the cleanup run is not offered it
    assert not storage.sweep_items(found, time.time(), 100 * GB)  # nor does the sweep take it, unused as it looks
    _end_job(client, job)
    result, _ = client.portal.call(delete)
    assert [i.path for i in result.items] == [target]


def test_a_start_waits_while_its_folder_is_cleaned_and_near_full_the_cleanup_waits_for_the_gap_without_stopping_work(monkeypatch):
    import asyncio

    async def scenario():
        working = {"on": True}
        order = []

        async def is_working(_agent):
            return working["on"]

        gate = cleanup.Gate(is_working)

        async def work(drain):
            order.append(("drained", drain.paths))

        # A deletion in the folder: a start there waits for it.
        async with gate.closed(["/w/p/a"]):
            started = asyncio.create_task(_start(gate, order, turn=False))
            await asyncio.sleep(0.01)
            assert not order
            order.append("deleted")
        await started
        assert order == ["deleted", "job"]

        # Near full: the drain waits while work runs; a job started in a turn never waits for it.
        order.clear()
        gate.drains["/w/p/a"] = cleanup.Drain(1, ["/w/p/a/repo/target"], work)
        await _start(gate, order, turn=False)
        await gate.idle()
        assert order == ["job"] and "/w/p/a" in gate.drains
        working["on"] = False  # the gap: it goes before the next start
        await _start(gate, order, turn=True)
        assert order == ["job", ("drained", ["/w/p/a/repo/target"]), "turn"] and not gate.drains

        # Work that never pauses: after PATIENCE a turn's start waits for the gap (at most HOLD), then it goes.
        monkeypatch.setattr(cleanup, "PATIENCE", 0)
        monkeypatch.setattr(cleanup, "POLL", 0.01)
        order.clear()
        working["on"] = True
        gate.drains["/w/p/a"] = cleanup.Drain(1, ["/w/p/a/repo/target"], work)
        turn = asyncio.create_task(_start(gate, order, turn=True))
        await asyncio.sleep(0.05)
        assert not order  # held while the job runs
        working["on"] = False
        await turn
        assert order == [("drained", ["/w/p/a/repo/target"]), "turn"]

        monkeypatch.setattr(cleanup, "HOLD", 0.05)  # never for ever: after HOLD the turn starts anyway, the drain waits on
        order.clear()
        working["on"] = True
        gate.drains["/w/p/a"] = cleanup.Drain(1, ["/w/p/a/repo/target"], work)
        await _start(gate, order, turn=True)
        assert order == ["turn"] and "/w/p/a" in gate.drains

    asyncio.run(scenario())


async def _start(gate, order, turn):
    async with gate.start("/w/p/a", 1, turn=turn):
        order.append("turn" if turn else "job")


def test_near_full_build_outputs_of_a_member_at_work_go_in_the_gap_after_its_job(client, project):
    pid, slug = project["id"], project["slug"]
    wait_for(lambda: idle(client, pid))
    manager = agents_by_slug(client, pid)["manager"]
    fake = client.app_ref.state.runner
    gate = client.app_ref.state.runs.gate
    target = f"/workspaces/{slug}/manager/repo/target"
    fake.machine_usage = MachineUsage(volumes=[_volume(98)])
    fake.candidates = [CleanupCandidate(path=target, what="build", bytes=30 * GB, safety="busy", unused=True, modified=time.time())]
    job = _job(client, manager["id"], pid)
    _tick(client)
    assert f"/workspaces/{slug}/manager" not in {f.path for f in fake.cleanups[-1].folders}  # the emergency cleanup leaves it alone
    assert not [d for d in getattr(fake, "deletes", []) if target in d.paths]  # nothing stops the job
    assert gate.drains[f"/workspaces/{slug}/manager"].paths == [target]  # it waits for the gap

    _end_job(client, job)
    _tick(client, utcnow() + timedelta(minutes=5))  # the job ended: the gap
    assert [(d.paths, d.force) for d in fake.deletes if target in d.paths] == [([target], True)] and not gate.drains
    (note,) = [t for t in _inbox(client, manager["id"]) if "in the gap before its next turn or job" in t]
    assert f"{target} 30.0 GB" in note and "No work stopped" in note
    assert client.get("/api/usage").json()["cleanups"][0]["level"] == "gap"
