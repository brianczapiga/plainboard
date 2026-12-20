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
    assert signed_in.headers["location"].startswith("/?mcp_consent=")  # the app's consent page, translated
    return query(signed_in)["mcp_consent"]


CONSENT = ORIGIN + "/api/auth/mcp/consent"


def shown(client, request):
    return client.get(CONSENT, params={"request": request})


def answer(client, request, decision, permission=None, **kwargs):
    return client.post(CONSENT, json={"request": request, "decision": decision, "permission": permission}, **kwargs)


def exchange(client, client_id, **fields):
    return client.post(ROOT + "/token", data={"client_id": client_id, "resource": RESOURCE} | fields)


def approve(client, request, client_id, decision):
    response = answer(client, request, "approve", decision)
    assert response.status_code == 200, response.text
    callback = parse_qs(urlsplit(response.json()["redirect"]).query)
    callback = {key: values[0] for key, values in callback.items()}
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
    consent = shown(client, location)
    assert consent.json() == {"client": "Test client", "destination": "127.0.0.1:43127", "user": consent.json()["user"], "simplified": False}
    assert consent.headers["cache-control"] == "no-store"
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
    assert shown(client, location).json()["simplified"] is True
    tokens = approve(client, location, client_id, "read")  # simplified: the user's permissions, whatever is sent
    assert call(client, tokens["access_token"], "create_ticket", project="demo-project", title="Allowed")[0]


def test_oauth_connection_uploads_more_than_the_anonymous_body_limit(client, project, configure):
    configure(simplified=True)
    client.cookies.clear()
    client_id = register(client)
    location = start(client, client_id)
    token = approve(client, location, client_id, "full")["access_token"]
    assert call(client, token, "create_ticket", project="demo-project", title="Logs")[0]
    ok, text = call(client, token, "upload_attachment", project="demo-project", number=1, filename="big.log", text="x" * (2 * 1024 * 1024))
    assert ok, text


def test_without_resource_mcp_oauth_is_not_there(client):
    for path in ("/.well-known/oauth-protected-resource/mcp", "/.well-known/oauth-authorization-server/mcp/oauth",
                 "/mcp/oauth/authorize", "/mcp/oauth/sign-in?request=" + "a" * 43, "/api/auth/mcp/consent?request=x"):
        assert client.get(ORIGIN + path, follow_redirects=False).status_code == 404, path
    for path in ("/mcp/oauth/register", "/mcp/oauth/token", "/mcp/oauth/revoke"):
        assert client.post(ORIGIN + path, data={"a": "b"}).status_code == 404, path
    assert client.post(CONSENT, json={"request": "x", "decision": "deny"}).status_code == 404


def test_consent_requires_the_browser_session_and_can_be_denied(client, configure):
    configure()
    client.cookies.clear()
    client_id = register(client)
    location = start(client, client_id)
    cookies = list(client.cookies.jar)
    client.cookies.clear()
    response = answer(client, location, "approve", "full")
    assert response.status_code == 400 and response.json()["detail"] == "mcp_expired"
    assert shown(client, location).status_code == 400
    for cookie in cookies:
        client.cookies.jar.set_cookie(cookie)
    assert answer(client, location, "approve").status_code == 422
    assert answer(client, location, "approve", "full", headers={"Origin": "https://other.test"}).status_code == 403
    denied = answer(client, location, "deny")
    assert denied.status_code == 200
    callback = parse_qs(urlsplit(denied.json()["redirect"]).query)
    assert {key: values[0] for key, values in callback.items()} == {"error": "access_denied", "state": "client-state"}
    assert shown(client, location).status_code == 400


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


def test_broken_mcp_sign_in_goes_to_the_translated_app_page(client, configure):
    configure()
    client.cookies.clear()
    bad = client.get(ROOT + "/authorize", params={"client_id": "nobody", "response_type": "code"}, follow_redirects=False)
    assert bad.status_code == 303 and query(bad) == {"oidc_error": "mcp_invalid"}
    gone = client.get(ROOT + "/sign-in", params={"request": "x" * 43}, follow_redirects=False)
    assert gone.status_code == 303 and query(gone) == {"oidc_error": "mcp_expired"}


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
    assert client.get(ORIGIN + "/api/auth/status").json()["user"] is None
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
    answer(client, denied_location, "deny")
    assert db(sessions) == before - 1


def test_connection_without_provider_refresh_token_retains_approved_lifetime(client, configure, provider):
    from sqlalchemy import select

    from plainboard.models import McpOAuthGrant, OidcSession, UserSession

    configure()
    provider.issued.pop("refresh_token")
    client_id = register(client)
    approve(client, start(client, client_id), client_id, "read")

    async def deadlines(session):
        grant = await session.scalar(select(McpOAuthGrant).where(McpOAuthGrant.client_id == client_id))
        oidc = await session.get(OidcSession, grant.session_id)
        connection = await session.get(UserSession, grant.session_id)
        return oidc.refresh_at, connection.expires_at

    refresh_at, expires_at = db(deadlines)
    assert refresh_at == expires_at


def test_consent_page_cannot_be_framed(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from plainboard.main import _mount_spa

    (tmp_path / "index.html").write_text("<title>PlainBoard</title>")
    app = FastAPI()
    _mount_spa(app, tmp_path)
    with TestClient(app) as client:
        response = client.get("/?mcp_consent=pending")
        assert response.status_code == 200
        assert response.headers["content-security-policy"] == "frame-ancestors 'none'"
        assert "content-security-policy" not in client.get("/").headers
