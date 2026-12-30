"""Single sign-on from a native app: the browser returns to the app with a
one-time code, and the app trades it for a session (ADR 0108)."""

import base64
import hashlib
import json
from urllib.parse import parse_qs, urlparse

import httpx
import jwt
import pytest
from fastapi import HTTPException
from httpx import AsyncClient
from pydantic import SecretStr

from app.api import oidc_auth
from app.core.config import get_settings
from app.services import oidc_app_service
from tests.test_oidc_auth import _id_token_claims, _rsa_signer, _serve_jwks

# The provider fixture replaces it.
_real_decode_id_token = oidc_auth._decode_id_token

APP_URI = "com.usesecuro.securoapp://oidc"
VERIFIER = "v" * 43
ISSUER = "https://id.example.com"


def _challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


class FakeRedis:
    def __init__(self):
        self.store = {}
        self.ttl = {}

    async def set(self, key, value, ex=None):
        self.store[key] = value
        self.ttl[key] = ex

    async def get(self, key):
        return self.store.get(key)

    async def getdel(self, key):
        return self.store.pop(key, None)

    async def delete(self, key):
        self.store.pop(key, None)


@pytest.fixture
def oidc(monkeypatch):
    settings = get_settings()
    for name, value in {
        "oidc_enabled": True,
        "oidc_provider_name": "Pocket ID",
        "oidc_discovery_url": f"{ISSUER}/.well-known/openid-configuration",
        "oidc_client_id": "securo",
        "oidc_client_secret": SecretStr("secret"),
        "oidc_app_redirect_uris": APP_URI,
        "frontend_url": "http://test",
    }.items():
        monkeypatch.setattr(settings, name, value)
    return settings


@pytest.fixture
def provider(monkeypatch, oidc):
    """A provider that signs in user@example.com, and the Redis behind it."""
    redis = FakeRedis()

    async def get_redis():
        return redis

    async def discover():
        return {"issuer": ISSUER, "authorization_endpoint": f"{ISSUER}/authorize"}

    async def exchange(discovery, code, code_verifier):
        return {"id_token": "id-token", "access_token": "provider-token"}

    async def decode(discovery, id_token, nonce, access_token=""):
        return {"sub": "user-sub", "email": "user@example.com", "email_verified": True}

    async def userinfo(discovery, access_token):
        return {}

    monkeypatch.setattr(oidc_auth, "get_redis", get_redis)
    monkeypatch.setattr(oidc_app_service, "get_redis", get_redis)
    monkeypatch.setattr(oidc_auth, "_discover", discover)
    monkeypatch.setattr(oidc_auth, "_exchange_code", exchange)
    monkeypatch.setattr(oidc_auth, "_decode_id_token", decode)
    monkeypatch.setattr(oidc_auth, "_fetch_userinfo", userinfo)
    return redis


async def _start(client: AsyncClient, **params) -> httpx.Response:
    query = {"app_redirect_uri": APP_URI, "app_code_challenge": _challenge(VERIFIER), **params}
    return await client.get(
        "/api/auth/oidc/login",
        params={k: v for k, v in query.items() if v is not None},
        follow_redirects=False,
    )


async def _return(client: AsyncClient, started: httpx.Response, **params) -> str:
    """Come back from the provider; answers where the browser is sent."""
    state = parse_qs(urlparse(started.headers["location"]).query)["state"][0]
    response = await client.get(
        "/api/auth/oidc/callback",
        params={"state": state, **(params or {"code": "abc"})},
        follow_redirects=False,
    )
    assert response.status_code == 307, response.text
    return response.headers["location"]


async def _app_code(client: AsyncClient) -> str:
    location = await _return(client, await _start(client))
    return parse_qs(urlparse(location).query)["code"][0]


async def _redeem(client: AsyncClient, code: str, verifier: str = VERIFIER) -> httpx.Response:
    return await client.post(
        "/api/auth/oidc/app-token", json={"code": code, "code_verifier": verifier}
    )


@pytest.mark.asyncio
async def test_app_signs_in_with_a_code_and_never_sees_the_token_in_the_address(
    client: AsyncClient, clean_db, provider
):
    location = await _return(client, await _start(client))

    assert location.startswith(f"{APP_URI}?code=")
    assert "token" not in location
    code = parse_qs(urlparse(location).query)["code"][0]
    assert provider.ttl[f"oidc_app_code:{code}"] == oidc_app_service.APP_CODE_TTL

    response = await _redeem(client, code)
    assert response.status_code == 200
    assert response.json()["token_type"] == "bearer"
    token = response.json()["access_token"]
    me = await client.get("/api/users/me", headers={"Authorization": f"Bearer {token}"})
    assert me.status_code == 200
    assert me.json()["email"] == "user@example.com"


@pytest.mark.asyncio
async def test_app_signs_in_where_local_sign_in_is_off(
    client: AsyncClient, clean_db, provider, oidc, monkeypatch
):
    monkeypatch.setattr(oidc, "local_auth_enabled", False)

    assert (await _redeem(client, await _app_code(client))).status_code == 200


@pytest.mark.asyncio
async def test_code_works_once(client: AsyncClient, clean_db, provider):
    code = await _app_code(client)

    assert (await _redeem(client, code)).status_code == 200
    assert (await _redeem(client, code)).status_code == 400


@pytest.mark.asyncio
async def test_code_is_refused_without_the_verifier_that_started_it(
    client: AsyncClient, clean_db, provider
):
    code = await _app_code(client)

    assert (await _redeem(client, code, "w" * 43)).status_code == 400
    # The wrong guess spent it: whoever holds a copied code gets one try.
    assert (await _redeem(client, code)).status_code == 400


@pytest.mark.asyncio
async def test_unknown_or_expired_code_is_refused(client: AsyncClient, clean_db, provider):
    code = await _app_code(client)
    provider.store.clear()

    assert (await _redeem(client, code)).status_code == 400


@pytest.mark.asyncio
async def test_code_is_refused_once_the_account_is_inactive(
    client: AsyncClient, session, test_user, provider
):
    test_user.oidc_issuer = ISSUER
    test_user.oidc_subject = "user-sub"
    session.add(test_user)
    await session.commit()
    code = await _app_code(client)
    test_user.is_active = False
    session.add(test_user)
    await session.commit()

    assert (await _redeem(client, code)).status_code == 400


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "params",
    [
        {"app_redirect_uri": "com.other.app://oidc"},
        {"app_redirect_uri": f"{APP_URI}/more"},
        {"app_redirect_uri": ""},
        {"app_redirect_uri": None},
        {"app_code_challenge": None},
        {"app_code_challenge": "short"},
        {"app_code_challenge": "é" * 43},
    ],
)
async def test_login_refuses_a_bad_app_request(client: AsyncClient, clean_db, provider, params):
    response = await _start(client, **params)

    assert response.status_code == 400
    assert provider.store == {}


@pytest.mark.asyncio
async def test_empty_setting_refuses_every_app_and_config_says_so(
    client: AsyncClient, clean_db, provider, oidc, monkeypatch
):
    config = (await client.get("/api/auth/oidc/config")).json()
    assert config["app_redirect_uris"] == [APP_URI]

    monkeypatch.setattr(oidc, "oidc_app_redirect_uris", " , ")
    assert (await client.get("/api/auth/oidc/config")).json()["app_redirect_uris"] == []
    assert (await _start(client)).status_code == 400


@pytest.mark.asyncio
async def test_config_lists_no_app_address_when_oidc_is_off(client: AsyncClient, clean_db):
    assert (await client.get("/api/auth/oidc/config")).json()["app_redirect_uris"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer, told",
    [
        ("access_denied", "access_denied"),
        ("user_cancelled_login", "access_denied"),
        ("server_error", "server_error"),
        ("temporarily_unavailable", "server_error"),
        ("invalid_scope", "server_error"),
    ],
)
async def test_the_app_can_tell_a_cancelled_sign_in_from_a_provider_failure(
    client: AsyncClient, clean_db, provider, answer, told
):
    location = await _return(
        client, await _start(client), error=answer, error_description="internal detail"
    )

    assert location == f"{APP_URI}?error={told}"


@pytest.mark.asyncio
async def test_a_refused_account_returns_to_the_app_with_the_reason(
    client: AsyncClient, clean_db, provider, oidc, monkeypatch
):
    monkeypatch.setattr(oidc, "oidc_auto_register", False)
    location = await _return(client, await _start(client))

    query = parse_qs(urlparse(location).query)
    assert query["error"] == ["access_denied"]
    assert query["error_description"] == ["No local account is linked to this OIDC identity"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        httpx.ConnectError("refused by id.internal"),
        HTTPException(status_code=500, detail="internal"),
        # A maintenance page answered with 200.
        json.JSONDecodeError("Expecting value", "<html>", 0),
    ],
)
async def test_a_provider_failure_returns_to_the_app_without_internals(
    client: AsyncClient, clean_db, provider, monkeypatch, failure
):
    started = await _start(client)

    async def fail(*args):
        raise failure

    monkeypatch.setattr(oidc_auth, "_exchange_code", fail)

    assert await _return(client, started) == f"{APP_URI}?error=server_error"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "broken, reason",
    [
        ("missing", "OIDC provider did not return an id_token"),
        ("malformed", "Invalid OIDC id_token"),
        ("signature", "Invalid OIDC id_token"),
        ("unknown key", "OIDC signing key not found"),
        ("key algorithm", "Invalid OIDC id_token"),
        ("access token hash", "Invalid OIDC id_token"),
        ("nonce", "Invalid OIDC nonce"),
        ("subject", "OIDC provider did not return a subject claim"),
        ("userinfo", "OIDC userinfo subject does not match id_token subject"),
    ],
)
async def test_a_missing_or_invalid_id_token_is_a_provider_failure(
    client: AsyncClient, clean_db, provider, monkeypatch, broken, reason
):
    """The app hears that the provider failed; the web keeps its 400 and reason."""
    from_app = await _start(client)
    from_web = await client.get("/api/auth/oidc/login", follow_redirects=False)
    private, public = _rsa_signer()
    if broken == "signature":
        private, _ = _rsa_signer()
    if broken == "unknown key":
        public["kid"] = "another"
    if broken == "key algorithm":
        public["alg"] = "HS256"
    discovery = _serve_jwks(monkeypatch, {"keys": [public]})

    async def discover():
        return discovery

    async def userinfo(*args):
        return {"sub": "someone-else"} if broken == "userinfo" else {}

    monkeypatch.setattr(oidc_auth, "_discover", discover)
    monkeypatch.setattr(oidc_auth, "_decode_id_token", _real_decode_id_token)
    monkeypatch.setattr(oidc_auth, "_fetch_userinfo", userinfo)

    async def come_back(started: httpx.Response) -> httpx.Response:
        query = parse_qs(urlparse(started.headers["location"]).query)
        claims = _id_token_claims("securo", nonce=query["nonce"][0])
        if broken == "access token hash":
            claims["at_hash"] = "of-another"
        if broken == "nonce":
            claims["nonce"] = "of-another"
        if broken == "subject":
            del claims["sub"]
        answer = {"access_token": "provider-token"}
        if broken == "malformed":
            answer["id_token"] = "not-a-jwt"
        elif broken != "missing":
            answer["id_token"] = jwt.encode(
                claims, private, algorithm="RS256", headers={"kid": "test-key"}
            )

        async def exchange(*args):
            return answer

        monkeypatch.setattr(oidc_auth, "_exchange_code", exchange)
        return await client.get(
            "/api/auth/oidc/callback",
            params={"state": query["state"][0], "code": "abc"},
            follow_redirects=False,
        )

    response = await come_back(from_app)
    assert response.headers["location"] == f"{APP_URI}?error=server_error"
    response = await come_back(from_web)
    assert (response.status_code, response.json()) == (400, {"detail": reason})


@pytest.mark.asyncio
async def test_code_exchange_has_an_attempt_limit(
    client: AsyncClient, clean_db, provider, _mock_redis
):
    code = await _app_code(client)
    # What the limiter counts before each request.
    _mock_redis.pipeline().execute.side_effect = [[0, prior, 1, True] for prior in range(6)]

    for _ in range(5):
        assert (await _redeem(client, "guess")).status_code == 400
    # Even the right code is refused now.
    assert (await _redeem(client, code)).status_code == 429


@pytest.mark.asyncio
async def test_a_code_that_cannot_be_kept_returns_to_the_app(
    client: AsyncClient, clean_db, provider, monkeypatch
):
    started = await _start(client)

    async def fail(*args):
        raise ConnectionError("redis.internal:6379")

    monkeypatch.setattr(oidc_app_service, "issue_code", fail)

    assert await _return(client, started) == f"{APP_URI}?error=server_error"


@pytest.mark.asyncio
async def test_web_sign_in_still_raises_an_unexpected_failure(
    client: AsyncClient, clean_db, provider, monkeypatch
):
    started = await client.get("/api/auth/oidc/login", follow_redirects=False)

    async def fail(*args):
        raise json.JSONDecodeError("Expecting value", "<html>", 0)

    monkeypatch.setattr(oidc_auth, "_exchange_code", fail)

    with pytest.raises(json.JSONDecodeError):
        await _return(client, started)


@pytest.mark.asyncio
async def test_web_sign_in_is_unchanged(client: AsyncClient, clean_db, provider):
    started = await client.get("/api/auth/oidc/login", follow_redirects=False)
    [state] = provider.store.values()
    assert set(json.loads(state)) == {"nonce", "code_verifier"}

    location = await _return(client, started)
    assert location.startswith("http://test/auth/oidc/callback#access_token=")
    assert provider.store == {}


@pytest.mark.asyncio
async def test_web_sign_in_without_a_code_is_still_refused(
    client: AsyncClient, clean_db, provider
):
    started = await client.get("/api/auth/oidc/login", follow_redirects=False)
    state = parse_qs(urlparse(started.headers["location"]).query)["state"][0]

    response = await client.get(
        "/api/auth/oidc/callback", params={"state": state, "error": "access_denied"}
    )
    assert response.status_code == 422
