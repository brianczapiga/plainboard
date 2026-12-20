"""Browser consent and MCP OAuth protocol endpoints."""

from typing import Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from mcp.server.auth.handlers.authorize import AuthorizationHandler
from mcp.server.auth.handlers.metadata import MetadataHandler
from mcp.server.auth.handlers.register import RegistrationHandler
from mcp.server.auth.handlers.token import TokenHandler
from mcp.server.auth.middleware.client_auth import AuthenticationError, ClientAuthenticator
from mcp.server.auth.provider import construct_redirect_uri
from mcp.server.auth.routes import build_metadata
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from pydantic import AnyHttpUrl, BaseModel, Field

from ..config import get_config
from ..services import mcp_oauth, personal_tokens
from ..services.errors import ServiceError
from .auth import _oidc_start, _signed_in_elsewhere
from .clients import client_address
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
# Anyone may register and start a sign-in: bounded per address, registrations also for all together.
registrations = personal_tokens.RateLimit(rate=10, window=60)
registrations_total = personal_tokens.RateLimit(rate=120, window=60)
sign_ins = personal_tokens.RateLimit(rate=30, window=60)
PRIVATE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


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
    if operation == "register" and not (registrations.allow(client_address(request)) and registrations_total.allow(0)):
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
        if (len(names) != len(set(names)) or request.query_params.get("code_challenge_method") != "S256"
                or len(request.query_params.get("state", "")) > mcp_oauth.STATE_MAX):
            return _failed("mcp_invalid")
    try:
        reply = await handlers[operation](request)
    except mcp_oauth.ProviderUnavailable:
        return _oauth_error("temporarily_unavailable", 503)
    reply.headers.update(PRIVATE)
    return reply


PKCE_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~"


def _failed(key: str) -> RedirectResponse:
    """A browser step of MCP sign-in that cannot go on: the app says why, in the user's language (auth.oidcError)."""
    return _signed_in_elsewhere(key)


@router.get(mcp_oauth.PREFIX + "/authorize")
async def authorize(request: Request, session: Session):
    if not await _enabled(session):
        return _oauth_error("not_found", 404)
    if not sign_ins.allow(("authorize", client_address(request))):
        return _failed("mcp_busy")
    reply = await _protocol("authorize", request, session)
    # On to PlainBoard's sign-in, or an error back to a client on this computer; never elsewhere
    # without consent (an error answer would make this an open redirect).
    location = reply.headers.get("location", "")
    if reply.status_code in (302, 303) and (location.startswith(mcp_oauth.issuer(get_config()) + "/sign-in?") or mcp_oauth.loopback(location)):
        return reply
    return _failed("mcp_invalid")


@router.get(mcp_oauth.START_PATH)
async def start(request: Request, session: Session):
    request_id = request.query_params.get("request", "")
    if not get_config().mcp_oauth_resource:
        return _oauth_error("not_found", 404)
    if not await _enabled(session):
        return _failed("mcp_expired")
    if not sign_ins.allow(("sign-in", client_address(request))):
        return _failed("mcp_busy")
    grant = await mcp_oauth.pending(session, request_id, get_config())
    if grant is None or grant.session_id is not None:
        return _failed("mcp_expired")
    result = await _oidc_start(session, request, mcp_request=grant.id)
    result.headers.update(PRIVATE)
    return result


class ConsentOut(BaseModel):
    client: str  # empty: the client gave no name
    destination: str  # host[:port] the browser returns to
    redirect_uri: str  # ... the whole address
    local: bool  # ... a program on this computer (loopback); else a website: the page warns
    user: str
    simplified: bool  # no choice of permissions: the user's own


class ConsentIn(BaseModel):
    request: str = Field(max_length=64)
    decision: Literal["approve", "deny"]
    permission: Literal["read", "full"] | None = None


class ConsentDone(BaseModel):
    redirect: str  # the client's callback, with a code or access_denied


async def _consenting(request: Request, session: Session, request_id: str):
    """The pending authorization this browser signed in for, its user and client; None: expired."""
    config = get_config()
    if not config.mcp_oauth_resource:
        raise ServiceError("Not found", 404)
    cookie = mcp_oauth.read_consent_cookie(request.cookies.get(mcp_oauth.CONSENT_COOKIE))
    if not cookie or not await _enabled(session):
        return None
    user_id, version, session_id = cookie
    grant = await mcp_oauth.consenting(session, request_id, config)
    if grant is None or (grant.user_id, grant.session_version, grant.session_id) != (user_id, version, session_id):
        return None
    user = await mcp_oauth.grant_user(session, grant, config)
    client = await provider.get_client(grant.client_id)
    if user is None or client is None:
        return None
    return grant, user, client


# The consent page is the app's (/?mcp_consent=<request>), translated like every page; these are its data.
@router.get(mcp_oauth.CONSENT_API, response_model=ConsentOut)
async def consent(request: Request, session: Session, response: Response, request_id: str = Query("", alias="request", max_length=64)):
    found = await _consenting(request, session, request_id)
    if found is None:
        raise ServiceError("mcp_expired", 400)
    response.headers.update(PRIVATE)
    grant, user, client = found
    redirect_uri = grant.authorization["redirect_uri"]
    return ConsentOut(client=client.client_name or "", destination=urlsplit(redirect_uri).netloc, redirect_uri=redirect_uri,
                      local=mcp_oauth.loopback(redirect_uri), user=user.name, simplified=get_config().mcp_oauth_simplified)


@router.post(mcp_oauth.CONSENT_API, response_model=ConsentDone)
async def decide(body: ConsentIn, request: Request, session: Session, response: Response):
    found = await _consenting(request, session, body.request)
    if found is None:
        raise ServiceError("mcp_expired", 400)
    grant = found[0]
    if body.decision == "deny":
        decision = "deny"
    elif get_config().mcp_oauth_simplified:
        decision = "full"
    elif body.permission is None:
        raise ServiceError("Choose the permissions.", 422)
    else:
        decision = body.permission
    code = await mcp_oauth.decide(session, grant, decision)
    if code is None:
        raise ServiceError("mcp_expired", 400)
    fields = {"error": "access_denied"} if decision == "deny" else {"code": code}
    response.headers.update(PRIVATE)
    response.delete_cookie(mcp_oauth.CONSENT_COOKIE, path="/", secure=True, httponly=True)
    return ConsentDone(redirect=construct_redirect_uri(grant.authorization["redirect_uri"], state=grant.authorization["state"], **fields))


@router.post(mcp_oauth.PREFIX + "/{operation}")
async def protocol(operation: str, request: Request, session: Session):
    if operation not in ("register", "token", "revoke"):
        return _oauth_error("not_found", 404)
    return await _protocol(operation, request, session)
