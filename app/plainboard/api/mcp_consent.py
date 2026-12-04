"""Browser consent and MCP OAuth protocol endpoints."""

from html import escape
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from mcp.server.auth.handlers.authorize import AuthorizationHandler
from mcp.server.auth.handlers.metadata import MetadataHandler
from mcp.server.auth.handlers.register import RegistrationHandler
from mcp.server.auth.handlers.token import TokenHandler
from mcp.server.auth.middleware.client_auth import AuthenticationError, ClientAuthenticator
from mcp.server.auth.provider import construct_redirect_uri
from mcp.server.auth.routes import build_metadata
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from pydantic import AnyHttpUrl

from ..config import get_config
from ..security import read_session_cookie
from ..services import mcp_oauth, personal_tokens
from .auth import _oidc_start
from .deps import Session

router = APIRouter(include_in_schema=False)
provider = mcp_oauth.Provider()
clients = ClientAuthenticator(provider)
registration = ClientRegistrationOptions(enabled=True, valid_scopes=[mcp_oauth.SCOPE], default_scopes=[mcp_oauth.SCOPE])
handlers = {
    "authorize": AuthorizationHandler(provider).handle,
    "register": RegistrationHandler(provider, registration).handle,
    "token": TokenHandler(provider, clients).handle,
}
registrations = personal_tokens.RateLimit(rate=30, window=60)  # anyone may register: bounded for all together
PRIVATE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
# A page's own form posts carry Origin: null under no-referrer, which the Guard refuses as another site's.
PAGE_HEADERS = PRIVATE | {"Referrer-Policy": "same-origin"}
PAGE_POLICY = "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'"


async def _enabled(session: Session) -> bool:
    return bool(get_config().mcp_oauth_resource) and await personal_tokens.enabled(session)


def _oauth_error(error: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": error}, status_code=status, headers=PRIVATE)


@router.get(mcp_oauth.METADATA_PATH)
async def metadata(request: Request, session: Session):
    if not await _enabled(session):
        return _oauth_error("not_found", 404)
    info = build_metadata(AnyHttpUrl(mcp_oauth.issuer(get_config())), None, registration, RevocationOptions(enabled=True))
    info.token_endpoint_auth_methods_supported = ["none", "client_secret_post"]
    info.revocation_endpoint_auth_methods_supported = info.token_endpoint_auth_methods_supported
    return await MetadataHandler(info).handle(request)


async def _protocol(operation: str, request: Request, session: Session):
    config = get_config()
    if not await _enabled(session):
        return _oauth_error("not_found", 404)
    if operation == "register" and not registrations.allow(0):
        return _oauth_error("temporarily_unavailable", 429)
    if operation in ("token", "revoke"):
        if request.headers.get("content-type", "").partition(";")[0] != "application/x-www-form-urlencoded":
            return _oauth_error("invalid_request")
        async with request.form() as form:
            names = [name for name, _ in form.multi_items()]
            if len(names) != len(set(names)):
                return _oauth_error("invalid_request")
            if operation == "revoke":
                token = form.get("token")
                if not token:
                    return _oauth_error("invalid_request")
                try:
                    client = await clients.authenticate_request(request)
                except AuthenticationError:
                    return _oauth_error("invalid_client", 401)
                await provider.revoke(client, token)
                return Response(status_code=200, headers=PRIVATE)
            if form.get("resource") not in (None, config.mcp_oauth_resource):
                return _oauth_error("invalid_target")
            if form.get("grant_type") == "authorization_code":
                verifier = form.get("code_verifier", "")
                if not 43 <= len(verifier) <= 128 or any(c not in PKCE_ALPHABET for c in verifier):
                    return _oauth_error("invalid_request")
    if operation == "authorize":
        names = [name for name, _ in request.query_params.multi_items()]
        if len(names) != len(set(names)) or request.query_params.get("code_challenge_method") != "S256":
            return _page("<h1>MCP authorization could not start</h1><p>Restart sign-in from your client.</p>", 400)
    try:
        reply = await handlers[operation](request)
    except mcp_oauth.ProviderUnavailable:
        return _oauth_error("temporarily_unavailable", 503)
    reply.headers.update(PRIVATE)
    return reply


PKCE_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~"


@router.get(mcp_oauth.PREFIX + "/authorize")
async def authorize(request: Request, session: Session):
    reply = await _protocol("authorize", request, session)
    if reply.status_code == 400 and not isinstance(reply, HTMLResponse):
        return _page("<h1>MCP authorization could not start</h1><p>Restart sign-in from your client.</p>", 400)
    return reply


def _page(content: str, status: int = 200, *, callback_origin: str = "") -> HTMLResponse:
    # Some browsers check form-action against the callback reached by the form's redirect too.
    policy = f"{PAGE_POLICY}; form-action 'self' {callback_origin}".rstrip()
    return HTMLResponse(f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>MCP access · PlainBoard</title>
<style>
:root {{color-scheme: light dark}}
body {{font: 1rem/1.5 system-ui, sans-serif; padding: 1.25rem; margin: 0}}
main {{max-width: 31rem; margin: 8vh auto; border-top: 2px solid; padding-top: 1rem}}
h1 {{font-size: 1.25rem; margin: 0}}
fieldset {{border: 0; padding: 0; margin: 1.5rem 0}}
legend {{font-weight: 600; padding: 0}}
label {{display: block; padding: .65rem 0; border-bottom: 1px solid GrayText}}
small {{display: block; margin-left: 1.75rem}}
button {{min-height: 44px; padding: .4rem .85rem; margin-right: .5rem; font: inherit; cursor: pointer}}
</style></head><body><main>{content}</main></body></html>""", status_code=status, headers=PAGE_HEADERS | {"Content-Security-Policy": policy})


def _expired() -> HTMLResponse:
    return _page("<h1>This MCP sign-in has expired</h1><p>Start a new sign-in from your client.</p>", 400)


@router.get(mcp_oauth.START_PATH)
async def start(request: Request, session: Session):
    request_id = request.query_params.get("request", "")
    if not await _enabled(session):
        return _expired()
    grant = await mcp_oauth.pending(session, request_id, get_config())
    if grant is None or grant.session_id is not None:
        return _expired()
    result = await _oidc_start(session, request, mcp_request=request_id)
    result.headers.update(PRIVATE)
    return result


@router.api_route(mcp_oauth.CONSENT_PATH, methods=["GET", "POST"])
async def consent(request: Request, session: Session):
    config = get_config()
    request_id = request.query_params.get("request", "")
    cookie = read_session_cookie(request.cookies.get(mcp_oauth.CONSENT_COOKIE))
    if not cookie or not await _enabled(session):
        return _expired()
    user_id, version, session_id = cookie
    grant = await mcp_oauth.pending(session, request_id, config)
    if grant is None or (grant.user_id, grant.session_version, grant.session_id) != (user_id, version, session_id):
        return _expired()
    user = await mcp_oauth.grant_user(session, grant, config)
    client = await provider.get_client(grant.client_id)
    if user is None or client is None:
        return _expired()

    redirect_uri = grant.authorization["redirect_uri"]
    action = mcp_oauth.CONSENT_PATH + "?" + urlencode({"request": request_id})
    if request.method == "GET":
        name = escape(client.client_name or "This MCP client")
        callback = urlsplit(redirect_uri)
        destination = escape(callback.netloc)
        callback_origin = f"{callback.scheme}://{callback.netloc}"
        if config.mcp_oauth_simplified:
            permissions = "<p>The client will use your current PlainBoard permissions.</p>"
        else:
            permissions = """<fieldset><legend>Permissions</legend>
<label><input type="radio" name="permission" value="read" checked> Read only
<small>View the projects and content you can access.</small></label>
<label><input type="radio" name="permission" value="full"> Use my PlainBoard permissions
<small>View and make changes wherever your role allows it.</small></label></fieldset>"""
        return _page(f"""<h1>Allow MCP access?</h1>
<p><strong>{name}</strong> ({destination}) is requesting access as <strong>{escape(user.name)}</strong>.</p>
<form method="post" action="{escape(action)}">{permissions}
<button name="decision" value="approve">Allow access</button>
<button name="decision" value="deny">Cancel</button></form>""", callback_origin=callback_origin)

    async with request.form() as form:
        decision = form.get("decision")
        if decision == "approve":
            permission = form.get("permission")
            decision = "full" if config.mcp_oauth_simplified else permission
        elif decision != "deny":
            decision = None
    if decision not in ("read", "full", "deny"):
        return _page(f'<h1>Choose MCP permissions</h1><p><a href="{escape(action)}">Return to consent</a></p>', 400)
    code = await mcp_oauth.decide(session, grant, decision)
    if code is None:
        return _expired()
    fields = {"error": "access_denied"} if decision == "deny" else {"code": code}
    reply = RedirectResponse(construct_redirect_uri(redirect_uri, state=grant.authorization["state"], **fields),
                             status_code=303, headers=PRIVATE)
    reply.delete_cookie(mcp_oauth.CONSENT_COOKIE, path="/", secure=True, httponly=True)
    return reply


@router.post(mcp_oauth.PREFIX + "/{operation}")
async def protocol(operation: str, request: Request, session: Session):
    if operation not in ("register", "token", "revoke"):
        return _oauth_error("not_found", 404)
    return await _protocol(operation, request, session)
