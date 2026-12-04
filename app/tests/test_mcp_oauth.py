import time

import pytest
from test_mcp_server import call, db, make_token, mcp
from test_oidc_auth import oidc_env
from test_oidc_provider import signer
from test_users import new_user

from plainboard.models import McpCall, OidcIdentity
from plainboard.services import oidc_provider

RESOURCE = "https://board.test/mcp"
METADATA = "/.well-known/oauth-protected-resource/mcp"
ISSUER = "https://id.test"


@pytest.fixture
def oauth(oidc_env, monkeypatch, signer):
    oidc_env("linked")
    monkeypatch.setenv("PLAINBOARD_MCP_OAUTH_RESOURCE", RESOURCE)
    sign, jwks = signer

    async def discover(client, config):
        return {"jwks_uri": ISSUER + "/jwks"}

    async def keys(client, url, *, fresh=False):
        return jwks("k1")

    monkeypatch.setattr(oidc_provider, "discover", discover)
    monkeypatch.setattr(oidc_provider, "_cached", keys)

    def issue(**overrides):
        now = int(time.time())
        claims = dict(iss=ISSUER, sub="linked-user", aud=RESOURCE, iat=now, exp=now + 300,
                      typ="Bearer", scope="openid mcp")
        return sign(**(claims | overrides))

    return issue


@pytest.mark.parametrize("scope", ["openid mcp", "openid mcp offline_access"])
def test_oauth_discovery_and_ticket_permissions(client, project, oauth, scope):
    response = client.get(METADATA)
    assert response.json() == {"resource": RESOURCE, "authorization_servers": [ISSUER], "scopes_supported": ["mcp"]}
    assert "resource_metadata=" in mcp(client, None, "tools/list").headers["WWW-Authenticate"]
    assert call(client, make_token(client), "list_projects")[0]

    member = new_user(client, "external")
    path = f"/api/projects/{project['id']}/members/{member['id']}"
    assert client.put(path, json={"role": "viewer"}).status_code == 200

    async def link(session):
        session.add(OidcIdentity(issuer=ISSUER, subject="linked-user", user_id=member["id"]))
        await session.commit()

    db(link)
    token = oauth(scope=scope)
    assert call(client, token, "list_projects")[0]
    assert not call(client, token, "create_ticket", project="demo-project", title="Blocked")[0]
    assert client.put(path, json={"role": "member"}).status_code == 200
    ok, result = call(client, token, "create_ticket", project="demo-project", title="Allowed")
    assert ok, result
    client.cookies.clear()
    assert client.get("/api/projects", headers={"Authorization": f"Bearer {token}"}).status_code == 401

    async def audit(session):
        from sqlalchemy import select

        rows = (await session.scalars(select(McpCall).where(McpCall.user_id == member["id"]))).all()
        assert len(rows) == 3
        assert all(row.token_id is None for row in rows)

    db(audit)


@pytest.mark.parametrize("claims", [
    {"typ": "ID"},
    {"aud": "plainboard"},
    {"aud": [RESOURCE, "different-service"]},
    {"iss": "https://wrong.test"},
    {"scope": "openid"},
    {"scope": "openid offline_access"},
    {"exp": 0},
    {"sub": "unlinked-user"},
])
def test_oauth_rejects_unusable_tokens(client, oauth, claims):
    async def link(session):
        session.add(OidcIdentity(issuer=ISSUER, subject="linked-user", user_id=1))
        await session.commit()

    db(link)
    assert mcp(client, oauth(**claims), "tools/list").status_code == 401


def test_browser_navigation_redirects_while_mcp_get_keeps_its_challenge(client, oauth):
    browser = client.get("/mcp", headers={"Accept": "text/html", "Sec-Fetch-Mode": "navigate"}, follow_redirects=False)
    assert browser.status_code == 303
    assert browser.headers["Location"] == "/"
    assert browser.headers["Cache-Control"] == "no-store"

    for headers in ({}, {"Accept": "text/event-stream"}, {"Accept": "text/html", "Sec-Fetch-Mode": "cors"}):
        response = client.get("/mcp", headers=headers, follow_redirects=False)
        assert response.status_code == 401
        assert "resource_metadata=" in response.headers["WWW-Authenticate"]
        assert response.json()["detail"]
