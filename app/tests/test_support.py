"""Support agents (#253): questions from outside through their own key, answered with only their permissions' tools."""

import json
from datetime import timedelta

from conftest import agents_by_slug, idle, runs_of, wait_for
from test_users import as_admin, new_user, sign_in

ASK = "/api/v1/support/requests"


def make(client, pid: int, **fields) -> dict:
    resp = client.post(f"/api/projects/{pid}/support-agents", json={"name": "Helper", **fields})
    assert resp.status_code == 201, resp.text
    return resp.json()


def ask(client, key: str, question: str, conversation: str = "", wait: int = 30):
    return client.post(ASK, json={"question": question, "conversation": conversation, "wait": wait}, headers={"Authorization": f"Bearer {key}"})


def manager_tool(client, pid: int, name: str, args: dict) -> str:
    manager = agents_by_slug(client, pid)["manager"]
    assert client.post(f"/api/agents/{manager['id']}/messages", json={"text": f"TOOL {name} {json.dumps(args)}"}).status_code == 202
    wait_for(lambda: idle(client, pid))
    messages = client.get(f"/api/agents/{manager['id']}/conversation").json()["messages"]
    return [m["meta"]["result"] for m in messages if m["kind"] == "tool" and "result" in m["meta"]][-1]


def test_a_support_agent_answers_through_its_key_without_tools_by_default(client, project):
    pid = project["id"]
    runner = client.app_ref.state.runner
    agent = make(client, pid, instructions="Be kind.", notes=["Never name customers."])
    key = agent["key"]
    assert key.startswith("pbsa_") and agent["key_hint"] == key[-4:] and agent["permissions"] == dict.fromkeys(("code", "tickets", "search", "notes", "ask_manager"), False)
    assert client.get(f"/api/projects/{pid}/support-agents/{agent['id']}").json()["key"] is None  # shown once
    assert all(a["name"] != "Helper" for a in client.get(f"/api/projects/{pid}/agents").json())  # not in the team

    resp = ask(client, key, "SAY Install it with pip.")
    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert body["status"] == "answered" and body["answer"] == "Install it with pip." and body["id"].startswith("sr_")
    spec = runner.specs[-1]
    assert spec.toolset == "none" and spec.bridge.tools == [] and spec.credentials.secrets == {} and spec.provider == "claude_code"
    assert "Never name customers." in spec.system_prompt and "Be kind." in spec.system_prompt and spec.prompt == "SAY Install it with pip."
    (run,) = runs_of(client, pid)
    assert run["trigger"] == "support" and run["input_text"] == ""
    assert client.get(f"{ASK}/{body['id']}", headers={"Authorization": f"Bearer {key}"}).json()["status"] == "answered"
    rows = client.get(f"/api/projects/{pid}/support-agents/{agent['id']}/requests").json()
    assert [r["id"] for r in rows] == [body["id"]] and rows[0]["cost_usd"] > 0


def test_only_the_tools_of_its_permissions_and_nothing_that_writes(client, project):
    pid = project["id"]
    runner = client.app_ref.state.runner
    agent = make(client, pid)
    lines = ['TOOL list_tasks {}', 'TOOL create_tasks {"tickets": [{"title": "Sneaky"}]}', 'TOOL create_note {"title": "n", "content": "c"}']
    answer = ask(client, agent["key"], "\n".join(lines)).json()["answer"]
    assert answer.count("is not available to you") == 3

    resp = client.patch(f"/api/projects/{pid}/support-agents/{agent['id']}", json={"permissions": {"tickets": True}})
    assert resp.json()["permissions"]["tickets"] is True
    answer = ask(client, agent["key"], "\n".join(lines)).json()["answer"]
    assert answer.count("is not available to you") == 2
    names = {t.name for t in runner.specs[-1].bridge.tools}
    assert {"list_tasks", "get_task"} <= names and not names & {"create_tasks", "create_note", "search_code", "read_code", "ask_manager", "add_comment"}
    assert client.get(f"/api/projects/{pid}/tasks").json() == [] and client.get(f"/api/projects/{pid}/notes").json() == []

    client.patch(f"/api/projects/{pid}/support-agents/{agent['id']}", json={"permissions": {"code": True}})
    spec = (ask(client, agent["key"], "SAY hi"), runner.specs[-1])[1]
    assert {t.name for t in spec.bridge.tools} >= {"search_code", "read_code"} and spec.workspace.path.endswith("/.ask") and spec.credentials.secrets == {}



def test_with_only_relevant_it_may_leave_a_message_unanswered(client, project):
    pid = project["id"]
    runner = client.app_ref.state.runner
    agent = make(client, pid)
    body = ask(client, agent["key"], "SAY NO_REPLY", "chat-1").json()
    assert body["status"] == "answered" and body["answer"] == "NO_REPLY" and "NO_REPLY" not in runner.specs[-1].system_prompt  # off by default

    assert client.patch(f"/api/projects/{pid}/support-agents/{agent['id']}", json={"only_relevant": True}).json()["only_relevant"] is True
    body = ask(client, agent["key"], "SAY NO_REPLY", "chat-1").json()
    assert body["status"] == "no_reply" and body["answer"] == "" and body["error"] == "" and "NO_REPLY" in runner.specs[-1].system_prompt
    assert ask(client, agent["key"], "SAY Use pip.", "chat-1").json()["answer"] == "Use pip."
    assert runner.specs[-1].resume_session_id is not None  # the chat goes on in its session


def test_the_manager_configures_it_but_never_its_permissions(client, project):
    pid = project["id"]
    out = manager_tool(client, pid, "support_agents", {"action": "create", "name": "Bot", "instructions": "Short answers.", "permissions": {"code": True}})
    assert "Created" in out
    (agent,) = client.get(f"/api/projects/{pid}/support-agents").json()
    assert agent["key_hint"] is None and not any(agent["permissions"].values()) and agent["instructions"] == "Short answers."
    manager_tool(client, pid, "support_agents", {"action": "update", "agent": "Bot", "notes": ["No prices."], "permissions": {"tickets": True}, "rate_per_minute": 600})
    agent = client.get(f"/api/projects/{pid}/support-agents/{agent['id']}").json()
    assert agent["notes"] == ["No prices."] and not any(agent["permissions"].values()) and agent["rate_per_minute"] == 6


def test_keys_limits_and_who_may_configure(client, project):
    pid = project["id"]
    agent = make(client, pid, rate_per_minute=1)
    assert ask(client, "pbsa_wrong", "SAY hi").status_code == 401
    assert ask(client, agent["key"], "SAY one").status_code == 202
    limited = ask(client, agent["key"], "SAY two")
    assert limited.status_code == 429 and limited.headers.get("retry-after")

    new = client.post(f"/api/projects/{pid}/support-agents/{agent['id']}/key").json()["key"]
    assert ask(client, agent["key"], "SAY three").status_code == 401  # the old key stopped working
    assert client.delete(f"/api/projects/{pid}/support-agents/{agent['id']}/key").status_code == 204
    assert ask(client, new, "SAY four").status_code == 401
    assert client.patch(f"/api/projects/{pid}/support-agents/{agent['id']}", json={"provider": "codex"}).status_code == 422  # Claude only

    new_user(client, "vic")
    vic = next(u["id"] for u in client.get("/api/users").json() if u["username"] == "vic")
    assert client.put(f"/api/projects/{pid}/members/{vic}", json={"role": "viewer"}).status_code == 200
    sign_in(client, "vic", "vic-password")
    assert client.get(f"/api/projects/{pid}/support-agents").status_code == 403
    assert client.patch(f"/api/projects/{pid}/support-agents/{agent['id']}", json={"permissions": {"code": True}}).status_code == 403
    as_admin(client)


def test_follow_ups_resume_the_session_and_the_manager_can_be_asked(client, project):
    pid = project["id"]
    runner = client.app_ref.state.runner
    agent = make(client, pid, permissions={"ask_manager": True})
    first = ask(client, agent["key"], "SAY one", "discord-1").json()
    assert first["status"] == "answered"
    ask(client, agent["key"], "SAY two", "discord-1")
    assert runner.specs[-1].resume_session_id == f"session-{runner.specs[-2].run_id}"
    ask(client, agent["key"], "SAY three", "discord-2")
    assert runner.specs[-1].resume_session_id is None

    body = ask(client, agent["key"], 'TOOL ask_manager {"question": "SAY Version 2 is out."}', wait=60).json()
    assert body["status"] == "answered" and "Manager: Version 2 is out." in body["answer"]


def test_a_request_can_be_cancelled_and_polled(client, project):
    pid = project["id"]
    runner = client.app_ref.state.runner
    agent = make(client, pid)
    headers = {"Authorization": f"Bearer {agent['key']}"}
    runner.released = False
    body = ask(client, agent["key"], "HOLD\nSAY late", wait=0).json()
    assert body["status"] in ("queued", "working")
    assert client.get(f"{ASK}/{body['id']}?wait=1", headers=headers).json()["status"] == "working"
    assert client.post(f"{ASK}/{body['id']}/cancel", headers=headers).json()["status"] == "cancelled"
    runner.released = True
    later = client.get(f"{ASK}/{body['id']}", headers=headers).json()
    assert later["status"] == "cancelled" and later["answer"] == "" and later["finished_at"]


def test_a_request_read_just_before_its_turn_ended_keeps_its_answer(client, project):
    import asyncio

    from plainboard.db import sessionmaker
    from plainboard.models import SupportRequest
    from sqlalchemy import select

    runner, support = client.app_ref.state.runner, client.app_ref.state.runs.support
    agent = make(client, project["id"])
    runner.released = False
    body = ask(client, agent["key"], "HOLD\nSAY late", wait=0).json()

    async def read_then_end():
        async with sessionmaker()() as s:
            request = await s.scalar(select(SupportRequest).where(SupportRequest.public_id == body["id"]))
            runner.released = True  # the turn ends after the request was read: no restart cut it off
            while request.id in support._tasks:
                await asyncio.sleep(0.01)
            request = await support.current(s, request)
            return request.status, request.answer

    assert client.portal.call(read_then_end) == ("answered", "late")


MSG = "/api/v1/support/messages"


def post(client, key: str, conversation: str, messages: list[dict], **fields):
    return client.post(MSG, json={"conversation": conversation, "messages": messages, **fields}, headers={"Authorization": f"Bearer {key}"})


def db(client, fn):
    from plainboard.db import sessionmaker

    async def call():
        async with sessionmaker()() as s:
            return await fn(s)

    return client.portal.call(call)


def test_messages_read_along_cost_no_turn_and_close_ones_make_one(client, project):
    pid = project["id"]
    runner = client.app_ref.state.runner
    agent = make(client, pid, batch_seconds=1, rate_per_minute=3)
    key, headers = agent["key"], {"Authorization": f"Bearer {agent['key']}"}
    body = post(client, key, "t1", [{"id": "1", "author": "ann", "text": "hi all"}, {"id": "2", "author": "bob", "text": "hello"}], answer=False).json()
    assert body == {"stored": 2, "request": None, "limited": "", "retry_after": 0} and runner.specs == []
    assert post(client, key, "t1", [{"id": "2", "author": "bob", "text": "hello"}], answer=False).json()["stored"] == 0  # a retry

    first = post(client, key, "t1", [{"id": "3", "author": "ann", "text": "how?\nSAY [re:3] Use pip."}]).json()["request"]
    second = post(client, key, "t1", [{"id": "4", "author": "cy", "text": "me too"}]).json()["request"]
    assert first["id"] == second["id"] and first["status"] == "queued"  # one turn for both
    done = client.get(f"{ASK}/{first['id']}?wait=30", headers=headers).json()
    assert done["answer"] == "Use pip." and done["reply_to"] == "3"
    (spec,) = runner.specs
    assert "[1] ann" in spec.prompt and "[4] cy" in spec.prompt and spec.resume_session_id is None

    runner.released = False  # messages while a turn runs make one turn after it
    held = post(client, key, "t1", [{"id": "5", "author": "ann", "text": "x\nHOLD\nSAY first"}]).json()["request"]
    wait_for(lambda: client.get(f"{ASK}/{held['id']}", headers=headers).json()["status"] == "working")
    a = post(client, key, "t1", [{"id": "6", "author": "bob", "text": "y"}]).json()["request"]
    b = post(client, key, "t1", [{"id": "7", "author": "cy", "text": "z\nSAY [re:7] later"}]).json()["request"]
    assert a["id"] == b["id"] != held["id"]
    runner.released = True
    done = client.get(f"{ASK}/{b['id']}?wait=30", headers=headers).json()
    assert done["answer"] == "later" and done["reply_to"] == "7" and len(runner.specs) == 3
    assert "[6] bob" in runner.specs[-1].prompt and "[5]" not in runner.specs[-1].prompt and runner.specs[-1].resume_session_id
    assert len(runs_of(client, pid)) == 3  # only turns count, not the 7 messages

    limited = post(client, key, "t2", [{"id": "8", "text": "SAY hi"}]).json()  # its turns of a minute are used up
    assert limited["request"] is None and limited["stored"] == 1 and limited["retry_after"] > 0 and "a minute" in limited["limited"]
    client.patch(f"/api/projects/{pid}/support-agents/{agent['id']}", json={"messages_per_day": 9})
    assert post(client, key, "t2", [{"text": "a"}, {"text": "b"}], answer=False).status_code == 429


def test_a_long_or_resting_conversation_starts_fresh_with_a_recap(client, project):
    from sqlalchemy import select

    from plainboard.models import SupportRequest

    pid = project["id"]
    runner = client.app_ref.state.runner
    agent = make(client, pid, context_tokens=5000, idle_minutes=5, batch_seconds=0)

    def say(n: int, text: str) -> dict:
        return post(client, agent["key"], "c1", [{"id": str(n), "author": "ann", "text": text}], wait=30).json()["request"]

    say(1, "q\nSAY one")
    say(2, "q\nCONTEXT 6000\nSAY two")
    assert runner.specs[-1].resume_session_id
    say(3, "q\nSAY three")  # past its context: fresh, with a recap
    spec = runner.specs[-1]
    assert spec.resume_session_id is None and spec.prompt.startswith("Earlier in this conversation") and "you: one" in spec.prompt
    assert "[1] ann" in spec.prompt and spec.prompt.endswith("SAY three")
    say(4, "q\nSAY four")
    assert runner.specs[-1].resume_session_id == f"session-{spec.run_id}" and runner.specs[-1].prompt.startswith("[4] ann")

    async def rest(s):
        for r in (await s.scalars(select(SupportRequest))).all():
            r.finished_at -= timedelta(minutes=6)
        await s.commit()

    db(client, rest)
    say(5, "q\nSAY five")  # rested longer than idle_minutes
    assert runner.specs[-1].resume_session_id is None and "you: four" in runner.specs[-1].prompt


def test_old_messages_and_requests_are_cleaned_up(client, project, monkeypatch):
    from plainboard.models import utcnow
    from plainboard.services import support as support_service

    pid = project["id"]
    agent = make(client, pid, keep_days=2, batch_seconds=0)
    monkeypatch.setattr(support_service, "MESSAGES_KEPT", 3)
    assert post(client, agent["key"], "c1", [{"author": "ann", "text": f"m{i}"} for i in range(5)], answer=False).json()["stored"] == 5
    post(client, agent["key"], "c2", [{"text": "SAY hi"}], wait=30)
    assert db(client, lambda s: support_service.purge(s, utcnow())) == 2  # beyond the newest of c1
    assert db(client, lambda s: support_service.purge(s, utcnow() + timedelta(days=3))) == 5  # past keep_days: 4 messages, 1 request
    assert client.get(f"/api/projects/{pid}/support-agents/{agent['id']}/requests").json() == []
