from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from webauthn.helpers import base64url_to_bytes

from app.models.passkey import UserPasskey
from app.models.user import User


class _RedisStore:
    def __init__(self):
        self.store = {}
        self.get = AsyncMock(side_effect=self._get)
        self.getdel = AsyncMock(side_effect=self._getdel)
        self.set = AsyncMock(side_effect=self._set)
        self.delete = AsyncMock(side_effect=self._delete)
        pipe = MagicMock()
        pipe.zremrangebyscore = MagicMock(return_value=pipe)
        pipe.zcard = MagicMock(return_value=pipe)
        pipe.zadd = MagicMock(return_value=pipe)
        pipe.expire = MagicMock(return_value=pipe)
        pipe.execute = AsyncMock(return_value=[0, 0, True, True])
        self.pipeline = lambda: pipe

    async def _get(self, key):
        return self.store.get(key)

    async def _getdel(self, key):
        return self.store.pop(key, None)

    async def _set(self, key, value, ex=None):
        self.store[key] = value

    async def _delete(self, key):
        self.store.pop(key, None)


BROWSER_ORIGIN = "https://securo.test"


@pytest.fixture(autouse=True)
def _browser_origin(client: AsyncClient):
    """Passkey ceremonies are bound to the origin the browser is on."""
    client.headers["origin"] = BROWSER_ORIGIN
    yield
    client.headers.pop("origin", None)


@pytest.fixture(autouse=True)
def _passkey_redis_store(_mock_redis):
    redis = _RedisStore()

    async def _fake():
        return redis

    with patch("app.core.redis.get_redis", _fake), \
         patch("app.core.rate_limit.get_redis", _fake), \
         patch("app.services.session_service.get_redis", _fake), \
         patch("app.api.two_factor.get_redis", _fake), \
         patch("app.api.passkeys.get_redis", _fake):
        yield redis


async def test_register_options_requires_auth(client: AsyncClient):
    response = await client.post("/api/auth/passkeys/register/options", json={"name": "YubiKey"})

    assert response.status_code == 401


async def test_register_and_list_passkey(
    client: AsyncClient,
    auth_headers: dict,
    session: AsyncSession,
    test_user,
):
    options_response = await client.post(
        "/api/auth/passkeys/register/options",
        json={"name": "YubiKey"},
        headers=auth_headers,
    )
    assert options_response.status_code == 200
    options_data = options_response.json()
    assert options_data["challenge_id"]
    assert options_data["options"]["rp"]["name"] == "Securo"
    assert options_data["options"]["user"]["name"] == test_user.email

    verification = SimpleNamespace(
        credential_id=b"credential-1",
        credential_public_key=b"public-key-1",
        sign_count=7,
        aaguid="test-aaguid",
        fmt="none",
        credential_type="public-key",
    )
    with patch("app.api.passkeys.verify_registration_response", return_value=verification):
        verify_response = await client.post(
            "/api/auth/passkeys/register/verify",
            json={
                "challenge_id": options_data["challenge_id"],
                "name": "YubiKey",
                "credential": {
                    "id": "credential-1",
                    "rawId": "Y3JlZGVudGlhbC0x",
                    "response": {
                        "attestationObject": "YXR0ZXN0YXRpb24",
                        "clientDataJSON": "Y2xpZW50LWRhdGE",
                    },
                    "type": "public-key",
                    "clientExtensionResults": {},
                    "transports": ["usb", "nfc"],
                },
            },
            headers=auth_headers,
        )

    assert verify_response.status_code == 200
    created = verify_response.json()
    assert created["name"] == "YubiKey"
    assert "credential_id" not in created

    list_response = await client.get("/api/auth/passkeys", headers=auth_headers)
    assert list_response.status_code == 200
    assert [item["name"] for item in list_response.json()] == ["YubiKey"]

    result = await session.execute(select(UserPasskey).where(UserPasskey.user_id == test_user.id))
    passkey = result.scalar_one()
    assert passkey.public_key == "cHVibGljLWtleS0x"
    assert passkey.sign_count == 7
    assert passkey.transports == ["usb", "nfc"]


async def test_authenticate_passkey_returns_jwt_and_bypasses_2fa(
    client: AsyncClient,
    session: AsyncSession,
    test_user_with_2fa,
):
    passkey = UserPasskey(
        user_id=test_user_with_2fa.id,
        credential_id="Y3JlZGVudGlhbC0y",
        public_key="cHVibGljLWtleS0y",
        sign_count=3,
        name="Platform passkey",
    )
    session.add(passkey)
    await session.commit()
    await session.refresh(passkey)

    email_options_response = await client.post(
        "/api/auth/passkeys/authenticate/options",
        json={"email": test_user_with_2fa.email.upper()},
    )
    assert email_options_response.status_code == 200
    email_options = email_options_response.json()["options"]
    assert [c["id"] for c in email_options["allowCredentials"]] == [passkey.credential_id]
    challenge_id = email_options_response.json()["challenge_id"]

    verification = SimpleNamespace(
        credential_id=b"credential-2",
        new_sign_count=8,
    )
    with patch("app.api.passkeys.verify_authentication_response", return_value=verification):
        verify_response = await client.post(
            "/api/auth/passkeys/authenticate/verify",
            json={
                "challenge_id": challenge_id,
                "credential": {
                    "id": "credential-2",
                    "rawId": "Y3JlZGVudGlhbC0y",
                    "response": {
                        "authenticatorData": "YXV0aC1kYXRh",
                        "clientDataJSON": "Y2xpZW50LWRhdGE",
                        "signature": "c2lnbmF0dXJl",
                        "userHandle": None,
                    },
                    "type": "public-key",
                    "clientExtensionResults": {},
                },
            },
        )

    assert verify_response.status_code == 200
    data = verify_response.json()
    assert "access_token" in data
    assert data["token_type"] == "bearer"
    assert "requires_2fa" not in data

    await session.refresh(passkey)
    assert passkey.sign_count == 8
    assert isinstance(passkey.last_used_at, datetime)


async def _authenticate_with_stored_passkey(client: AsyncClient, passkey: UserPasskey):
    options_response = await client.post("/api/auth/passkeys/authenticate/options", json={})
    challenge_id = options_response.json()["challenge_id"]
    verification = SimpleNamespace(
        credential_id=base64url_to_bytes(passkey.credential_id),
        new_sign_count=1,
    )
    with patch(
        "app.api.passkeys.verify_authentication_response", return_value=verification
    ) as verify_mock:
        verify_response = await client.post(
            "/api/auth/passkeys/authenticate/verify",
            json={
                "challenge_id": challenge_id,
                "credential": {
                    "id": passkey.credential_id,
                    "rawId": passkey.credential_id,
                    "response": {
                        "authenticatorData": "YXV0aC1kYXRh",
                        "clientDataJSON": "Y2xpZW50LWRhdGE",
                        "signature": "c2lnbmF0dXJl",
                        "userHandle": None,
                    },
                    "type": "public-key",
                    "clientExtensionResults": {},
                },
            },
        )
    assert verify_response.status_code == 200
    return verify_mock


async def test_backed_up_passkey_skips_sign_count_check(
    client: AsyncClient,
    session: AsyncSession,
    test_user,
):
    # Synced passkeys (1Password, iCloud Keychain) report a stale counter when
    # used from another device; the stored counter must not be enforced.
    passkey = UserPasskey(
        user_id=test_user.id,
        credential_id="YmFja2VkLXVwLWtleQ",
        public_key="YmFja2VkLXVwLXB1YmxpYw",
        sign_count=42,
        name="1Password passkey",
        backed_up=True,
    )
    session.add(passkey)
    await session.commit()
    await session.refresh(passkey)

    verify_mock = await _authenticate_with_stored_passkey(client, passkey)
    assert verify_mock.call_args.kwargs["credential_current_sign_count"] == 0


async def test_device_bound_passkey_enforces_sign_count(
    client: AsyncClient,
    session: AsyncSession,
    test_user,
):
    passkey = UserPasskey(
        user_id=test_user.id,
        credential_id="ZGV2aWNlLWJvdW5kLWtleQ",
        public_key="ZGV2aWNlLWJvdW5kLXB1YmxpYw",
        sign_count=42,
        name="Security key",
        backed_up=False,
    )
    session.add(passkey)
    await session.commit()
    await session.refresh(passkey)

    verify_mock = await _authenticate_with_stored_passkey(client, passkey)
    assert verify_mock.call_args.kwargs["credential_current_sign_count"] == 42


async def test_password_login_with_passkey_but_no_2fa_returns_token(
    client: AsyncClient,
    session: AsyncSession,
    test_user,
):
    # A registered passkey is a passwordless alternative, not an implicit
    # second factor: without 2FA enabled, email + password must sign in.
    session.add(
        UserPasskey(
            user_id=test_user.id,
            credential_id="cGFzc3dvcmQtbWZhLWtleQ",
            public_key="cHVibGljLWtleQ",
            sign_count=1,
            name="Security key",
        )
    )
    await session.commit()

    response = await client.post(
        "/api/auth/login",
        data={"username": test_user.email, "password": "testpass123"},
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )

    assert response.status_code == 200
    data = response.json()
    assert "access_token" in data
    assert data["token_type"] == "bearer"
    assert "requires_2fa" not in data


async def test_password_login_with_2fa_and_passkey_offers_both_methods(
    client: AsyncClient,
    session: AsyncSession,
    test_user_with_2fa,
):
    session.add(
        UserPasskey(
            user_id=test_user_with_2fa.id,
            credential_id="MmZhLXBhc3NrZXk",
            public_key="cHVibGljLWtleQ",
            sign_count=1,
            name="Security key",
        )
    )
    await session.commit()

    response = await client.post(
        "/api/auth/login",
        data={"username": test_user_with_2fa.email, "password": "testpass123"},
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )

    assert response.status_code == 200
    data = response.json()
    assert data["requires_2fa"] is True
    assert data["temp_token"]
    assert data["available_methods"] == ["totp", "passkey"]
    assert "access_token" not in data


async def test_passkey_second_factor_returns_jwt_for_same_user_passkey(
    client: AsyncClient,
    session: AsyncSession,
    test_user_with_2fa,
):
    passkey = UserPasskey(
        user_id=test_user_with_2fa.id,
        credential_id="c2FtZS11c2VyLWtleQ",
        public_key="c2FtZS11c2VyLXB1YmxpYw",
        sign_count=2,
        name="Security key",
    )
    session.add(passkey)
    await session.commit()
    await session.refresh(passkey)

    login_response = await client.post(
        "/api/auth/login",
        data={"username": test_user_with_2fa.email, "password": "testpass123"},
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    temp_token = login_response.json()["temp_token"]

    options_response = await client.post("/api/auth/passkeys/2fa/options", json={"temp_token": temp_token})
    assert options_response.status_code == 200
    options_data = options_response.json()
    assert options_data["options"]["allowCredentials"][0]["id"] == passkey.credential_id

    verification = SimpleNamespace(credential_id=b"same-user-key", new_sign_count=9)
    with patch("app.api.passkeys.verify_authentication_response", return_value=verification):
        verify_response = await client.post(
            "/api/auth/passkeys/2fa/verify",
            json={
                "temp_token": temp_token,
                "challenge_id": options_data["challenge_id"],
                "credential": {
                    "id": "same-user-key",
                    "rawId": "c2FtZS11c2VyLWtleQ",
                    "response": {
                        "authenticatorData": "YXV0aC1kYXRh",
                        "clientDataJSON": "Y2xpZW50LWRhdGE",
                        "signature": "c2lnbmF0dXJl",
                        "userHandle": None,
                    },
                    "type": "public-key",
                    "clientExtensionResults": {},
                },
            },
        )

    assert verify_response.status_code == 200
    data = verify_response.json()
    assert "access_token" in data
    assert data["token_type"] == "bearer"

    await session.refresh(passkey)
    assert passkey.sign_count == 9
    assert isinstance(passkey.last_used_at, datetime)


async def test_passkey_second_factor_rejects_other_users_passkey(
    client: AsyncClient,
    session: AsyncSession,
    test_user,
    test_user_with_2fa,
):
    own_passkey = UserPasskey(
        user_id=test_user_with_2fa.id,
        credential_id="b3duZXItbWZhLWtleQ",
        public_key="b3duZXItcHVibGlj",
        sign_count=1,
        name="Own key",
    )
    other_passkey = UserPasskey(
        user_id=test_user.id,
        credential_id="b3RoZXItbWZhLWtleQ",
        public_key="b3RoZXItcHVibGlj",
        sign_count=1,
        name="Other key",
    )
    session.add_all([own_passkey, other_passkey])
    await session.commit()

    login_response = await client.post(
        "/api/auth/login",
        data={"username": test_user_with_2fa.email, "password": "testpass123"},
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    temp_token = login_response.json()["temp_token"]

    options_response = await client.post("/api/auth/passkeys/2fa/options", json={"temp_token": temp_token})
    assert options_response.status_code == 200

    with patch("app.api.passkeys.verify_authentication_response") as verify_mock:
        verify_response = await client.post(
            "/api/auth/passkeys/2fa/verify",
            json={
                "temp_token": temp_token,
                "challenge_id": options_response.json()["challenge_id"],
                "credential": {
                    "id": "other-mfa-key",
                    "rawId": "b3RoZXItbWZhLWtleQ",
                    "response": {
                        "authenticatorData": "YXV0aC1kYXRh",
                        "clientDataJSON": "Y2xpZW50LWRhdGE",
                        "signature": "c2lnbmF0dXJl",
                        "userHandle": None,
                    },
                    "type": "public-key",
                    "clientExtensionResults": {},
                },
            },
        )

    assert verify_response.status_code == 401
    verify_mock.assert_not_called()


async def test_authenticate_email_bound_challenge_rejects_other_users_passkey(
    client: AsyncClient,
    session: AsyncSession,
    test_user,
    test_user_with_2fa,
):
    expected_passkey = UserPasskey(
        user_id=test_user_with_2fa.id,
        credential_id="ZXhwZWN0ZWQ",
        public_key="cHVibGljLWtleS1leHBlY3RlZA",
        sign_count=1,
        name="Expected key",
    )
    other_passkey = UserPasskey(
        user_id=test_user.id,
        credential_id="b3RoZXIta2V5",
        public_key="cHVibGljLWtleS1vdGhlcg",
        sign_count=1,
        name="Other key",
    )
    session.add_all([expected_passkey, other_passkey])
    await session.commit()

    options_response = await client.post(
        "/api/auth/passkeys/authenticate/options",
        json={"email": test_user_with_2fa.email},
    )
    assert options_response.status_code == 200

    with patch("app.api.passkeys.verify_authentication_response") as verify_mock:
        verify_response = await client.post(
            "/api/auth/passkeys/authenticate/verify",
            json={
                "challenge_id": options_response.json()["challenge_id"],
                "credential": {
                    "id": "other-key",
                    "rawId": "b3RoZXIta2V5",
                    "response": {
                        "authenticatorData": "YXV0aC1kYXRh",
                        "clientDataJSON": "Y2xpZW50LWRhdGE",
                        "signature": "c2lnbmF0dXJl",
                        "userHandle": None,
                    },
                    "type": "public-key",
                    "clientExtensionResults": {},
                },
            },
        )

    assert verify_response.status_code == 401
    verify_mock.assert_not_called()


async def test_authenticate_email_bound_challenge_rejects_unknown_email(
    client: AsyncClient,
    session: AsyncSession,
    test_user,
):
    passkey = UserPasskey(
        user_id=test_user.id,
        credential_id="b3duZXIta2V5",
        public_key="cHVibGljLWtleS1vd25lcg",
        sign_count=1,
        name="Owner key",
    )
    session.add(passkey)
    await session.commit()

    options_response = await client.post(
        "/api/auth/passkeys/authenticate/options",
        json={"email": "missing@example.com"},
    )
    assert options_response.status_code == 200

    with patch("app.api.passkeys.verify_authentication_response") as verify_mock:
        verify_response = await client.post(
            "/api/auth/passkeys/authenticate/verify",
            json={
                "challenge_id": options_response.json()["challenge_id"],
                "credential": {
                    "id": "owner-key",
                    "rawId": "b3duZXIta2V5",
                    "response": {
                        "authenticatorData": "YXV0aC1kYXRh",
                        "clientDataJSON": "Y2xpZW50LWRhdGE",
                        "signature": "c2lnbmF0dXJl",
                        "userHandle": None,
                    },
                    "type": "public-key",
                    "clientExtensionResults": {},
                },
            },
        )

    assert verify_response.status_code == 401
    verify_mock.assert_not_called()


@pytest.mark.parametrize(
    ("asked", "expected_key"),
    [("pair@example.com", "exact"), ("Pair@example.com", "other")],
)
async def test_authenticate_options_resolve_an_address_shared_by_two_accounts(
    client: AsyncClient,
    session: AsyncSession,
    clean_db,
    asked: str,
    expected_key: str,
):
    """One address naming two accounts offers the passkeys of the row written
    in the exact spelling that was asked for, and never answers 500 (#568)."""
    import uuid as _uuid

    # The exact row carries the higher id, so an ordering by id alone would
    # offer the other account's passkey: only the spelling can decide.
    exact = User(
        id=_uuid.UUID(int=2),
        email="pair@example.com",
        hashed_password="synthetic-unused",
        is_active=True,
        is_verified=True,
    )
    other = User(
        id=_uuid.UUID(int=1),
        email="Pair@example.com",
        hashed_password="synthetic-unused",
        is_active=True,
        is_verified=True,
    )
    session.add_all([exact, other])
    await session.commit()
    exact_key = UserPasskey(
        user_id=exact.id,
        credential_id="ZXhhY3Qta2V5",
        public_key="cHVibGljLWtleS1leGFjdA",
        sign_count=0,
        name="Exact key",
    )
    other_key = UserPasskey(
        user_id=other.id,
        credential_id="b3RoZXIta2V5",
        public_key="cHVibGljLWtleS1vdGhlcg",
        sign_count=0,
        name="Other key",
    )
    session.add_all([exact_key, other_key])
    await session.commit()

    response = await client.post(
        "/api/auth/passkeys/authenticate/options",
        json={"email": asked},
    )

    assert response.status_code == 200, response.text
    allow = response.json()["options"]["allowCredentials"]
    wanted = exact_key if expected_key == "exact" else other_key
    assert [credential["id"] for credential in allow] == [wanted.credential_id]


async def test_delete_passkey_is_owner_scoped(
    client: AsyncClient,
    auth_headers: dict,
    session: AsyncSession,
    test_user,
    test_user_with_2fa,
):
    own_passkey = UserPasskey(
        user_id=test_user.id,
        credential_id="b3du",
        public_key="cHVi",
        name="Own key",
    )
    other_passkey = UserPasskey(
        user_id=test_user_with_2fa.id,
        credential_id="b3RoZXI",
        public_key="cHVi",
        name="Other key",
    )
    session.add_all([own_passkey, other_passkey])
    await session.commit()
    await session.refresh(own_passkey)
    await session.refresh(other_passkey)

    forbidden = await client.delete(f"/api/auth/passkeys/{other_passkey.id}", headers=auth_headers)
    assert forbidden.status_code == 404

    deleted = await client.delete(f"/api/auth/passkeys/{own_passkey.id}", headers=auth_headers)
    assert deleted.status_code == 204

    remaining = await session.execute(select(UserPasskey).order_by(UserPasskey.name))
    assert [item.name for item in remaining.scalars().all()] == ["Other key"]


async def test_register_verify_deletes_challenge_after_failure(
    client: AsyncClient,
    auth_headers: dict,
    _passkey_redis_store,
):
    options_response = await client.post(
        "/api/auth/passkeys/register/options",
        json={"name": "Key"},
        headers=auth_headers,
    )
    challenge_id = options_response.json()["challenge_id"]

    with patch("app.api.passkeys.verify_registration_response", side_effect=ValueError("bad")):
        response = await client.post(
            "/api/auth/passkeys/register/verify",
            json={
                "challenge_id": challenge_id,
                "name": "Key",
                "credential": {
                    "id": "bad",
                    "rawId": "YmFk",
                    "response": {"attestationObject": "bad", "clientDataJSON": "bad"},
                    "type": "public-key",
                    "clientExtensionResults": {},
                },
            },
            headers=auth_headers,
        )

    assert response.status_code == 400
    _passkey_redis_store.getdel.assert_called_once()
    _passkey_redis_store.delete.assert_not_called()
    assert _passkey_redis_store.store == {}


async def test_passkey_registration_forbidden_when_local_auth_disabled(
    client: AsyncClient,
    auth_headers: dict,
    oidc_only_settings,
):
    options_response = await client.post(
        "/api/auth/passkeys/register/options",
        json={"name": "Key"},
        headers=auth_headers,
    )
    assert options_response.status_code == 403
    assert options_response.json()["detail"] == "LOCAL_AUTH_DISABLED"

    verify_response = await client.post(
        "/api/auth/passkeys/register/verify",
        json={"challenge_id": "missing", "name": "Key", "credential": {}},
        headers=auth_headers,
    )
    assert verify_response.status_code == 403
    assert verify_response.json()["detail"] == "LOCAL_AUTH_DISABLED"


async def test_delete_passkey_allowed_when_local_auth_disabled(
    client: AsyncClient,
    auth_headers: dict,
    session: AsyncSession,
    test_user,
    oidc_only_settings,
):
    passkey = UserPasskey(
        user_id=test_user.id,
        credential_id="cleanup-credential",
        public_key="cleanup-public-key",
        sign_count=0,
        name="Cleanup key",
    )
    session.add(passkey)
    await session.commit()
    await session.refresh(passkey)

    response = await client.delete(f"/api/auth/passkeys/{passkey.id}", headers=auth_headers)

    assert response.status_code == 204
    result = await session.execute(select(UserPasskey).where(UserPasskey.id == passkey.id))
    assert result.scalar_one_or_none() is None


async def test_passkey_login_forbidden_when_local_auth_disabled(client: AsyncClient, oidc_only_settings):
    options_response = await client.post(
        "/api/auth/passkeys/authenticate/options",
        json={"email": "test@example.com"},
    )
    assert options_response.status_code == 403
    assert options_response.json()["detail"] == "LOCAL_AUTH_DISABLED"

    verify_response = await client.post(
        "/api/auth/passkeys/authenticate/verify",
        json={"challenge_id": "missing", "credential": {}},
    )
    assert verify_response.status_code == 403
    assert verify_response.json()["detail"] == "LOCAL_AUTH_DISABLED"


async def test_passkey_second_factor_forbidden_when_local_auth_disabled(client: AsyncClient, oidc_only_settings):
    options_response = await client.post(
        "/api/auth/passkeys/2fa/options",
        json={"temp_token": "missing"},
    )
    assert options_response.status_code == 403
    assert options_response.json()["detail"] == "LOCAL_AUTH_DISABLED"

    verify_response = await client.post(
        "/api/auth/passkeys/2fa/verify",
        json={"temp_token": "missing", "challenge_id": "missing", "credential": {}},
    )
    assert verify_response.status_code == 403
    assert verify_response.json()["detail"] == "LOCAL_AUTH_DISABLED"


# --- Relying-party resolution -------------------------------------------------
# The RP ID must match the domain the browser is on, or the browser refuses the
# credential with a SecurityError. See issues #403 and #410.


async def _register_options(client: AsyncClient, auth_headers: dict, origin: str):
    return await client.post(
        "/api/auth/passkeys/register/options",
        json={"name": "YubiKey"},
        headers={**auth_headers, "origin": origin},
    )


async def test_register_options_derive_rp_id_from_request_origin(
    client: AsyncClient,
    auth_headers: dict,
):
    response = await _register_options(client, auth_headers, "https://money.example.com")

    assert response.status_code == 200
    assert response.json()["options"]["rp"]["id"] == "money.example.com"


async def test_register_options_allow_http_localhost(client: AsyncClient, auth_headers: dict):
    response = await _register_options(client, auth_headers, "http://localhost:3000")

    assert response.status_code == 200
    assert response.json()["options"]["rp"]["id"] == "localhost"


async def test_register_options_reject_ip_origin(client: AsyncClient, auth_headers: dict):
    response = await _register_options(client, auth_headers, "http://192.168.4.10:3000")

    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "passkey_origin_ip"


async def test_register_options_reject_loopback_ip_origin(client: AsyncClient, auth_headers: dict):
    # A secure context, but 127.0.0.1 is still an IP and can never be an RP ID.
    response = await _register_options(client, auth_headers, "http://127.0.0.1:3000")

    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "passkey_origin_ip"


async def test_register_options_reject_insecure_origin(client: AsyncClient, auth_headers: dict):
    response = await _register_options(client, auth_headers, "http://securo.example.com")

    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "passkey_origin_insecure"


async def test_register_options_use_configured_rp_id_for_subdomain(
    client: AsyncClient,
    auth_headers: dict,
):
    settings = SimpleNamespace(webauthn_rp_id="example.com", webauthn_origin="", webauthn_rp_name="Securo")
    with patch("app.core.webauthn.get_settings", return_value=settings):
        response = await _register_options(client, auth_headers, "https://money.example.com")

    assert response.status_code == 200
    assert response.json()["options"]["rp"]["id"] == "example.com"


async def test_register_options_reject_origin_outside_configured_rp_id(
    client: AsyncClient,
    auth_headers: dict,
):
    settings = SimpleNamespace(webauthn_rp_id="example.com", webauthn_origin="", webauthn_rp_name="Securo")
    with patch("app.core.webauthn.get_settings", return_value=settings):
        response = await _register_options(client, auth_headers, "https://not-example.com")

    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "passkey_origin_mismatch"


async def test_register_options_fall_back_to_forwarded_host(client: AsyncClient, auth_headers: dict):
    client.headers.pop("origin")
    response = await client.post(
        "/api/auth/passkeys/register/options",
        json={"name": "YubiKey"},
        headers={
            **auth_headers,
            "x-forwarded-host": "money.example.com",
            "x-forwarded-proto": "https",
        },
    )

    assert response.status_code == 200
    assert response.json()["options"]["rp"]["id"] == "money.example.com"


async def test_authenticate_options_derive_rp_id_from_request_origin(client: AsyncClient):
    response = await client.post(
        "/api/auth/passkeys/authenticate/options",
        json={},
        headers={"origin": "https://money.example.com"},
    )

    assert response.status_code == 200
    assert response.json()["options"]["rpId"] == "money.example.com"


async def test_register_verify_uses_the_origin_the_challenge_was_issued_for(
    client: AsyncClient,
    auth_headers: dict,
):
    options_response = await _register_options(client, auth_headers, "https://money.example.com")
    challenge_id = options_response.json()["challenge_id"]

    verification = SimpleNamespace(
        credential_id=b"credential-1",
        credential_public_key=b"public-key-1",
        sign_count=1,
        aaguid="test-aaguid",
        fmt="none",
        credential_type="public-key",
    )
    with patch("app.api.passkeys.verify_registration_response", return_value=verification) as verify_mock:
        response = await client.post(
            "/api/auth/passkeys/register/verify",
            json={
                "challenge_id": challenge_id,
                "name": "YubiKey",
                "credential": {
                    "id": "credential-1",
                    "rawId": "Y3JlZGVudGlhbC0x",
                    "response": {"attestationObject": "YXR0", "clientDataJSON": "Y2xp"},
                    "type": "public-key",
                    "clientExtensionResults": {},
                },
            },
            headers=auth_headers,
        )

    assert response.status_code == 200
    kwargs = verify_mock.call_args.kwargs
    assert kwargs["expected_rp_id"] == "money.example.com"
    assert kwargs["expected_origin"] == "https://money.example.com"
