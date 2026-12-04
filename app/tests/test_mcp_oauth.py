import time

from test_mcp_server import db, mcp
from test_oidc_auth import ORIGIN, oidc_env
from test_oidc_provider import signer

from plainboard.models import OidcIdentity


def test_provider_access_token_cannot_bypass_consent(client, oidc_env, monkeypatch, signer):
    oidc_env("linked")
    resource = ORIGIN + "/mcp"
    monkeypatch.setenv("PLAINBOARD_MCP_OAUTH_RESOURCE", resource)
    sign, _ = signer

    async def link(session):
        session.add(OidcIdentity(issuer="https://id.test", subject="linked-user", user_id=1))
        await session.commit()

    db(link)
    now = int(time.time())
    provider_token = sign(iss="https://id.test", sub="linked-user", aud=resource, iat=now, exp=now + 300,
                          typ="Bearer", scope="openid mcp")
    assert mcp(client, provider_token, "tools/list").status_code == 401


def test_browser_navigation_redirects_while_mcp_get_keeps_its_challenge(client, oidc_env, monkeypatch):
    oidc_env("linked")
    monkeypatch.setenv("PLAINBOARD_MCP_OAUTH_RESOURCE", ORIGIN + "/mcp")
    browser = client.get("/mcp", headers={"Accept": "text/html", "Sec-Fetch-Mode": "navigate"}, follow_redirects=False)
    assert browser.status_code == 303
    assert browser.headers["Location"] == "/"
    assert browser.headers["Cache-Control"] == "no-store"

    for headers in ({}, {"Accept": "text/event-stream"}, {"Accept": "text/html", "Sec-Fetch-Mode": "cors"}):
        response = client.get("/mcp", headers=headers, follow_redirects=False)
        assert response.status_code == 401
        assert "resource_metadata=" in response.headers["WWW-Authenticate"]
        assert response.json()["detail"]
