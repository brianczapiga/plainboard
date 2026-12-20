"""What every request passes before a route: which address it came to (PlainBoard or its preview
origin), whether a page of another site sent it (CSRF), how large its body may be, and the
security headers on the answer (HSTS, nosniff, Referrer-Policy, frame-ancestors).

Origins are compared by host (and port): behind a reverse proxy the app does not see the scheme the
browser used. The host is the request's Host, or the X-Forwarded-Host a proxy set; a page of another
site can set neither on a request the browser sends for it."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from starlette.datastructures import Headers
from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse, PlainTextResponse, RedirectResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ..config import get_config
from ..services import preview

SAFE_METHODS = ("GET", "HEAD", "OPTIONS", "TRACE")
# Authenticated by a token in the request, never by the login cookie; and the previewed servers' own business.
NO_CSRF_CHECK = ("/api/internal/", "/api/public/", "/api/v1/signals", "/api/v1/issue", preview.PREFIX + "/", preview.BASE_PREFIX + "/")
# What the preview origin serves: previews, and how one gets in (a token from PlainBoard, a share's password).
PREVIEW_HOST_PATHS = (preview.PREFIX + "/", preview.BASE_PREFIX + "/", "/api/public/preview/")
OWN_SOCKETS = re.compile(r"^/api/(projects/\d+/(ws|browser)|runners/connect)$")
MCP_OAUTH_PATHS = {"/mcp/oauth/token", "/mcp/oauth/register", "/mcp/oauth/revoke"}
IMPORT_PATH = "/api/projects/import"
# Bodies: 1 MB for anybody (the login, the support API, webhooks, the doc assistant); more only after
# the guard knew who sends it. Upload routes and the import may take their files, any other route of
# someone signed in a body of max_upload_mb. An agent's routes need their run's token first.
SMALL_BODY = 1024 * 1024
UPLOADS = re.compile(r"^/api/(tasks/\d+/attachments|agents/\d+/attachments|projects/\d+/(ideas/input|ideas/\d+/attachments|docs/sites/\d+/files|skills|skills/\d+/files))$")
RUN_PATHS = re.compile(r"^/api/internal/runs/(\d+)/")
RUN_UPLOADS = re.compile(r"^/api/internal/runs/\d+/(attachments|doc-files|chat-files)$")
# These check their key or access before they read the body.
KEY_FIRST = ("/api/v1/signals", "/api/v1/issues", preview.PREFIX + "/", preview.BASE_PREFIX + "/")
HSTS = (b"strict-transport-security", b"max-age=31536000")
# On every response of PlainBoard's own; a route's own value of one wins (a stricter CSP of a file, say).
# Not on previews: they carry another server's pages, its own headers, and PlainBoard's page may frame them.
SECURITY_HEADERS = (
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"strict-origin-when-cross-origin"),
    (b"content-security-policy", b"frame-ancestors 'self'"),
)
PREVIEW_PATHS = (preview.PREFIX + "/", preview.BASE_PREFIX + "/")


def _netloc(value: str | None, scheme: str = "") -> str | None:
    """host[:port] in lower case, without the scheme's default port. None: not an address."""
    if not value:
        return None
    value = value.strip().lower()
    if "://" in value:
        parts = urlsplit(value)
        scheme, value = parts.scheme, parts.netloc
    if not value or value == "null":
        return None
    for default_scheme, port in (("http", ":80"), ("https", ":443")):
        if scheme == default_scheme and value.endswith(port):
            value = value[: -len(port)]
    return value


def _hosts(headers: Headers) -> set[str]:
    found = {_netloc(headers.get("host")), _netloc(headers.get("x-forwarded-host", "").split(",")[0])}
    return {host for host in found if host}


def _allowed() -> set[str]:
    return {host for item in get_config().allowed_origins.split(",") if (host := _netloc(item))}


def preview_host() -> str | None:
    return _netloc(preview.origin())


def on_preview_host(headers: Headers) -> bool:
    """The request came to the preview origin. Host or X-Forwarded-Host decide alike: either may say so,
    and the stricter answer wins."""
    host = preview_host()
    return host is not None and host in _hosts(headers)


def is_https(conn: HTTPConnection) -> bool:
    """The browser reached PlainBoard over HTTPS, also behind a reverse proxy (X-Forwarded-Proto)."""
    forwarded = conn.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    return (forwarded or conn.url.scheme) in ("https", "wss")


def secure_cookies(conn: HTTPConnection) -> bool:
    forced = get_config().secure_cookies.strip().lower()
    if forced in ("true", "1", "yes"):
        return True
    if forced in ("false", "0", "no"):
        return False
    return is_https(conn)


def browser_navigation(conn: HTTPConnection) -> bool:
    return (conn.scope["method"] == "GET" and conn.headers.get("sec-fetch-mode") == "navigate"
            and "text/html" in conn.headers.get("accept", "").lower())


def origin_ok(headers: Headers, *extra: str) -> bool:
    """A browser's request (a socket, a form) comes from a page of PlainBoard itself, or of an origin
    that was allowed. Without Origin and Referer it is no browser's: nothing to check."""
    origin = headers.get("origin")
    if origin is None:
        referer = headers.get("referer")
        if not referer:
            return True
        origin = referer
    host = _netloc(origin)
    return host is not None and host in _hosts(headers) | _allowed() | {h for e in extra if (h := _netloc(e))}


def _mb(count: int) -> int:
    return count * 1024 * 1024


async def _signed_in(conn: HTTPConnection) -> bool:
    from ..db import sessionmaker
    from ..security import SESSION_COOKIE
    from ..services import access, mcp_oauth

    if conn.scope.get(access.MCP_PRINCIPAL_SCOPE) is not None:  # an MCP OAuth connection's call, in this process
        return True
    authorization = conn.headers.get("authorization")
    try:
        async with sessionmaker()() as session:
            if await access.principal(session, conn.cookies.get(SESSION_COOKIE), authorization) is not None:
                return True
            # /mcp also takes an MCP OAuth access token (api/mcp_server.Endpoint).
            config, (scheme, _, token) = get_config(), (authorization or "").partition(" ")
            if conn.scope["path"] != "/mcp" or not config.mcp_oauth_resource or scheme.lower() != "bearer":
                return False
            return await mcp_oauth.authenticate(session, config, token.strip()) is not None
    except Exception:  # an OIDC provider that does not answer: not known to be signed in
        return False


async def _body_limit(scope: Scope, conn: HTTPConnection) -> int | JSONResponse:
    """How large the request's body may be, or the answer that refuses it before it is read."""
    config = get_config()
    path, files = scope["path"], _mb(config.max_upload_mb * 10 + 1)
    if run := RUN_PATHS.match(path):
        runs = getattr(scope["app"].state, "runs", None)
        token = conn.headers.get("authorization", "").removeprefix("Bearer ").strip()
        if not token or runs is None or runs.context_for_token(token, int(run[1])) is None:
            return JSONResponse({"detail": "Invalid or expired run token"}, status_code=401)
        return files if RUN_UPLOADS.match(path) else _mb(config.max_upload_mb)
    if path == "/mcp/oauth/register":
        return 16 * 1024
    if path in MCP_OAUTH_PATHS:
        return 64 * 1024
    if path.startswith(KEY_FIRST):
        return files
    upload = path == IMPORT_PATH or UPLOADS.match(path) is not None
    length = conn.headers.get("content-length", "")
    small = int(length) <= SMALL_BODY if length.isdigit() else scope["method"] in SAFE_METHODS or not upload
    if small:  # also streamed bodies of other routes: they are counted against 1 MB
        return SMALL_BODY
    if not await _signed_in(conn):
        return JSONResponse({"detail": "Not authenticated"}, status_code=401) if upload else SMALL_BODY
    return _mb(config.max_import_mb) if path == IMPORT_PATH else files if upload else _mb(config.max_upload_mb)


def _too_large(limit: int) -> JSONResponse:
    return JSONResponse({"detail": f"Too large (max {limit // (1024 * 1024)} MB)"}, status_code=413)


class Guard:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        conn = HTTPConnection(scope)
        path = scope["path"]
        preview_side = on_preview_host(conn.headers)
        if scope["type"] == "websocket":
            if preview_side and OWN_SOCKETS.match(path):
                await send({"type": "websocket.close", "code": 4404})
                return
            await self.app(scope, receive, send)
            return

        if preview_side and not path.startswith(PREVIEW_HOST_PATHS):
            # Nothing of PlainBoard lives here: a path at the root is one a preview page asked for.
            port = preview.port_of_referer(conn.headers.get("referer"), conn.headers.get("host")) or preview.port_of_cookie(conn.cookies.get(preview.PORT_COOKIE))
            query = scope.get("query_string", b"").decode()
            response = (
                RedirectResponse(preview.prefix(port) + path + (f"?{query}" if query else ""), status_code=307)
                if port is not None
                else PlainTextResponse("Not found", status_code=404)
            )
            await response(scope, receive, send)
            return
        if scope["method"] not in SAFE_METHODS and path not in MCP_OAUTH_PATHS and not path.startswith(NO_CSRF_CHECK) and not origin_ok(conn.headers):
            await JSONResponse({"detail": "This request came from a page of another site."}, status_code=403)(scope, receive, send)
            return

        limit = await _body_limit(scope, conn)
        if isinstance(limit, JSONResponse):
            await limit(scope, receive, send)
            return
        length = conn.headers.get("content-length", "")
        if length.isdigit() and int(length) > limit:
            await _too_large(limit)(scope, receive, send)
            return
        received, refused, started = 0, False, False

        async def limited_receive() -> Message:
            # Without Content-Length: counted as it comes; over the limit the 413 is the answer and the
            # route sees the client gone.
            nonlocal received, refused
            if refused:
                return {"type": "http.disconnect"}
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    refused = True
                    if not started:
                        await _too_large(limit)(scope, receive, send_with_headers)
                    return {"type": "http.disconnect"}
            return message

        added = (*((HSTS,) if get_config().hsts and is_https(conn) else ()), *(() if path.startswith(PREVIEW_PATHS) else SECURITY_HEADERS))

        async def send_with_headers(message: Message) -> None:
            if added and message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                present = {name.lower() for name, _ in headers}
                headers += [header for header in added if header[0] not in present]
                message = {**message, "headers": headers}
            await send(message)

        async def app_send(message: Message) -> None:
            nonlocal started
            if refused:
                return  # the 413 was the answer
            started = started or message["type"] == "http.response.start"
            await send_with_headers(message)

        await self.app(scope, limited_receive, app_send)
