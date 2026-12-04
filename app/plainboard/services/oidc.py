"""Browser authorization transactions and local account resolution."""

import hashlib
import secrets
from datetime import timedelta

import httpx
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import Config
from ..models import OidcIdentity, OidcSession, OidcTransaction, User, UserSession, utcnow
from . import oidc_provider as provider, users
from .errors import ServiceError
from .oidc_policy import apply_admin, evaluate

TRANSACTION_AGE = 600
BROWSER_COOKIE = "__Host-pb_oidc_browser"


class SignInError(ServiceError):
    """Why a browser's sign-in failed; ``key`` names the message the page shows (i18n)."""

    def __init__(self, key: str, message: str, status_code: int):
        super().__init__(message, status_code)
        self.key = key


def error_key(error: ServiceError) -> str:
    if isinstance(error, SignInError):
        return error.key
    if isinstance(error, provider.ProviderUnavailable):
        return "unavailable"
    if isinstance(error, provider.InvalidCredentials):
        return "rejected"
    return "failed"


def uses_groups(config: Config) -> bool:
    """Whether sign-in or admin rights depend on the provider's groups, which a session must check again."""
    return bool(config.oidc_login_groups or config.oidc_admin_groups)


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


async def begin(session: AsyncSession, config: Config, browser: str, link_session: str | None, mcp_request: str | None = None) -> str:
    async with httpx.AsyncClient(timeout=8) as client:
        metadata = await provider.discover(client, config)
    state, verifier, nonce = (secrets.token_urlsafe(32) for _ in range(3))
    now = utcnow()
    await session.execute(delete(OidcTransaction).where(OidcTransaction.expires_at <= now))
    session.add(OidcTransaction(
        state_hash=_digest(state), browser_hash=_digest(browser), verifier=verifier, nonce=nonce,
        link_session_id=link_session, mcp_request=mcp_request, expires_at=now + timedelta(seconds=TRANSACTION_AGE),
    ))
    await session.commit()
    return provider.authorization_url(config, metadata["authorization_endpoint"], state, nonce, verifier)


async def exchange(
    session: AsyncSession, config: Config, state: str, browser: str, code: str,
    current_session: str, current_user: User | None,
) -> tuple[User, str, str | None, str | None, bool, str | None]:
    """The account an authorization code signs in to (or, when linking, links to). Returns the user,
    the subject, the refresh and ID tokens, whether this was a link, and any pending MCP request."""
    transaction = (await session.execute(
        delete(OidcTransaction).where(
            OidcTransaction.state_hash == _digest(state), OidcTransaction.browser_hash == _digest(browser),
            OidcTransaction.expires_at > utcnow(),
        ).returning(OidcTransaction)
    )).scalar_one_or_none()
    await session.commit()
    if transaction is None:
        raise SignInError("expired", "The sign-in request expired or does not match this browser.", 400)
    linking = transaction.link_session_id is not None
    if linking and (config.oidc_mode != "linked" or current_user is None or transaction.link_session_id != current_session):
        raise SignInError("wrong_account", "Sign in to the account you want to link and try again.", 403)
    async with httpx.AsyncClient(timeout=8) as client:
        metadata = await provider.discover(client, config)
        result = await provider.tokens(client, config, metadata, {
            "grant_type": "authorization_code", "code": code, "code_verifier": transaction.verifier,
            "redirect_uri": config.oidc_redirect_uri,
        })
        claims = await provider.verified_claims(client, config, metadata, result.get("id_token", ""), nonce=transaction.nonce)
    subject = claims["sub"]
    admission = evaluate(config, subject, claims)
    if not admission.admitted:
        raise SignInError("groups", "Your identity provider groups do not permit sign-in.", 403)
    issued = result.get("refresh_token")
    if not linking and uses_groups(config) and not (isinstance(issued, str) and issued):
        # Without a refresh token the groups could not be checked again until the session ends.
        raise SignInError("no_refresh_token", "The identity provider issued no refresh token, which group rules need.", 403)
    identity = await session.get(OidcIdentity, (config.oidc_issuer, subject))
    if linking:
        assert current_user is not None
        if identity and identity.user_id != current_user.id:
            raise SignInError("already_linked", "This identity is already linked to another account.", 409)
        link = await session.get(UserSession, current_session)
        user = await users.get(session, current_user.id)
        if (link is None or link.user_id != user.id or link.expires_at <= utcnow()
                or user.session_version != current_user.session_version or not user.enabled):
            raise SignInError("wrong_account", "The session used to start linking is no longer valid.", 403)
    elif identity:
        user = await users.get(session, identity.user_id)
    else:
        if config.oidc_mode != "native":
            raise SignInError("not_linked", "Link this identity from an existing PlainBoard account first.", 403)
        fresh = not await session.scalar(select(User.id).limit(1))
        if (fresh and not admission.admin) or (not fresh and not config.oidc_provision_users):
            raise SignInError("no_account", "This identity does not have a PlainBoard account.", 403)
        # A stable, provider-scoped handle avoids collisions with local usernames.
        username = "oidc-" + _digest(config.oidc_issuer + "\n" + subject)[:40]
        name = claims.get("name")
        user = User(username=username, name=name[:100] if isinstance(name, str) and name else username,
                    password_hash="", is_admin=False, admin_from_oidc=False, enabled=True)
        session.add(user)
    if not user.enabled:
        raise SignInError("disabled", "This PlainBoard account is disabled.", 403)
    if not linking:
        apply_admin(user, admission.admin)
    try:
        if not identity:
            await session.flush()
            session.add(OidcIdentity(issuer=config.oidc_issuer, subject=subject, user_id=user.id))
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise SignInError("retry", "The account changed during sign-in. Please retry.", 409) from None
    refresh_token, id_token = result.get("refresh_token"), result.get("id_token")
    return (user, subject, refresh_token if isinstance(refresh_token, str) and refresh_token else None,
            id_token if isinstance(id_token, str) else None, linking, transaction.mcp_request)


async def linked_ids(session: AsyncSession, config: Config, user_ids: list[int]) -> set[int]:
    """Which of these users have an identity of the configured provider linked."""
    if config.oidc_mode == "local" or not user_ids:
        return set()
    return set(await session.scalars(select(OidcIdentity.user_id).where(
        OidcIdentity.issuer == config.oidc_issuer, OidcIdentity.user_id.in_(user_ids))))


async def unlink(session: AsyncSession, config: Config, user: User) -> None:
    """Forgets the user's identity at the configured provider and ends the browsers signed in with it.
    Admin rights that only the provider's groups gave go with it."""
    await session.execute(delete(OidcIdentity).where(OidcIdentity.issuer == config.oidc_issuer, OidcIdentity.user_id == user.id))
    signed_in = select(OidcSession.session_id).join(UserSession, UserSession.id == OidcSession.session_id).where(UserSession.user_id == user.id)
    await session.execute(delete(UserSession).where(UserSession.id.in_(signed_in)))
    apply_admin(user, False)
    await session.commit()
