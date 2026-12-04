"""Use an access token issued for this MCP resource as an existing PlainBoard user."""

import httpx
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from ..config import Config
from ..models import OidcIdentity, User
from . import oidc_provider
from .access import Principal
from .oidc_policy import evaluate
from .oidc_provider import ProviderUnavailable as ProviderUnavailable


async def authenticate(session: AsyncSession, config: Config, token: str) -> Principal | None:
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            metadata = await oidc_provider.discover(client, config)
            claims = await oidc_provider.verified_mcp_access_token(client, config, metadata, token)
    except oidc_provider.InvalidCredentials:
        return None

    subject = claims["sub"]
    admission = evaluate(config, subject, claims)
    if not admission.admitted:
        return None
    identity = await session.get(OidcIdentity, (config.oidc_issuer, subject))
    user = await session.get(User, identity.user_id) if identity else None
    if user is None or not user.enabled:
        return None
    local_admin = user.is_admin and not user.admin_from_oidc
    set_committed_value(user, "is_admin", local_admin or admission.admin)
    return Principal(user=user, mcp_oauth=True)
