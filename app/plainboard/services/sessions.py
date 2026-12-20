"""Signed-in browsers (``models.UserSession``): the login cookie names one, signing out deletes it."""

from __future__ import annotations

import secrets
from datetime import timedelta

import httpx
from sqlalchemy import delete, or_, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import Config, get_config
from ..models import OidcSession, User, UserSession, utcnow
from ..security import SESSION_MAX_AGE, decrypt, encrypt, make_session_cookie, read_session_cookie
from . import oidc_provider as provider
from .oidc_policy import apply_admin, evaluate, masked


async def start(session: AsyncSession, user: User) -> str:
    """A new session for the user; returns the value of its login cookie."""
    now = utcnow()
    await session.execute(delete(UserSession).where(UserSession.expires_at <= now))
    row = UserSession(id=secrets.token_urlsafe(32), user_id=user.id, created_at=now, expires_at=now + timedelta(seconds=SESSION_MAX_AGE))
    session.add(row)
    await session.commit()
    return make_session_cookie(user.id, user.session_version, row.id)


async def start_oidc(
    session: AsyncSession, user: User, config: Config, subject: str, token: str | None, id_token: str | None,
    max_age: int | None = None, *, mcp: bool = False,
) -> str:
    """A browser's OIDC sign-in, or (mcp) an MCP connection's own session, which no login cookie names."""
    now = utcnow()
    expires = now + timedelta(seconds=max_age or config.oidc_session_max_age_seconds)
    row = UserSession(id=secrets.token_urlsafe(32), user_id=user.id, created_at=now, expires_at=expires, oidc=True, mcp=mcp)
    await session.execute(delete(UserSession).where(UserSession.expires_at <= now))
    session.add(row)
    await session.flush()
    # No refresh token (only without group rules, oidc.exchange refuses it otherwise): nothing to check
    # again, so the session lasts as long as it may.
    refresh_at = now + timedelta(seconds=config.oidc_refresh_interval_seconds) if token else expires
    session.add(OidcSession(session_id=row.id, issuer=config.oidc_issuer, subject=subject,
                            refresh_token=encrypt(token), id_token=encrypt(id_token), refresh_at=refresh_at))
    await session.commit()
    return make_session_cookie(user.id, user.session_version, row.id)


LEASE_SECONDS = 60  # longer than the three provider calls of a refresh may take together


async def _refresh(session: AsyncSession, config: Config, oidc: OidcSession, user_id: int) -> OidcSession | None:
    """Asks the provider again whether this browser may stay. One request does it (a lease in the
    row); requests that come meanwhile are served on what the session had, rather than wait or fail."""
    now = utcnow()
    session_id, subject = oidc.session_id, oidc.subject
    token = decrypt(oidc.refresh_token)
    lease_until = now + timedelta(seconds=LEASE_SECONDS)
    claim = await session.execute(
        update(OidcSession).where(
            OidcSession.session_id == session_id, OidcSession.refresh_at == oidc.refresh_at,
            or_(OidcSession.refresh_lease_until.is_(None), OidcSession.refresh_lease_until <= now),
        ).values(refresh_lease_until=lease_until).returning(OidcSession.session_id)
    )
    acquired = claim.scalar_one_or_none() is not None
    await session.commit()
    if not acquired:
        # Another request refreshes it (or just did): it keeps what it had until that one is done.
        return await session.get(OidcSession, session_id, populate_existing=True)

    owned = OidcSession.session_id == session_id, OidcSession.refresh_lease_until == lease_until
    try:
        if token is None:
            raise provider.InvalidCredentials()
        async with httpx.AsyncClient(timeout=5) as client:
            metadata = await provider.discover(client, config)
            result = await provider.tokens(client, config, metadata, {"grant_type": "refresh_token", "refresh_token": token})
            # A refresh may come without an ID token (OIDC Core 12.2). Without group rules the accepted
            # refresh token is enough; with them the groups must be read again from a new ID token.
            if result.get("id_token") or config.oidc_login_groups or config.oidc_admin_groups:
                claims = await provider.verified_claims(client, config, metadata, result.get("id_token", ""))
            else:
                claims = None
        admission = evaluate(config, subject, claims) if claims else None
        if claims and (claims["sub"] != subject or not admission.admitted):
            raise provider.InvalidCredentials()
    except provider.InvalidCredentials:
        removed = await session.execute(delete(OidcSession).where(*owned).returning(OidcSession.session_id))
        if removed.scalar_one_or_none() is not None:
            await session.execute(delete(UserSession).where(UserSession.id == session_id))
        await session.commit()
        return None
    except provider.ProviderUnavailable:
        await session.execute(update(OidcSession).where(*owned).values(refresh_lease_until=None))
        await session.commit()
        raise

    rotated = result.get("refresh_token")
    id_token = result.get("id_token")
    fresh = await session.execute(update(OidcSession).where(*owned).values(
        refresh_token=encrypt(rotated if isinstance(rotated, str) and rotated else token),
        id_token=encrypt(id_token) if isinstance(id_token, str) and id_token else OidcSession.id_token,
        refresh_at=utcnow() + timedelta(seconds=config.oidc_refresh_interval_seconds), refresh_lease_until=None,
    ).returning(OidcSession.session_id))
    persisted = fresh.scalar_one_or_none() is not None
    if persisted and admission and (user := await session.get(User, user_id, populate_existing=True)) is not None:
        apply_admin(user, admission.admin)
    await session.commit()
    return await session.get(OidcSession, session_id, populate_existing=True) if persisted else None


def can_use_local_admin_fallback(config: Config, user: User) -> bool:
    return bool(user.enabled and user.is_admin and not user.admin_from_oidc and user.password_hash
                and user.username in config.oidc_local_admin_fallback_users)


async def user_of(session: AsyncSession, user_id: int, session_id: str, version: int | None = None, *, mcp: bool = False) -> User | None:
    """The user of a session that is still open (and, given a version, not signed out everywhere since).
    An MCP connection's session counts only for it (mcp), a browser's only for a browser."""
    row = await session.get(UserSession, session_id)
    if row is None or row.user_id != user_id or row.expires_at <= utcnow() or row.mcp != mcp:
        return None
    user = await session.get(User, user_id)
    if user is None or not user.enabled or (version is not None and user.session_version != version):
        return None
    config = get_config()
    if not row.oidc:
        if config.oidc_mode == "native" and not can_use_local_admin_fallback(config, user):
            return None
        masked(user)
        return user
    oidc = await session.get(OidcSession, session_id)
    if oidc is None or config.oidc_mode == "local" or oidc.issuer != config.oidc_issuer:
        return None
    if oidc.refresh_at <= utcnow():
        oidc = await _refresh(session, config, oidc, user_id)
        if oidc is None:
            return None
        row = await session.get(UserSession, session_id, populate_existing=True)
        if row is None or row.user_id != user_id or row.expires_at <= utcnow():
            return None
        user = await session.get(User, user_id, populate_existing=True)
        if user is None or not user.enabled or (version is not None and user.session_version != version):
            return None
    return user


async def oidc_logout(session: AsyncSession, cookie: str | None) -> str | None:
    """Ends an OIDC session at the provider too: its refresh token is revoked, and the answer is where
    the browser ends its sign-in there (None: nowhere, or not an OIDC session)."""
    signed = read_session_cookie(cookie)
    oidc = await session.get(OidcSession, signed[2]) if signed else None
    config = get_config()
    if oidc is None or config.oidc_mode == "local" or oidc.issuer != config.oidc_issuer:
        return None
    try:
        async with httpx.AsyncClient(timeout=3) as client:
            metadata = await provider.discover(client, config)
            if token := decrypt(oidc.refresh_token):
                await provider.revoke(client, config, metadata, token)
    except provider.ProviderUnavailable:
        return None
    return provider.end_session_url(config, metadata, decrypt(oidc.id_token))


async def end(session: AsyncSession, cookie: str | None) -> None:
    if signed := read_session_cookie(cookie):
        await session.execute(delete(UserSession).where(UserSession.id == signed[2]))
        await session.commit()
