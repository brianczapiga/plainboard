from urllib.parse import parse_qs, urlsplit

import pytest
from conftest import ADMIN_PASSWORD

from plainboard.config import get_config

ORIGIN = "https://testserver"
CALLBACK = ORIGIN + "/api/auth/oidc/callback"


@pytest.fixture
def oidc_env(monkeypatch):
    """Sets PLAINBOARD_OIDC_* for a test; the provider is the fake one each test puts in place."""

    def configure(mode, **more):
        settings = {"MODE": mode, "ISSUER": "https://id.test", "REDIRECT_URI": CALLBACK,
                    "CLIENT_ID": "plainboard", "CLIENT_SECRET": "test-secret", **more}
        for key, value in settings.items():
            monkeypatch.setenv(f"PLAINBOARD_OIDC_{key}", value)
        get_config.cache_clear()

    yield configure
    get_config.cache_clear()


@pytest.fixture
def provider(monkeypatch):
    """A fake provider: ``claims`` is what its ID tokens say, ``issued`` what the token endpoint answers."""
    from plainboard.services import oidc_provider

    fake = type("Fake", (), {})()
    fake.claims = {"sub": "test-user", "name": "Test user"}
    fake.issued = {"id_token": "first"}
    fake.exchanges = []
    fake.revoked = []

    async def discover(client, config):
        return {"authorization_endpoint": "https://id.test/auth", "end_session_endpoint": "https://id.test/logout",
                "revocation_endpoint": "https://id.test/revoke"}

    async def tokens(client, config, metadata, data):
        fake.exchanges.append(data)
        return dict(fake.issued)

    async def claims(client, config, metadata, token, *, nonce=None):
        return dict(fake.claims)

    async def revoke(client, config, metadata, token):
        fake.revoked.append(token)

    monkeypatch.setattr(oidc_provider, "discover", discover)
    monkeypatch.setattr(oidc_provider, "tokens", tokens)
    monkeypatch.setattr(oidc_provider, "verified_claims", claims)
    monkeypatch.setattr(oidc_provider, "revoke", revoke)
    return fake


def _state(client, path="/api/auth/oidc/start", method="GET"):
    started = client.request(method, ORIGIN + path, follow_redirects=False, headers={"Origin": ORIGIN})
    assert started.status_code == 303, started.text
    return parse_qs(urlsplit(started.headers["location"]).query)


def _complete(client, state, code="code"):
    return client.get(CALLBACK, params={"state": state, "code": code}, follow_redirects=False)


def _error(response):
    assert response.status_code == 303
    return parse_qs(urlsplit(response.headers["location"]).query).get("oidc_error", [None])[0]


def _password(client, username="admin", password=ADMIN_PASSWORD):
    return client.post(ORIGIN + "/api/auth/login", json={"username": username, "password": password})


def test_native_mode_disables_password_login(client, oidc_env):
    oidc_env("native")
    client.cookies.clear()
    assert client.get("/api/auth/status").json()["oidc_mode"] == "native"
    assert client.post("/api/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD}).status_code == 403
    assert client.post("/api/auth/setup", json={"username": "new", "password": ADMIN_PASSWORD}).status_code == 403


def test_native_login_and_refresh_recheck_groups(client, monkeypatch, oidc_env, provider):
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    from datetime import timedelta
    from threading import Event

    from plainboard.services import sessions

    oidc_env("native", LOGIN_GROUPS='["/users"]', ADMIN_GROUPS='["/admins"]', REFRESH_INTERVAL_SECONDS="5", OFFLINE_ACCESS="true")
    groups = ["/users", "/admins"]
    provider.claims["groups"] = groups
    refreshing, release = Event(), Event()

    async def tokens(client, config, metadata, data):
        provider.exchanges.append(data)
        if data["grant_type"] == "authorization_code":
            assert data["code"] == "test-code" and data["code_verifier"]
            return {"id_token": "first", "refresh_token": "offline-token"}
        if data["refresh_token"] == "offline-token":
            refreshing.set()
            assert await asyncio.to_thread(release.wait, 5)
        return {"id_token": "refreshed", "refresh_token": "rotation"}

    from plainboard.services import oidc_provider
    monkeypatch.setattr(oidc_provider, "tokens", tokens)
    clock = [sessions.utcnow()]
    monkeypatch.setattr(sessions, "utcnow", lambda: clock[0])

    client.cookies.clear()
    query = _state(client)
    assert "offline_access" in query["scope"][0].split()
    assert _complete(client, query["state"][0], "test-code").headers["location"] == "/"
    me = client.get(ORIGIN + "/api/auth/status").json()["user"]
    assert me["is_admin"] and me["admin_from_oidc"] and me["oidc_linked"]
    # Admin rights from the groups are in the database: the lists of admins see them.
    assert next(u for u in client.get(ORIGIN + "/api/users").json() if u["id"] == me["id"])["is_admin"]
    assert _error(_complete(client, query["state"][0], "test-code")) == "expired"  # a state is used once

    groups.remove("/admins")
    clock[0] += timedelta(seconds=10)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(client.get, ORIGIN + "/api/auth/status")
        try:
            assert refreshing.wait(5)
            # Meanwhile another request is served on what the session had, neither waiting nor failing.
            during = client.get(ORIGIN + "/api/auth/status")
            assert during.status_code == 200 and during.json()["user"]["is_admin"]
            assert len(provider.exchanges) == 2
        finally:
            release.set()
        after = pending.result(timeout=5).json()["user"]
    assert not after["is_admin"] and not after["admin_from_oidc"]
    assert provider.exchanges[-1]["refresh_token"] == "offline-token"
    groups.clear()
    clock[0] += timedelta(seconds=10)
    assert client.get(ORIGIN + "/api/auth/status").json()["user"] is None
    assert provider.exchanges[-1]["refresh_token"] == "rotation"


def test_without_a_refresh_token_the_session_lasts_without_asking_again(client, monkeypatch, oidc_env, provider):
    from datetime import timedelta

    from plainboard.services import sessions

    oidc_env("native", REFRESH_INTERVAL_SECONDS="5")
    clock = [sessions.utcnow()]
    monkeypatch.setattr(sessions, "utcnow", lambda: clock[0])
    client.cookies.clear()
    assert _complete(client, _state(client)["state"][0]).headers["location"] == "/"
    clock[0] += timedelta(hours=1)
    assert client.get(ORIGIN + "/api/auth/status").json()["user"]["name"] == "Test user"
    assert len(provider.exchanges) == 1  # the code only: no refresh was tried


def test_a_refresh_without_an_id_token_keeps_the_session_without_group_rules(client, monkeypatch, oidc_env, provider):
    from datetime import timedelta

    from plainboard.services import oidc_provider, sessions

    oidc_env("native", REFRESH_INTERVAL_SECONDS="5")
    provider.issued = {"id_token": "first", "refresh_token": "a-refresh-token"}
    clock = [sessions.utcnow()]
    monkeypatch.setattr(sessions, "utcnow", lambda: clock[0])
    client.cookies.clear()
    assert _complete(client, _state(client)["state"][0]).headers["location"] == "/"
    provider.issued = {"refresh_token": "rotated"}  # OIDC Core 12.2: no ID token on refresh

    async def claims(client, config, metadata, token, *, nonce=None):
        raise oidc_provider.InvalidCredentials()

    monkeypatch.setattr(oidc_provider, "verified_claims", claims)
    clock[0] += timedelta(seconds=10)
    assert client.get(ORIGIN + "/api/auth/status").json()["user"]["name"] == "Test user"
    assert provider.exchanges[-1] == {"grant_type": "refresh_token", "refresh_token": "a-refresh-token"}


def test_group_rules_need_a_refresh_token(client, oidc_env, provider):
    oidc_env("native", LOGIN_GROUPS='["/users"]')
    provider.claims["groups"] = ["/users"]
    client.cookies.clear()
    assert _error(_complete(client, _state(client)["state"][0])) == "no_refresh_token"
    assert client.get(ORIGIN + "/api/auth/status").json()["user"] is None
    provider.issued = {"id_token": "first", "refresh_token": "a-refresh-token"}
    assert _complete(client, _state(client)["state"][0]).headers["location"] == "/"
    assert client.get(ORIGIN + "/api/auth/status").json()["user"]["name"] == "Test user"


def test_callback_errors_end_on_the_page(client, oidc_env, provider):
    oidc_env("native", LOGIN_GROUPS='["/users"]')
    client.cookies.clear()
    cancelled = client.get(CALLBACK, params={"error": "access_denied", "state": "x"}, follow_redirects=False)
    assert _error(cancelled) == "cancelled"
    assert _error(client.get(CALLBACK, follow_redirects=False)) == "failed"
    assert _error(_complete(client, "unknown-state")) == "expired"
    assert _error(_complete(client, _state(client)["state"][0])) == "groups"
    assert client.get(ORIGIN + "/api/auth/status").json()["user"] is None


def test_link_callback_requires_original_browser_session(client, oidc_env, provider):
    from test_users import new_user

    oidc_env("linked", ADMIN_GROUPS='["/admins"]')
    new_user(client, "ordinary")
    provider.claims.update(sub="linked-subject", groups=["/admins"])
    provider.issued = {"id_token": "first", "refresh_token": "a-refresh-token"}  # group rules need one
    client.cookies.clear()
    assert _password(client, "ordinary", "ordinary-password").status_code == 200
    state = _state(client, "/api/auth/oidc/link", "POST")["state"][0]
    assert _password(client, "ordinary", "ordinary-password").status_code == 200  # another session now
    assert _error(_complete(client, state)) == "wrong_account"
    assert _complete(client, _state(client, "/api/auth/oidc/link", "POST")["state"][0]).headers["location"] == "/"
    status = client.get(ORIGIN + "/api/auth/status").json()
    assert not status.get("oidc_signed_in", False)
    me = status["user"]
    assert me["oidc_linked"] and not me["is_admin"]  # linking itself grants nothing
    assert client.post(ORIGIN + "/api/auth/logout").status_code == 204  # a password session: nothing at the provider

    assert _complete(client, _state(client)["state"][0]).headers["location"] == "/"
    status = client.get(ORIGIN + "/api/auth/status").json()
    assert status["oidc_signed_in"] is True
    me = status["user"]
    assert me["username"] == "ordinary" and me["is_admin"] and me["admin_from_oidc"]
    # The same person with their password: the groups' admin rights hold in OIDC sessions only.
    oidc_cookies = dict(client.cookies)
    assert _password(client, "ordinary", "ordinary-password").json()["is_admin"] is False
    assert client.get(ORIGIN + "/api/auth/status").json()["user"]["is_admin"] is False
    client.cookies.clear()
    client.cookies.update(oidc_cookies)

    assert client.delete(ORIGIN + "/api/auth/oidc/link", headers={"Origin": ORIGIN}).status_code == 204
    assert client.get(ORIGIN + "/api/auth/status").json()["user"] is None  # its OIDC sessions ended with the link
    assert _error(_complete(client, _state(client)["state"][0])) == "not_linked"


def test_oidc_logout_ends_the_session_at_the_provider(client, oidc_env, provider):
    oidc_env("native")
    provider.issued = {"id_token": "the-id-token", "refresh_token": "the-refresh-token"}
    client.cookies.clear()
    _complete(client, _state(client)["state"][0])
    out = client.post(ORIGIN + "/api/auth/logout", headers={"Origin": ORIGIN})
    assert out.status_code == 200
    query = parse_qs(urlsplit(out.json()["end_session_url"]).query)
    assert query["id_token_hint"] == ["the-id-token"] and query["post_logout_redirect_uri"] == [ORIGIN + "/"]
    assert provider.revoked == ["the-refresh-token"]
    assert client.get(ORIGIN + "/api/auth/status").json()["user"] is None


def test_native_admin_cannot_unlink_an_oidc_identity(client, oidc_env, provider):
    oidc_env("native", ADMIN_SUBJECTS='["test-user"]')
    client.cookies.clear()
    assert _complete(client, _state(client)["state"][0]).headers["location"] == "/"
    me = client.get(ORIGIN + "/api/auth/status").json()["user"]
    assert me["is_admin"] and me["oidc_linked"]

    response = client.delete(ORIGIN + f"/api/users/{me['id']}/oidc", headers={"Origin": ORIGIN})
    assert response.status_code == 403
    assert client.get(ORIGIN + "/api/auth/status").json()["user"]["oidc_linked"]


def test_an_admin_unlinks_someone(client, oidc_env, provider):
    oidc_env("linked")
    client.cookies.clear()
    assert _password(client).status_code == 200
    assert _complete(client, _state(client, "/api/auth/oidc/link", "POST")["state"][0]).headers["location"] == "/"
    me = client.get(ORIGIN + "/api/auth/status").json()["user"]
    assert client.delete(ORIGIN + f"/api/users/{me['id']}/oidc", headers={"Origin": ORIGIN}).status_code == 204
    assert not client.get(ORIGIN + "/api/auth/status").json()["user"]["oidc_linked"]


def test_linked_mode_shows_the_password_login_when_the_provider_is_down(client, monkeypatch, oidc_env):
    from plainboard.services import access, oidc_provider

    oidc_env("linked")

    async def provider_unavailable(*args, **kwargs):
        raise oidc_provider.ProviderUnavailable()

    monkeypatch.setattr(access, "principal", provider_unavailable)
    status = client.get("/api/auth/status")
    assert status.status_code == 200 and status.json()["user"] is None
    assert client.get("/api/meta").status_code == 503


def test_native_recovery_requires_an_allowlisted_local_admin(client, monkeypatch, oidc_env):
    from plainboard.services import access, oidc_provider
    from test_users import new_user

    new_user(client, "ordinary")
    oidc_env("native", LOCAL_ADMIN_FALLBACK_USERS='["admin", "ordinary"]')
    client.cookies.clear()
    assert client.get("/api/auth/status").json()["local_admin_fallback"] is True
    assert client.post("/api/auth/setup", json={"username": "new", "password": ADMIN_PASSWORD}).status_code == 403
    assert client.post("/api/auth/login", json={"username": "ordinary", "password": "ordinary-password"}).status_code == 403
    assert client.post("/api/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD}).status_code == 200
    assert client.get("/api/auth/status").json()["user"]["is_admin"] is True

    async def provider_unavailable(*args, **kwargs):
        raise oidc_provider.ProviderUnavailable()

    with monkeypatch.context() as outage:
        outage.setattr(access, "principal", provider_unavailable)
        status = client.get("/api/auth/status").json()
        assert status["local_admin_fallback"] is True and status["user"] is None
        assert client.post("/api/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD}).status_code == 200

    monkeypatch.setenv("PLAINBOARD_OIDC_LOCAL_ADMIN_FALLBACK_USERS", '[]')
    get_config.cache_clear()
    assert client.get("/api/auth/status").json()["user"] is None
    assert client.post("/api/auth/login", json={"username": "admin", "password": ADMIN_PASSWORD}).status_code == 403


@pytest.mark.parametrize(("mode", "opt_in", "redirect"), [
    ("local", "true", False),
    ("linked", "true", True),
    ("native", "true", True),
    ("native", "false", False),
])
def test_oidc_auto_redirect_is_opt_in_and_requires_a_provider(client, oidc_env, mode, opt_in, redirect):
    client.cookies.clear()
    oidc_env(mode, AUTO_REDIRECT=opt_in)
    response = client.get("/api/auth/status")
    assert response.status_code == 200
    assert response.json().get("oidc_auto_redirect", False) is redirect
