from urllib.parse import parse_qs, urlsplit

import pytest

from plainboard.config import Config
from plainboard.services.oidc_provider import authorization_url


@pytest.mark.parametrize("offline", [False, True])
def test_oidc_authorization_uses_pkce_and_optional_offline_scope(offline):
    config = Config(oidc_client_id="plainboard", oidc_redirect_uri="https://board.test/api/auth/oidc/callback", oidc_offline_access=offline)
    url = authorization_url(config, "https://issuer.test/auth", "state", "nonce", "verifier")
    query = parse_qs(urlsplit(url).query)
    assert query["response_type"] == ["code"]
    assert query["state"] == ["state"]
    assert query["nonce"] == ["nonce"]
    assert query["code_challenge_method"] == ["S256"]
    assert query["code_challenge"] != ["verifier"]
    assert ("offline_access" in query["scope"][0].split()) is offline


@pytest.mark.parametrize(
    ("error", "expected"),
    [("invalid_grant", "InvalidCredentials"), ("temporarily_unavailable", "ProviderUnavailable"),
     ("invalid_client", "ProviderUnavailable")],
)
async def test_token_endpoint_distinguishes_revocation_from_provider_errors(error, expected):
    import httpx

    from plainboard.services import oidc_provider

    transport = httpx.MockTransport(lambda request: httpx.Response(400, json={"error": error}))
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(getattr(oidc_provider, expected)):
            await oidc_provider.tokens(client, Config(), {"token_endpoint": "https://id.test/token"}, {"grant_type": "refresh_token"})


@pytest.fixture
def signer():
    """An RSA key the fake provider signs with, and its JWKS answer (the key ids it publishes)."""
    import json

    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))

    def sign(kid="k1", **claims):
        return jwt.encode(claims, key, algorithm="RS256", headers={"kid": kid})

    def jwks(*kids):
        return {"keys": [{**public, "kid": kid, "use": "sig", "alg": "RS256"} for kid in kids]}

    return sign, jwks


def _config():
    return Config(oidc_issuer="https://id.test", oidc_client_id="plainboard")


def _claims(issued_at, **more):
    return {"iss": "https://id.test", "aud": "plainboard", "sub": "someone", "iat": issued_at, "exp": issued_at + 300, **more}


@pytest.mark.parametrize(("ahead", "accepted"), [(30, True), (300, False)])
async def test_a_provider_clock_a_little_ahead_is_tolerated(signer, ahead, accepted):
    import time

    import httpx

    from plainboard.services import oidc_provider

    oidc_provider.clear_cache()
    sign, jwks = signer
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=jwks("k1")))
    token = sign(**_claims(int(time.time()) + ahead))
    async with httpx.AsyncClient(transport=transport) as client:
        if accepted:
            assert (await oidc_provider.verified_claims(client, _config(), {"jwks_uri": "https://id.test/jwks"}, token))["sub"] == "someone"
        else:
            with pytest.raises(oidc_provider.InvalidCredentials):
                await oidc_provider.verified_claims(client, _config(), {"jwks_uri": "https://id.test/jwks"}, token)


async def test_keys_are_cached_and_fetched_again_for_an_unknown_key_id(signer):
    import time

    import httpx

    from plainboard.services import oidc_provider

    oidc_provider.clear_cache()
    sign, jwks = signer
    published, fetched = ["k1"], []

    def answer(request):
        fetched.append(request.url.path)
        return httpx.Response(200, json=jwks(*published))

    metadata = {"jwks_uri": "https://id.test/jwks"}
    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        for _ in range(2):
            await oidc_provider.verified_claims(client, _config(), metadata, sign("k1", **_claims(int(time.time()))))
        assert len(fetched) == 1
        published[:] = ["k2"]  # the provider rotated its key
        await oidc_provider.verified_claims(client, _config(), metadata, sign("k2", **_claims(int(time.time()))))
        assert len(fetched) == 2
