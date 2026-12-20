"""Per-authorization MCP credentials. OIDC establishes identity, PlainBoard owns consent."""

import hashlib
import re
import secrets
from datetime import UTC, timedelta
from urllib.parse import parse_qs, urlsplit

import httpx

from mcp.server.auth.provider import (
    AuthorizationCode, AuthorizationParams, AuthorizeError, RefreshToken, RegistrationError, TokenError,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ..config import Config, get_config
from ..db import sessionmaker
from ..models import McpOAuthClient, McpOAuthGrant, McpOAuthSpentRefresh, OidcIdentity, OidcSession, User, UserSession, utcnow
from ..security import decrypt, encrypt, sign, unsign
from . import sessions
from . import oidc_provider
from .access import Principal
from .oidc_provider import ProviderUnavailable as ProviderUnavailable

PREFIX = "/mcp/oauth"
METADATA_PATH = "/.well-known/oauth-authorization-server" + PREFIX
CONSENT_QUERY = "mcp_consent"
CONSENT_PAGE = f"/?{CONSENT_QUERY}="  # the app shows it, translated; it reads and answers CONSENT_API
CONSENT_API = "/api/auth/mcp/consent"
START_PATH = PREFIX + "/sign-in"
CONSENT_COOKIE = "__Host-pb_mcp_consent"  # the MCP connection's own session, for the consent page only
SCOPE = "mcp"
REDIRECT_HOST = re.compile(r"(?:[a-zA-Z0-9.-]+|\[[a-fA-F0-9:]+\])")
ACCESS_SECONDS = 600
REQUEST_SECONDS = 600
CODE_SECONDS = 90
UNUSED_CLIENTS = 500  # registered clients without a grant that are kept; older ones go first
NAME_MAX = 60  # a client's name on the consent page: short, printable, so it can't pose as the page's own text
STATE_MAX = 512
PENDING_PER_CLIENT = 20  # sign-ins that wait for consent, per client and in all
PENDING_TOTAL = 2000
SPENT_KEPT = 5  # used codes and refresh tokens a grant keeps, to notice their reuse
USED_EVERY = 60  # seconds between two notes of a connection's last use
LOOPBACK = {"127.0.0.1", "[::1]", "::1", "localhost"}


def issuer(config: Config) -> str:
    return config.mcp_oauth_resource.removesuffix("/mcp") + PREFIX


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def loopback(uri: str) -> bool:
    return (urlsplit(uri).hostname or "").lower() in LOOPBACK or urlsplit(uri).netloc.startswith("[::1]")


async def pending(session: AsyncSession, request_id: str, config: Config) -> McpOAuthGrant | None:
    """The authorization a sign-in link names (its request, which only the link holds)."""
    if not re.fullmatch(r"[\w-]{43}", request_id, flags=re.ASCII):
        return None
    return await consenting(session, digest(request_id), config)


async def consenting(session: AsyncSession, grant_id: str, config: Config) -> McpOAuthGrant | None:
    """An authorization that still waits for consent, by its id (the request's hash)."""
    if not re.fullmatch(r"[0-9a-f]{64}", grant_id):
        return None
    return await session.scalar(select(McpOAuthGrant).where(
        McpOAuthGrant.id == grant_id, McpOAuthGrant.resource == config.mcp_oauth_resource,
        McpOAuthGrant.expires_at > utcnow(), McpOAuthGrant.read_only.is_(None),
    ))


def consent_cookie(user_id: int, version: int, session_id: str) -> str:
    """The consent page's cookie: signed for this purpose only, so it is never a login cookie."""
    return sign({"u": user_id, "v": version, "s": session_id}, "mcp-consent")


def read_consent_cookie(value: str | None) -> tuple[int, int, str] | None:
    data = unsign(value, "mcp-consent", REQUEST_SECONDS)
    try:
        return (int(data["u"]), int(data["v"]), str(data["s"])) if data else None
    except (KeyError, TypeError, ValueError):
        return None


async def bind(session: AsyncSession, grant_id: str, user_id: int, version: int, session_id: str) -> bool:
    result = await session.execute(update(McpOAuthGrant).where(
        McpOAuthGrant.id == grant_id, McpOAuthGrant.resource == get_config().mcp_oauth_resource,
        McpOAuthGrant.expires_at > utcnow(), McpOAuthGrant.session_id.is_(None),
    ).values(session_id=session_id, user_id=user_id, session_version=version).returning(McpOAuthGrant.id))
    await session.commit()
    return result.scalar_one_or_none() is not None


async def decide(session: AsyncSession, grant: McpOAuthGrant, decision: str) -> str | None:
    match = (McpOAuthGrant.id == grant.id, McpOAuthGrant.session_id == grant.session_id,
             McpOAuthGrant.read_only.is_(None), McpOAuthGrant.expires_at > utcnow())
    code = secrets.token_urlsafe(32)
    if decision == "deny":
        statement = delete(McpOAuthGrant).where(*match)
    else:
        statement = update(McpOAuthGrant).where(*match).values(
            read_only=decision == "read", code_hash=digest(code),
            expires_at=utcnow() + timedelta(seconds=CODE_SECONDS),
        )
    result = await session.execute(statement.returning(McpOAuthGrant.id))
    if result.scalar_one_or_none() is None:
        await session.rollback()
        return None
    await session.commit()
    if decision == "deny":  # the connection's own session ends with it; an approved one is extended when its code is used
        await end_sessions(session, [grant.session_id])
    return code


async def end_sessions(session: AsyncSession, session_ids: list[str | None]) -> None:
    """Ends MCP connections' own sessions (their grants go with them) and revokes their provider
    refresh tokens, best effort."""
    ids = [i for i in session_ids if i]
    if not ids:
        return
    tokens = [t for (t,) in (await session.execute(
        select(OidcSession.refresh_token).join(UserSession, UserSession.id == OidcSession.session_id)
        .where(OidcSession.session_id.in_(ids), UserSession.mcp.is_(True)))).all() if t]
    await session.execute(delete(UserSession).where(UserSession.id.in_(ids), UserSession.mcp.is_(True)))
    await session.commit()
    if not tokens:
        return
    config = get_config()
    try:
        async with httpx.AsyncClient(timeout=3) as client:
            metadata = await oidc_provider.discover(client, config)
            for token in tokens:
                if plain := decrypt(token):
                    await oidc_provider.revoke(client, config, metadata, plain)
    except ProviderUnavailable:
        pass


async def _remove(session: AsyncSession, *where) -> None:  # noqa: ANN002
    """Removes the grants that match, with their sessions."""
    found = (await session.execute(select(McpOAuthGrant.id, McpOAuthGrant.session_id).where(*where))).all()
    if not found:
        return
    await session.execute(delete(McpOAuthGrant).where(McpOAuthGrant.id.in_([g for g, _ in found])))
    await session.commit()
    await end_sessions(session, [s for _, s in found])


async def connections(session: AsyncSession, user: User, config: Config) -> list[dict]:
    """A person's approved MCP connections, newest first."""
    rows = (await session.execute(
        select(McpOAuthGrant, McpOAuthClient).join(McpOAuthClient, McpOAuthClient.id == McpOAuthGrant.client_id)
        .where(McpOAuthGrant.user_id == user.id, McpOAuthGrant.read_only.is_not(None), McpOAuthGrant.code_hash.is_(None),
               McpOAuthGrant.resource == config.mcp_oauth_resource, McpOAuthGrant.expires_at > utcnow())
        .order_by(McpOAuthGrant.created_at.desc()))).all()
    return [{
        "id": grant.id, "client": client.metadata_json.get("client_name") or "",
        "destination": grant.authorization.get("redirect_uri") or "", "read_only": bool(grant.read_only),
        "created_at": grant.created_at, "last_used_at": grant.last_used_at, "expires_at": grant.expires_at,
    } for grant, client in rows]


async def disconnect(session: AsyncSession, user: User, grant_id: str) -> bool:
    found = await session.scalar(select(McpOAuthGrant.id).where(McpOAuthGrant.id == grant_id, McpOAuthGrant.user_id == user.id))
    if found is None:
        return False
    await _remove(session, McpOAuthGrant.id == grant_id)
    return True


async def grant_user(session: AsyncSession, grant: McpOAuthGrant, config: Config) -> User | None:
    if grant.user_id is None or grant.session_id is None or grant.session_version is None:
        return None
    oidc = await session.get(OidcSession, grant.session_id)
    if oidc is None or oidc.issuer != config.oidc_issuer:
        return None
    identity = await session.get(OidcIdentity, (oidc.issuer, oidc.subject))
    if identity is None or identity.user_id != grant.user_id:
        return None
    return await sessions.user_of(session, grant.user_id, grant.session_id, grant.session_version, mcp=True)


async def authenticate(session: AsyncSession, config: Config, token: str) -> Principal | None:
    if not token.startswith("pbmcp_") or len(token) != 49:
        return None
    now = utcnow()
    grant = await session.scalar(select(McpOAuthGrant).where(
        McpOAuthGrant.access_hash == digest(token), McpOAuthGrant.resource == config.mcp_oauth_resource,
        McpOAuthGrant.access_expires_at > now, McpOAuthGrant.expires_at > now,
    ))
    if grant is not None and (user := await grant_user(session, grant, config)) is not None:
        if grant.last_used_at is None or grant.last_used_at <= now - timedelta(seconds=USED_EVERY):
            await session.execute(update(McpOAuthGrant).where(McpOAuthGrant.id == grant.id).values(last_used_at=now))
            await session.commit()
        return Principal(user=user, mcp_oauth=True, read_only=bool(grant.read_only), oauth_grant=grant.id, oauth_client=grant.client_id)
    return None


class Provider:
    """Storage for the MCP SDK's authorization, PKCE, token and revocation handlers."""

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        async with sessionmaker()() as session:
            row = await session.get(McpOAuthClient, client_id)
            if row is None:
                return None
            return OAuthClientInformationFull.model_validate(row.metadata_json | {"client_secret": decrypt(row.secret)})

    async def register_client(self, client: OAuthClientInformationFull) -> None:
        config = get_config()
        if client.token_endpoint_auth_method not in ("none", "client_secret_post"):
            raise RegistrationError("invalid_client_metadata", "Use none or client_secret_post for client authentication.")
        name = client.client_name or ""
        if len(name) > NAME_MAX or not name.isprintable():
            raise RegistrationError("invalid_client_metadata", f"client_name: at most {NAME_MAX} printable characters.")
        own = {urlsplit(o).hostname for o in (config.mcp_oauth_resource, config.preview_origin.strip()) if o}
        allowed = {h.strip().lower() for h in config.mcp_oauth_redirect_hosts}
        for uri in client.redirect_uris or []:
            host = (uri.host or "").lower()
            local = host in LOOPBACK and uri.scheme in ("http", "https")
            reserved = {"code", "state", "error", "error_description", "error_uri"}
            if (not REDIRECT_HOST.fullmatch(host) or (not local and (uri.scheme != "https" or host not in allowed or host in own))
                    or uri.username is not None or uri.password is not None or uri.fragment is not None
                    or not reserved.isdisjoint(parse_qs(uri.query or "", keep_blank_values=True))):
                raise RegistrationError("invalid_redirect_uri", "Use an HTTP loopback redirect or an HTTPS one on an allowed host.")
        metadata = client.model_dump(mode="json", exclude={"client_secret"})
        async with sessionmaker()() as session:
            session.add(McpOAuthClient(id=client.client_id, metadata_json=metadata, secret=encrypt(client.client_secret)))
            await session.flush()
            kept = aliased(McpOAuthClient)
            unused = (select(kept.id)
                      .where(~select(McpOAuthGrant.id).where(McpOAuthGrant.client_id == kept.id).exists())
                      .order_by(kept.created_at.desc(), kept.id).offset(UNUSED_CLIENTS))
            await session.execute(delete(McpOAuthClient).where(McpOAuthClient.id.in_(unused)))
            await session.commit()

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        config = get_config()
        if params.resource not in (None, config.mcp_oauth_resource):
            raise AuthorizeError("invalid_request", "Unknown MCP resource.")
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", params.code_challenge):
            raise AuthorizeError("invalid_request", "A valid S256 PKCE challenge is required.")
        request_id = secrets.token_urlsafe(32)
        now = utcnow()
        async with sessionmaker()() as session:
            await _remove(session, McpOAuthGrant.expires_at <= now)
            waiting = select(func.count()).select_from(McpOAuthGrant).where(McpOAuthGrant.read_only.is_(None))
            if (await session.scalar(waiting.where(McpOAuthGrant.client_id == client.client_id)) >= PENDING_PER_CLIENT
                    or await session.scalar(waiting) >= PENDING_TOTAL):
                raise AuthorizeError("temporarily_unavailable", "Too many sign-ins wait for consent.")
            session.add(McpOAuthGrant(
                id=digest(request_id), client_id=client.client_id, resource=config.mcp_oauth_resource,
                authorization=params.model_dump(mode="json"),
                expires_at=now + timedelta(seconds=REQUEST_SECONDS),
            ))
            await session.commit()
        return f"{issuer(config)}/sign-in?request={request_id}"

    async def load_authorization_code(self, client: OAuthClientInformationFull, code: str) -> AuthorizationCode | None:
        async with sessionmaker()() as session:
            grant = await self._find(session, client, McpOAuthGrant.code_hash, code)
            if grant is None:
                await self._revoke_replayed(session, client, code)  # a code used twice ends what it gave
                return None
            params = AuthorizationParams.model_validate(grant.authorization)
            return AuthorizationCode(
                code=code, scopes=[SCOPE], expires_at=grant.expires_at.replace(tzinfo=UTC).timestamp(), client_id=grant.client_id,
                code_challenge=params.code_challenge, redirect_uri=params.redirect_uri,
                redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly, resource=grant.resource,
            )

    async def load_refresh_token(self, client: OAuthClientInformationFull, token: str) -> RefreshToken | None:
        async with sessionmaker()() as session:
            grant = await self._find(session, client, McpOAuthGrant.refresh_hash, token)
            if grant is None:
                await self._revoke_replayed(session, client, token)
                return None
            return RefreshToken(token=token, client_id=grant.client_id, scopes=[SCOPE],
                                expires_at=int(grant.expires_at.replace(tzinfo=UTC).timestamp()), resource=grant.resource)

    async def exchange_authorization_code(self, client: OAuthClientInformationFull, code: AuthorizationCode) -> OAuthToken:
        return await self._issue(client, McpOAuthGrant.code_hash, code.code)

    async def exchange_refresh_token(self, client: OAuthClientInformationFull, token: RefreshToken, scopes: list[str]) -> OAuthToken:
        return await self._issue(client, McpOAuthGrant.refresh_hash, token.token, rotating=True)

    @staticmethod
    async def _find(session, client, field, secret):
        return await session.scalar(select(McpOAuthGrant).where(
            field == digest(secret), McpOAuthGrant.client_id == client.client_id,
            McpOAuthGrant.resource == get_config().mcp_oauth_resource, McpOAuthGrant.expires_at > utcnow(),
        ))

    @staticmethod
    async def _revoke_replayed(session: AsyncSession, client: OAuthClientInformationFull, secret: str) -> None:
        grant_id = select(McpOAuthSpentRefresh.grant_id).where(McpOAuthSpentRefresh.token_hash == digest(secret))
        await _remove(session, McpOAuthGrant.id.in_(grant_id), McpOAuthGrant.client_id == client.client_id,
                      McpOAuthGrant.resource == get_config().mcp_oauth_resource)

    async def _issue(self, client, field, secret, *, rotating: bool = False) -> OAuthToken:
        config = get_config()
        async with sessionmaker()() as session:
            grant = await self._find(session, client, field, secret)
            if grant is None:
                await self._revoke_replayed(session, client, secret)
            if grant is None or await grant_user(session, grant, config) is None:
                raise TokenError("invalid_grant", "The authorization expired or is no longer valid.")
            own_session = await session.get(UserSession, grant.session_id)
            oidc = await session.get(OidcSession, grant.session_id)
            if own_session is None or oidc is None:
                raise TokenError("invalid_grant", "The sign-in has ended.")
            now = utcnow()
            ends = own_session.expires_at
            if not rotating:
                # The code is used: from now on the connection lasts as long as one may. Without a provider
                # refresh token nothing asks the provider again, so no longer than a browser's sign-in.
                lifetime = config.mcp_oauth_max_age_seconds
                if not oidc.refresh_token:
                    lifetime = min(lifetime, config.oidc_session_max_age_seconds)
                ends = now + timedelta(seconds=lifetime)
            access_token = "pbmcp_" + secrets.token_urlsafe(32)
            refresh_token = secrets.token_urlsafe(32) if "refresh_token" in client.grant_types else None
            expires = min(ends, now + timedelta(seconds=ACCESS_SECONDS))
            result = await session.execute(update(McpOAuthGrant).where(
                McpOAuthGrant.id == grant.id, field == digest(secret), McpOAuthGrant.expires_at > now,
            ).values(
                code_hash=None, access_hash=digest(access_token), access_expires_at=expires,
                refresh_hash=digest(refresh_token) if refresh_token else None, expires_at=ends,
            ).returning(McpOAuthGrant.id))
            grant_id = result.scalar_one_or_none()
            if grant_id is None:
                await session.rollback()
                await self._revoke_replayed(session, client, secret)
                raise TokenError("invalid_grant", "This credential has already been used.")
            if not rotating:
                await session.execute(update(UserSession).where(UserSession.id == grant.session_id).values(expires_at=ends))
                if not oidc.refresh_token:  # nothing to refresh with: the session stays as it is until it ends
                    await session.execute(update(OidcSession).where(OidcSession.session_id == grant.session_id).values(refresh_at=ends))
            # Used codes and refresh tokens: their reuse ends the connection. The last few are enough.
            session.add(McpOAuthSpentRefresh(token_hash=digest(secret), grant_id=grant_id, created_at=now))
            await session.flush()
            kept = (select(McpOAuthSpentRefresh.token_hash).where(McpOAuthSpentRefresh.grant_id == grant_id)
                    .order_by(McpOAuthSpentRefresh.created_at.desc()).limit(SPENT_KEPT))
            await session.execute(delete(McpOAuthSpentRefresh).where(
                McpOAuthSpentRefresh.grant_id == grant_id, McpOAuthSpentRefresh.token_hash.not_in(kept)))
            await session.commit()
            return OAuthToken(access_token=access_token, refresh_token=refresh_token, scope=SCOPE,
                              expires_in=int((expires - now).total_seconds()))

    async def revoke(self, client: OAuthClientInformationFull, token: str) -> None:
        token_hash = digest(token)
        spent_grant = select(McpOAuthSpentRefresh.grant_id).where(McpOAuthSpentRefresh.token_hash == token_hash)
        async with sessionmaker()() as session:
            await _remove(session, McpOAuthGrant.client_id == client.client_id,
                          McpOAuthGrant.resource == get_config().mcp_oauth_resource,
                          or_(McpOAuthGrant.access_hash == token_hash, McpOAuthGrant.refresh_hash == token_hash,
                              McpOAuthGrant.id.in_(spent_grant)))
