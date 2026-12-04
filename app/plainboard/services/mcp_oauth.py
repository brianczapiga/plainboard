"""Per-authorization MCP credentials. OIDC establishes identity, PlainBoard owns consent."""

import hashlib
import re
import secrets
from datetime import UTC, timedelta
from urllib.parse import parse_qs

from mcp.server.auth.provider import (
    AuthorizationCode, AuthorizationParams, AuthorizeError, RefreshToken, RegistrationError, TokenError,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from sqlalchemy import delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ..config import Config, get_config
from ..db import sessionmaker
from ..models import McpOAuthClient, McpOAuthGrant, McpOAuthSpentRefresh, OidcIdentity, OidcSession, User, UserSession, utcnow
from ..security import decrypt, encrypt
from . import sessions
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


def issuer(config: Config) -> str:
    return config.mcp_oauth_resource.removesuffix("/mcp") + PREFIX


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


async def pending(session: AsyncSession, request_id: str, config: Config) -> McpOAuthGrant | None:
    if not re.fullmatch(r"[\w-]{43}", request_id, flags=re.ASCII):
        return None
    return await session.scalar(select(McpOAuthGrant).where(
        McpOAuthGrant.id == digest(request_id), McpOAuthGrant.resource == config.mcp_oauth_resource,
        McpOAuthGrant.expires_at > utcnow(), McpOAuthGrant.read_only.is_(None),
    ))


async def bind(session: AsyncSession, request_id: str, user_id: int, version: int, session_id: str) -> bool:
    result = await session.execute(update(McpOAuthGrant).where(
        McpOAuthGrant.id == digest(request_id), McpOAuthGrant.resource == get_config().mcp_oauth_resource,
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
    # The connection's own session: ended on deny, else it lasts as long as an MCP connection may.
    connection = UserSession.id == grant.session_id
    if decision == "deny":
        await session.execute(delete(UserSession).where(connection))
    else:
        expires_at = utcnow() + timedelta(seconds=get_config().mcp_oauth_max_age_seconds)
        await session.execute(update(UserSession).where(connection).values(expires_at=expires_at))
        # Sessions without a provider refresh token use this deadline to skip refresh until expiry.
        await session.execute(update(OidcSession).where(
            OidcSession.session_id == grant.session_id, OidcSession.refresh_token.is_(None),
        ).values(refresh_at=expires_at))
    await session.commit()
    return code


async def grant_user(session: AsyncSession, grant: McpOAuthGrant, config: Config) -> User | None:
    if grant.user_id is None or grant.session_id is None or grant.session_version is None:
        return None
    oidc = await session.get(OidcSession, grant.session_id)
    if oidc is None or oidc.issuer != config.oidc_issuer:
        return None
    identity = await session.get(OidcIdentity, (oidc.issuer, oidc.subject))
    if identity is None or identity.user_id != grant.user_id:
        return None
    return await sessions.user_of(session, grant.user_id, grant.session_id, grant.session_version)


async def authenticate(session: AsyncSession, config: Config, token: str) -> Principal | None:
    if not token.startswith("pbmcp_") or len(token) != 49:
        return None
    now = utcnow()
    grant = await session.scalar(select(McpOAuthGrant).where(
        McpOAuthGrant.access_hash == digest(token), McpOAuthGrant.resource == config.mcp_oauth_resource,
        McpOAuthGrant.access_expires_at > now, McpOAuthGrant.expires_at > now,
    ))
    if grant is not None and (user := await grant_user(session, grant, config)) is not None:
        return Principal(user=user, mcp_oauth=True, read_only=bool(grant.read_only))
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
        if client.token_endpoint_auth_method not in ("none", "client_secret_post"):
            raise RegistrationError("invalid_client_metadata", "Use none or client_secret_post for client authentication.")
        for uri in client.redirect_uris or []:
            loopback = uri.scheme == "http" and uri.host in {"127.0.0.1", "[::1]", "localhost"}
            reserved = {"code", "state", "error", "error_description", "error_uri"}
            if (not REDIRECT_HOST.fullmatch(uri.host or "") or (uri.scheme != "https" and not loopback)
                    or uri.username is not None or uri.password is not None or uri.fragment is not None
                    or not reserved.isdisjoint(parse_qs(uri.query or "", keep_blank_values=True))):
                raise RegistrationError("invalid_redirect_uri", "Use HTTPS or an HTTP loopback redirect.")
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
            await session.execute(delete(McpOAuthGrant).where(McpOAuthGrant.expires_at <= now))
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
        await session.execute(delete(McpOAuthGrant).where(
            McpOAuthGrant.id.in_(grant_id), McpOAuthGrant.client_id == client.client_id,
            McpOAuthGrant.resource == get_config().mcp_oauth_resource,
        ))
        await session.commit()

    async def _issue(self, client, field, secret, *, rotating: bool = False) -> OAuthToken:
        async with sessionmaker()() as session:
            grant = await self._find(session, client, field, secret)
            if grant is None and rotating:
                await self._revoke_replayed(session, client, secret)
            if grant is None or await grant_user(session, grant, get_config()) is None:
                raise TokenError("invalid_grant", "The authorization expired or is no longer valid.")
            browser_session = await session.get(UserSession, grant.session_id)
            if browser_session is None:
                raise TokenError("invalid_grant", "The sign-in has ended.")
            now = utcnow()
            access_token = "pbmcp_" + secrets.token_urlsafe(32)
            refresh_token = secrets.token_urlsafe(32) if "refresh_token" in client.grant_types else None
            expires = min(browser_session.expires_at, now + timedelta(seconds=ACCESS_SECONDS))
            result = await session.execute(update(McpOAuthGrant).where(
                McpOAuthGrant.id == grant.id, field == digest(secret), McpOAuthGrant.expires_at > now,
            ).values(
                code_hash=None, access_hash=digest(access_token), access_expires_at=expires,
                refresh_hash=digest(refresh_token) if refresh_token else None, expires_at=browser_session.expires_at,
            ).returning(McpOAuthGrant.id))
            grant_id = result.scalar_one_or_none()
            if grant_id is None:
                if rotating:
                    await self._revoke_replayed(session, client, secret)
                raise TokenError("invalid_grant", "This credential has already been used.")
            if rotating:
                session.add(McpOAuthSpentRefresh(token_hash=digest(secret), grant_id=grant_id))
            await session.commit()
            return OAuthToken(access_token=access_token, refresh_token=refresh_token, scope=SCOPE,
                              expires_in=int((expires - now).total_seconds()))

    async def revoke(self, client: OAuthClientInformationFull, token: str) -> None:
        token_hash = digest(token)
        spent_grant = select(McpOAuthSpentRefresh.grant_id).where(McpOAuthSpentRefresh.token_hash == token_hash)
        async with sessionmaker()() as session:
            await session.execute(delete(McpOAuthGrant).where(
                McpOAuthGrant.client_id == client.client_id,
                McpOAuthGrant.resource == get_config().mcp_oauth_resource,
                or_(McpOAuthGrant.access_hash == token_hash, McpOAuthGrant.refresh_hash == token_hash,
                    McpOAuthGrant.id.in_(spent_grant)),
            ))
            await session.commit()
