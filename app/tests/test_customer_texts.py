"""Customer texts in several languages (#79)."""

import pytest


@pytest.mark.skipif(bool(__import__("os").environ.get("PLAINBOARD_DATABASE")), reason="the path from 0076 exists on SQLite only: PostgreSQL starts at today's tables")
def test_migration_puts_existing_texts_into_the_projects_language(tmp_path, monkeypatch):
    from datetime import datetime

    from alembic import command
    from sqlalchemy import create_engine, text

    from plainboard import config, migrate

    monkeypatch.setenv("PLAINBOARD_DATA_DIR", str(tmp_path / "data"))
    config.get_config.cache_clear()
    (tmp_path / "data").mkdir()
    command.upgrade(migrate.alembic_config(), "0076")
    engine = create_engine(config.get_config().sync_database_url)
    now = datetime(2026, 11, 1)
    with engine.begin() as conn:
        for pid, language in ((1, "German"), (2, ""), (3, "Deutsch (du)"), (4, "Klingon")):
            conn.execute(
                text("INSERT INTO projects (id, name, slug, description, language, auto_wake_manager, task_counter, created_at, updated_at) VALUES (:id, :name, :name, '', :language, true, 1, :now, :now)"),
                {"id": pid, "name": f"p{pid}", "language": language, "now": now},
            )
        conn.execute(
            text(
                "INSERT INTO tasks (id, project_id, number, title, description, customer_title, customer_description, status, position, priority, labels, user_action, created_at, updated_at) "
                "VALUES (1, 1, 1, 'Intern', '', 'Schneller laden', 'Bücher öffnen sich schneller.', 'done', 1024, 'medium', '[]', '', :now, :now)"
            ),
            {"now": now},
        )
    command.upgrade(migrate.alembic_config(), "head")
    with engine.connect() as conn:
        languages = dict(conn.execute(text("SELECT id, customer_languages FROM projects ORDER BY id")).all())
        task = conn.execute(text("SELECT customer_title, customer_description, customer_texts FROM tasks")).one()
    engine.dispose()
    config.get_config.cache_clear()
    as_list = {pid: value if isinstance(value, list) else __import__("json").loads(value) for pid, value in languages.items()}
    assert as_list == {1: ["de"], 2: ["en"], 3: ["de"], 4: ["en"]}
    assert task[0] == "Schneller laden" and task[1] == "Bücher öffnen sich schneller."  # the default language's, as before
    assert task[2] in ({}, "{}")


def test_texts_per_language_and_public_fallback(client, project):
    pid = project["id"]
    assert project["customer_languages"] == ["en"]
    assert client.patch(f"/api/projects/{pid}", json={"customer_languages": ["en", "de", "fr"]}).json()["customer_languages"] == ["en", "de", "fr"]
    task = client.post(
        f"/api/projects/{pid}/tasks",
        json={"title": "Reader", "customer_title": "Faster books", "customer_description": "Books open sooner.", "customer_texts": {"de": {"title": "Schnellere Bücher", "description": "Bücher öffnen sich schneller."}}},
    ).json()
    assert task["customer_texts"] == {"de": {"title": "Schnellere Bücher", "description": "Bücher öffnen sich schneller."}}
    # Only a language of the project; fields are merged, not replaced.
    assert client.patch(f"/api/tasks/{task['id']}", json={"customer_texts": {"es": {"title": "x"}}}).status_code == 400
    patched = client.patch(f"/api/tasks/{task['id']}", json={"customer_texts": {"de": {"description": "Neu."}, "en": {"title": "Fast books"}}}).json()
    assert patched["customer_texts"]["de"] == {"title": "Schnellere Bücher", "description": "Neu."}
    assert patched["customer_title"] == "Fast books"  # the default language is customer_title
    hidden = client.post(f"/api/projects/{pid}/tasks", json={"title": "Only German", "customer_texts": {"de": {"title": "Nur Deutsch"}}}).json()

    key = client.post(f"/api/projects/{pid}/public-api-keys", json={"label": "Web"}).json()["key"]
    headers = {"Authorization": f"Bearer {key}"}

    def public(lang=None):
        return client.get("/api/public/tasks", params={"lang": lang} if lang else {}, headers=headers).json()

    board = public()
    assert board["languages"] == ["en", "de", "fr"] and board["default_language"] == "en"
    assert [(t["number"], t["lang"], t["title"]) for t in board["tasks"]] == [(task["number"], "en", "Fast books")]  # no default title: hidden
    assert [(t["lang"], t["title"], t["description"]) for t in public("de")["tasks"]] == [("de", "Schnellere Bücher", "Neu.")]
    assert [(t["lang"], t["title"]) for t in public("fr")["tasks"]] == [("en", "Fast books")]  # not translated: the default
    assert [(t["lang"], t["title"]) for t in public("xx")["tasks"]] == [("en", "Fast books")]  # unknown language: the default
    assert hidden["number"] not in [t["number"] for t in public("de")["tasks"]]


def test_removing_a_language_keeps_its_texts_and_switching_the_default_moves_them(client, project):
    pid = project["id"]
    client.patch(f"/api/projects/{pid}", json={"customer_languages": ["en", "de"]})
    task = client.post(f"/api/projects/{pid}/tasks", json={"title": "T", "customer_title": "Hello", "customer_texts": {"de": {"title": "Hallo"}}}).json()
    assert client.get(f"/api/projects/{pid}/customer-texts").json() == {"en": 1, "de": 1}

    assert client.patch(f"/api/projects/{pid}", json={"customer_languages": []}).status_code == 422  # never none
    client.patch(f"/api/projects/{pid}", json={"customer_languages": ["en"]})
    kept = client.get(f"/api/tasks/{task['id']}").json()
    assert kept["customer_texts"]["de"]["title"] == "Hallo"  # removed, but stored
    assert client.get(f"/api/projects/{pid}/customer-texts").json()["de"] == 1
    client.patch(f"/api/projects/{pid}", json={"customer_languages": ["en", "de"]})
    assert client.get(f"/api/tasks/{task['id']}").json()["customer_texts"]["de"]["title"] == "Hallo"  # back with the language

    # German becomes the default: its texts are customer_title now, the English ones go to customer_texts.
    client.patch(f"/api/projects/{pid}", json={"customer_languages": ["de", "en"]})
    switched = client.get(f"/api/tasks/{task['id']}").json()
    assert switched["customer_title"] == "Hallo" and switched["customer_texts"] == {"en": {"title": "Hello", "description": ""}}


def test_archived_tickets_come_from_the_public_api_only_when_asked(client, project):
    """#220: ?archived=include adds the archive after the board, ?archived=only gives just it; without, as before."""
    pid = project["id"]
    shown = client.post(f"/api/projects/{pid}/tasks", json={"title": "A", "customer_title": "On the board"}).json()
    gone = client.post(f"/api/projects/{pid}/tasks", json={"title": "B", "customer_title": "Shipped long ago", "status": "done"}).json()
    client.post(f"/api/projects/{pid}/tasks", json={"title": "C", "status": "done"})  # no customer title: never
    hidden = client.post(f"/api/projects/{pid}/tasks", json={"title": "D", "status": "done"}).json()
    for task in (gone, hidden):
        assert client.patch(f"/api/tasks/{task['id']}", json={"archived": True}).status_code == 200
    key = client.post(f"/api/projects/{pid}/public-api-keys", json={"label": "Web"}).json()["key"]
    headers = {"Authorization": f"Bearer {key}"}

    def public(**params):
        resp = client.get("/api/public/tasks", params=params, headers=headers)
        assert resp.status_code == 200, resp.text
        return [(t["number"], t["title"], bool(t["archived_at"])) for t in resp.json()["tasks"]]

    assert public() == public(archived="exclude") == [(shown["number"], "On the board", False)]
    assert public(archived="include") == [(shown["number"], "On the board", False), (gone["number"], "Shipped long ago", True)]
    assert public(archived="only") == [(gone["number"], "Shipped long ago", True)]
    assert client.get("/api/public/tasks", params={"archived": "all"}, headers=headers).status_code == 422
    assert client.get("/api/public/tasks", params={"archived": "only"}, headers={"Authorization": "Bearer pb_wrong"}).status_code == 401


def test_a_member_lists_and_sets_customer_texts_in_batches(client, project):
    import json

    from conftest import idle, wait_for

    pid = project["id"]
    client.patch(f"/api/projects/{pid}", json={"customer_languages": ["en", "de"]})
    member = client.post(f"/api/projects/{pid}/agents", json={"name": "Writer", "role": "Writer", "description": "Texts"}).json()
    done = client.post(f"/api/projects/{pid}/tasks", json={"title": "Done", "customer_title": "Ready", "customer_texts": {"de": {"title": "Fertig"}}}).json()
    half = client.post(f"/api/projects/{pid}/tasks", json={"title": "Half", "description": "x " * 200, "customer_title": "Half way"}).json()
    bare = client.post(f"/api/projects/{pid}/tasks", json={"title": "Bare", "status": "todo"}).json()
    old = client.post(f"/api/projects/{pid}/tasks", json={"title": "Old"}).json()
    client.patch(f"/api/tasks/{old['id']}", json={"archived": True})
    idea = client.post(f"/api/projects/{pid}/ideas", json={"text": "Dark mode please"}).json()

    def call(name: str, args: dict) -> str:
        count = len(results())
        assert client.post(f"/api/agents/{member['id']}/messages", json={"text": f"TOOL {name} {json.dumps(args)}"}).status_code == 202
        wait_for(lambda: idle(client, pid) and len(results()) > count)
        return results()[-1]

    def results() -> list[str]:
        messages = client.get(f"/api/agents/{member['id']}/conversation").json()["messages"]
        return [m["meta"]["result"] for m in messages if m["kind"] == "tool" and "result" in m["meta"]]

    listed = call("customer_text_todo", {"limit": 1})
    assert listed.startswith("Customer languages: en, de") and f"#{half['number']} [backlog] Half: x x" in listed and "(missing: de)" in listed
    assert "  en: Half way" in listed and f"(1 more: after={half['number']})" in listed and "#" + str(done["number"]) + " " not in listed
    assert len(listed.splitlines()[1]) < 220  # the description is cut short
    rest = call("customer_text_todo", {"after": half["number"], "missing": "all", "archived": True})
    assert f"#{bare['number']} [todo] Bare (missing: en, de)" in rest and f"#{old['number']} [backlog, archived] Old" in rest
    assert f"i{idea['id']}" in call("customer_text_todo", {"kind": "ideas"})

    result = call(
        "set_customer_texts",
        {
            "entries": [
                {"number": half["number"], "customer_texts": {"de": {"title": "Halb"}}},
                {"number": bare["number"], "customer_title": "Bare one", "customer_description": "Plain."},
                {"idea": idea["id"], "customer_title": "Dark mode"},
                {"number": done["number"], "customer_title": ""},
                {"number": 9999, "customer_title": "Nope"},
                {"number": old["number"], "customer_title": "Not set", "customer_texts": {"fr": {"title": "Non"}}},
            ]
        },
    )
    assert result.startswith("Set 4 of 6. Errors: #9999: not found; #" + str(old["number"]) + ": Not a customer language"), result
    task = lambda t: client.get(f"/api/tasks/{t['id']}").json()  # noqa: E731
    assert task(half)["customer_title"] == "Half way" and task(half)["customer_texts"]["de"]["title"] == "Halb"
    assert (task(bare)["customer_title"], task(bare)["customer_description"]) == ("Bare one", "Plain.")
    assert task(done)["customer_title"] == "" and task(done)["customer_texts"]["de"]["title"] == "Fertig"  # hidden, the rest kept
    assert task(old)["customer_title"] == ""  # a failed entry changes nothing
    assert next(i for i in client.get(f"/api/projects/{pid}/ideas").json()["ideas"] if i["id"] == idea["id"])["customer_title"] == "Dark mode"
    assert "give either number or idea" in call("set_customer_texts", {"entries": [{"number": 1, "idea": 1, "customer_title": "x"}]})
