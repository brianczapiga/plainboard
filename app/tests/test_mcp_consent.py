import base64
import hashlib
from urllib.parse import parse_qs, urlsplit

import pytest
from test_mcp_server import call, db, mcp
from test_oidc_auth import ORIGIN, _complete, oidc_env, provider


ROOT = ORIGIN + "/mcp/oauth"
RESOURCE = ORIGIN + "/mcp"
REDIRECT = "http://127.0.0.1:43127/callback"
VERIFIER = "v" * 64
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")


def query(response):
    return {key: values[0] for key, values in parse_qs(urlsplit(response.headers["location"]).query).items()}


@pytest.fixture
def configure(oidc_env, monkeypatch, provider):
    def setup(simplified=False, offline=False):
        oidc_env("native", ADMIN_SUBJECTS='["test-user"]', OFFLINE_ACCESS=str(offline).lower())
        monkeypatch.setenv("PLAINBOARD_MCP_OAUTH_RESOURCE", RESOURCE)
        monkeypatch.setenv("PLAINBOARD_MCP_OAUTH_SIMPLIFIED", str(simplified).lower())
        provider.issued["refresh_token"] = "provider-offline-token" if offline else "provider-online-token"

    return setup


def register(client):
    response = client.post(ROOT + "/register", json={
        "client_name": "Test client", "redirect_uris": [REDIRECT],
        "token_endpoint_auth_method": "none", "grant_types": ["authorization_code", "refresh_token"],
    })
    assert response.status_code == 201, response.text
    return response.json()["client_id"]


def start(client, client_id, *, offline=False):
    response = client.get(ROOT + "/authorize", params={
        "client_id": client_id, "response_type": "code", "redirect_uri": REDIRECT,
        "code_challenge": CHALLENGE, "code_challenge_method": "S256", "state": "client-state",
        "scope": "mcp", "resource": RESOURCE,
    }, follow_redirects=False)
    assert response.status_code in (302, 303), response.text
    sign_in = client.get(response.headers["location"], follow_redirects=False)
    assert sign_in.status_code == 303, sign_in.text
    assert urlsplit(sign_in.headers["location"]).hostname == "id.test"
    provider_query = query(sign_in)
    assert ("offline_access" in provider_query["scope"].split()) == offline
    signed_in = _complete(client, provider_query["state"])
    assert signed_in.headers["location"].startswith("/mcp/oauth/consent?")
    return signed_in.headers["location"]


def exchange(client, client_id, **fields):
    return client.post(ROOT + "/token", data={"client_id": client_id, "resource": RESOURCE} | fields)


def approve(client, location, client_id, decision):
    form = {"decision": "approve"}
    if decision:
        form["permission"] = decision
    response = client.post(ORIGIN + location, data=form, follow_redirects=False)
    assert response.status_code == 303, response.text
    callback = query(response)
    assert callback["state"] == "client-state"
    fields = dict(grant_type="authorization_code", redirect_uri=REDIRECT, code=callback["code"])
    assert exchange(client, client_id, **fields, code_verifier="w" * 64).status_code == 400
    tokens = exchange(client, client_id, **fields, code_verifier=VERIFIER)
    assert tokens.status_code == 200, tokens.text
    assert exchange(client, client_id, **fields, code_verifier=VERIFIER).status_code == 400
    return tokens.json()


@pytest.mark.parametrize("offline", [False, True])
def test_permission_choice_survives_refresh(client, project, configure, offline, provider):
    configure(offline=offline)
    client.cookies.clear()
    assert client.get(ORIGIN + "/.well-known/oauth-protected-resource/mcp").json()["authorization_servers"] == [ROOT]
    metadata = client.get(ORIGIN + "/.well-known/oauth-authorization-server/mcp/oauth").json()
    assert metadata["token_endpoint"] == ROOT + "/token"
    assert "none" in metadata["token_endpoint_auth_methods_supported"]
    client_id = register(client)
    location = start(client, client_id, offline=offline)
    consent = client.get(ORIGIN + location)
    assert "form-action 'self' http://127.0.0.1:43127" in consent.headers["Content-Security-Policy"]
    assert "Read only" in consent.text and "Use my PlainBoard permissions" in consent.text
    readonly = approve(client, location, client_id, "read")
    full = approve(client, start(client, client_id, offline=offline), client_id, "full")
    assert call(client, readonly["access_token"], "list_projects")[0]
    assert not call(client, readonly["access_token"], "create_ticket", project="demo-project", title="Denied")[0]
    assert call(client, full["access_token"], "create_ticket", project="demo-project", title="Allowed")[0]
    client.cookies.clear()
    assert client.get("/api/projects", headers={"Authorization": f"Bearer {full['access_token']}"}).status_code == 401

    async def provider_refresh_due(session):
        from sqlalchemy import select, update

        from plainboard.models import McpOAuthGrant, OidcSession, utcnow

        readonly_session = select(McpOAuthGrant.session_id).where(McpOAuthGrant.read_only.is_(True))
        await session.execute(update(OidcSession).where(OidcSession.session_id.in_(readonly_session)).values(refresh_at=utcnow()))
        await session.commit()

    db(provider_refresh_due)
    original_provider_token = provider.issued["refresh_token"]
    provider.issued["refresh_token"] = "rotated-provider-token"
    fields = dict(grant_type="refresh_token", refresh_token=readonly["refresh_token"])
    fresh = exchange(client, client_id, **fields)
    assert fresh.status_code == 200, fresh.text
    assert provider.exchanges[-1] == {"grant_type": "refresh_token", "refresh_token": original_provider_token}
    assert mcp(client, readonly["access_token"], "tools/list").status_code == 401
    assert call(client, fresh.json()["access_token"], "list_projects")[0]
    assert not call(client, fresh.json()["access_token"], "create_ticket", project="demo-project", title="Still denied")[0]
    assert exchange(client, client_id, **fields).status_code == 400
    assert mcp(client, fresh.json()["access_token"], "tools/list").status_code == 401
    assert call(client, full["access_token"], "list_projects")[0]


def test_simplified_consent_skips_permission_picker(client, project, configure):
    configure(simplified=True)
    client.cookies.clear()
    client_id = register(client)
    location = start(client, client_id)
    consent = client.get(ORIGIN + location)
    assert "Read only" not in consent.text
    assert "current PlainBoard permissions" in consent.text
    tokens = approve(client, location, client_id, None)
    assert call(client, tokens["access_token"], "create_ticket", project="demo-project", title="Allowed")[0]


def test_consent_requires_the_browser_session_and_can_be_denied(client, configure):
    configure()
    client.cookies.clear()
    client_id = register(client)
    location = start(client, client_id)
    cookies = list(client.cookies.jar)
    client.cookies.clear()
    response = client.post(ORIGIN + location, data={"decision": "approve", "permission": "full"}, follow_redirects=False)
    assert response.status_code == 400
    for cookie in cookies:
        client.cookies.jar.set_cookie(cookie)
    assert client.post(ORIGIN + location, data={"decision": "approve"}, follow_redirects=False).status_code == 400
    assert client.post(ORIGIN + location, headers={"Origin": "https://other.test"},
                       data={"decision": "approve", "permission": "full"}, follow_redirects=False).status_code == 403
    denied = client.post(ORIGIN + location, data={"decision": "deny"}, follow_redirects=False)
    assert query(denied) == {"error": "access_denied", "state": "client-state"}
    assert client.get(ORIGIN + location).status_code == 400


def test_grant_is_bound_to_client_and_resource_and_follows_current_permissions(client, project, configure):
    configure()
    client.cookies.clear()
    client_id = register(client)
    other_id = register(client)
    full = approve(client, start(client, client_id), client_id, "full")
    fields = dict(grant_type="refresh_token", refresh_token=full["refresh_token"])
    assert exchange(client, other_id, **fields).status_code == 400
    assert exchange(client, client_id, **fields, resource="https://other.test/mcp").json()["error"] == "invalid_target"
    assert exchange(client, client_id, **fields, scope="mcp:write").status_code == 400
    assert call(client, full["access_token"], "create_ticket", project="demo-project", title="Allowed")[0]

    async def remove_admin(session):
        from plainboard.models import OidcIdentity, User

        identity = await session.get(OidcIdentity, ("https://id.test", "test-user"))
        user = await session.get(User, identity.user_id)
        user.is_admin = False
        await session.commit()

    db(remove_admin)
    assert not call(client, full["access_token"], "create_ticket", project="demo-project", title="Denied")[0]
    revoked = client.post(ROOT + "/revoke", data={"client_id": client_id, "token": full["refresh_token"]})
    assert revoked.status_code == 200
    assert mcp(client, full["access_token"], "tools/list").status_code == 401
    assert exchange(client, client_id, **fields).status_code == 400


@pytest.mark.parametrize("redirect", [
    "http://external.test/callback",
    "https://external.test/callback#fragment",
    "https://external.test/callback?code=fixed",
    "https://external.test;script-src/callback",
])
def test_registration_rejects_unsafe_callbacks(client, configure, redirect):
    configure()
    response = client.post(ROOT + "/register", json={
        "client_name": "Test client", "redirect_uris": [redirect],
        "token_endpoint_auth_method": "none",
    })
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_redirect_uri"


def test_consent_page_keeps_its_origin_for_its_own_form(client, configure):
    # Under no-referrer a browser posts the form with Origin: null, which the Guard refuses.
    configure()
    client.cookies.clear()
    consent = client.get(ORIGIN + start(client, register(client)))
    assert consent.status_code == 200
    assert consent.headers["referrer-policy"] == "same-origin"


def test_registration_is_rate_limited_and_unused_clients_are_bounded(client, configure, monkeypatch):
    from plainboard.api import mcp_consent
    from plainboard.services import mcp_oauth, personal_tokens

    configure()
    client.cookies.clear()
    monkeypatch.setattr(mcp_consent, "registrations", personal_tokens.RateLimit(rate=4, window=60))
    monkeypatch.setattr(mcp_oauth, "UNUSED_CLIENTS", 2)
    used = register(client)
    start(client, used)  # a pending authorization: this client is kept
    newest = [register(client) for _ in range(3)]
    assert client.post(ROOT + "/register", json={"client_name": "x", "redirect_uris": [REDIRECT],
                                                 "token_endpoint_auth_method": "none"}).status_code == 429

    async def ids(session):
        from sqlalchemy import select

        from plainboard.models import McpOAuthClient

        return set(await session.scalars(select(McpOAuthClient.id)))

    assert db(ids) == {used, *newest[1:]}


def test_connection_has_its_own_long_session_and_leaves_the_browser_alone(client, configure):
    from plainboard.security import SESSION_COOKIE

    configure()
    client.cookies.clear()
    client_id = register(client)
    location = start(client, client_id)
    assert SESSION_COOKIE not in client.cookies  # the browser was not signed in by the MCP sign-in
    assert client.get(ORIGIN + "/api/auth/me").status_code == 401
    tokens = approve(client, location, client_id, "full")

    async def connection_days(session):
        from sqlalchemy import select

        from plainboard.models import McpOAuthGrant, UserSession, utcnow

        grant = await session.scalar(select(McpOAuthGrant).where(McpOAuthGrant.client_id == client_id))
        row = await session.get(UserSession, grant.session_id)
        return (row.expires_at - utcnow()).days, (grant.expires_at - utcnow()).days

    session_days, grant_days = db(connection_days)
    assert session_days >= 29 and grant_days >= 29
    assert mcp(client, tokens["access_token"], "tools/list").status_code == 200

    denied_location = start(client, client_id)

    async def sessions(session):
        from sqlalchemy import func, select

        from plainboard.models import UserSession

        return await session.scalar(select(func.count()).select_from(UserSession))

    before = db(sessions)
    client.post(ORIGIN + denied_location, data={"decision": "deny"}, follow_redirects=False)
    assert db(sessions) == before - 1
