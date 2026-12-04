"""Communication with the configured OIDC provider."""

import base64
import hashlib
import secrets
import time
from urllib.parse import urlencode, urlsplit

import httpx
import jwt

from ..config import Config
from .errors import ServiceError


# The provider's metadata and keys change rarely: fetched again after this long, or at once for a key
# id we have not seen (key rotation). Keyed by URL, so a changed issuer never sees the old ones.
CACHE_SECONDS = 300
CLOCK_LEEWAY_SECONDS = 60  # the provider's clock may run a little ahead of ours
_cache: dict[str, tuple[float, dict]] = {}


def clear_cache() -> None:
    _cache.clear()


class ProviderUnavailable(ServiceError):
    def __init__(self):
        super().__init__("The sign-in provider is temporarily unavailable.", 503)


class InvalidCredentials(ServiceError):
    def __init__(self):
        super().__init__("The sign-in provider rejected the credentials.", 401)


def authorization_url(config: Config, endpoint: str, state: str, nonce: str, verifier: str) -> str:
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    scopes = [*config.oidc_scopes]
    if config.oidc_offline_access:
        scopes.append("offline_access")
    query = urlencode({
        "client_id": config.oidc_client_id, "redirect_uri": config.oidc_redirect_uri,
        "response_type": "code", "scope": " ".join(scopes), "state": state, "nonce": nonce,
        "code_challenge_method": "S256", "code_challenge": challenge,
    })
    return endpoint + ("&" if urlsplit(endpoint).query else "?") + query


async def _json(client: httpx.AsyncClient, url: str, **request) -> dict:
    try:
        response = await (client.post(url, **request) if request else client.get(url))
        if request and response.status_code in (400, 401):
            error = response.json()
            if isinstance(error, dict) and error.get("error") == "invalid_grant":
                raise InvalidCredentials()
        response.raise_for_status()
        data = response.json()
        if isinstance(data, dict):
            return data
    except (httpx.HTTPError, ValueError):
        pass
    raise ProviderUnavailable()


async def _cached(client: httpx.AsyncClient, url: str, *, fresh: bool = False) -> dict:
    found = _cache.get(url)
    if found and not fresh and time.monotonic() - found[0] < CACHE_SECONDS:
        return found[1]
    data = await _json(client, url)
    _cache[url] = (time.monotonic(), data)
    return data


async def discover(client: httpx.AsyncClient, config: Config) -> dict:
    url = config.oidc_issuer.rstrip("/") + "/.well-known/openid-configuration"
    metadata = await _cached(client, url)
    if metadata.get("issuer") != config.oidc_issuer:
        _cache.pop(url, None)
        raise ProviderUnavailable()
    for key in ("authorization_endpoint", "token_endpoint", "jwks_uri", "revocation_endpoint", "end_session_endpoint"):
        value = metadata.get(key)
        optional = key in ("revocation_endpoint", "end_session_endpoint")
        if value is None and optional:
            continue
        if not isinstance(value, str) or not _https(value):
            _cache.pop(url, None)
            raise ProviderUnavailable()
    return metadata


def _https(value: str) -> bool:
    endpoint = urlsplit(value)
    return endpoint.scheme == "https" and bool(endpoint.hostname) and not endpoint.username and not endpoint.fragment


async def tokens(client: httpx.AsyncClient, config: Config, metadata: dict, data: dict) -> dict:
    return await _json(
        client, metadata["token_endpoint"], data=data,
        auth=(config.oidc_client_id, config.oidc_client_secret.get_secret_value()),
    )


async def _signed_claims(
    client: httpx.AsyncClient, config: Config, metadata: dict, token: str, audience: str,
) -> tuple[dict, dict]:
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError:
        raise InvalidCredentials() from None

    def matching(keys: dict) -> list:
        return [
            key for key in keys.get("keys") or []
            if isinstance(key, dict) and key.get("kid") == header.get("kid") and key.get("use", "sig") == "sig"
            and key.get("alg", config.oidc_signing_algorithm) == config.oidc_signing_algorithm
        ]

    matches = matching(await _cached(client, metadata["jwks_uri"]))
    if not matches:  # perhaps the provider rotated its keys since we fetched them
        matches = matching(await _cached(client, metadata["jwks_uri"], fresh=True))
    try:
        if header.get("alg") != config.oidc_signing_algorithm:
            raise ValueError("Unexpected signing algorithm")
        if len(matches) != 1:
            raise ValueError("No unique signing key")
        key = jwt.PyJWK.from_dict(matches[0], algorithm=config.oidc_signing_algorithm)
        claims = jwt.decode(
            token, key.key, algorithms=[config.oidc_signing_algorithm],
            issuer=config.oidc_issuer, audience=audience,
            options={"require": ["iss", "sub", "aud", "iat", "exp"]}, leeway=CLOCK_LEEWAY_SECONDS,
        )
        if not claims["sub"] or len(claims["sub"]) > 255:
            raise ValueError("Invalid subject")
        return header, claims
    except (jwt.PyJWTError, ValueError, TypeError, KeyError, AttributeError):
        raise InvalidCredentials() from None


async def verified_claims(
    client: httpx.AsyncClient, config: Config, metadata: dict, token: str, *, nonce: str | None = None,
) -> dict:
    _, claims = await _signed_claims(client, config, metadata, token, config.oidc_client_id)
    try:
        audience = claims["aud"]
        if ("azp" in claims or isinstance(audience, list) and len(audience) > 1) and claims.get("azp") != config.oidc_client_id:
            raise ValueError("Wrong authorized party")
        if nonce is not None and not secrets.compare_digest(str(claims.get("nonce", "")), nonce):
            raise ValueError("Wrong nonce")
        return claims
    except (jwt.PyJWTError, ValueError, TypeError, KeyError, AttributeError):
        raise InvalidCredentials() from None


async def verified_mcp_access_token(client: httpx.AsyncClient, config: Config, metadata: dict, token: str) -> dict:
    header, claims = await _signed_claims(client, config, metadata, token, config.mcp_oauth_resource)
    scope = claims.get("scope")
    if (claims["aud"] not in (config.mcp_oauth_resource, [config.mcp_oauth_resource])
            or not (header.get("typ") in ("at+jwt", "application/at+jwt") or claims.get("typ") == "Bearer")
            or not isinstance(scope, str) or "mcp" not in scope.split()):
        raise InvalidCredentials()
    return claims


async def revoke(client: httpx.AsyncClient, config: Config, metadata: dict, refresh_token: str) -> None:
    """Best effort (RFC 7009): signing out must not wait on, or fail with, the provider."""
    if endpoint := metadata.get("revocation_endpoint"):
        try:
            await client.post(endpoint, data={"token": refresh_token, "token_type_hint": "refresh_token"},
                              auth=(config.oidc_client_id, config.oidc_client_secret.get_secret_value()))
        except httpx.HTTPError:
            pass


def end_session_url(config: Config, metadata: dict, id_token: str | None) -> str | None:
    """Where the browser ends its session at the provider (RP-initiated logout), then comes back to /."""
    endpoint = metadata.get("end_session_endpoint")
    if not endpoint:
        return None
    parts = urlsplit(config.oidc_redirect_uri)
    query = {"client_id": config.oidc_client_id, "post_logout_redirect_uri": f"{parts.scheme}://{parts.netloc}/"}
    if id_token:
        query["id_token_hint"] = id_token
    return endpoint + ("&" if urlsplit(endpoint).query else "?") + urlencode(query)
