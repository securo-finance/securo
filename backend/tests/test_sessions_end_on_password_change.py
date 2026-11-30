"""A new password ends the sessions issued under the old one (#2096, ADR 0063).

A session token used to stay valid until it expired, so whoever held one kept
access for up to a day after the owner reset or changed the password.
"""

import re

import pytest
from fastapi_users.jwt import generate_jwt
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import SESSION_TOKEN_HEADER, get_jwt_strategy
from app.core.config import get_settings
from app.models.user import User
from app.services import email_service

TOKEN_IN_LINK = re.compile(r"reset-password\?token=([A-Za-z0-9._~-]+)")
FORM = {"Content-Type": "application/x-www-form-urlencoded"}


@pytest.fixture
def sent_emails(monkeypatch):
    """Email on, with the relay replaced by a list."""
    settings = get_settings()
    previous = (settings.email_enabled, settings.frontend_url, settings.smtp_host, settings.email_from)
    settings.email_enabled = True
    settings.frontend_url = "https://app.example.com"
    settings.smtp_host = "smtp.example.com"
    settings.email_from = "Securo <no-reply@example.com>"
    sent: list[email_service.Email] = []

    async def _fake_send(message, _settings=None):
        sent.append(message)

    monkeypatch.setattr(email_service, "send_email", _fake_send)
    yield sent
    (settings.email_enabled, settings.frontend_url, settings.smtp_host, settings.email_from) = previous


async def _sign_in(client: AsyncClient, password: str) -> dict:
    response = await client.post(
        "/api/auth/login",
        data={"username": "test@example.com", "password": password},
        headers=FORM,
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


async def _reset_by_link(client: AsyncClient, sent: list, password: str) -> None:
    response = await client.post("/api/auth/forgot-password", json={"email": "test@example.com"})
    assert response.status_code == 202
    match = TOKEN_IN_LINK.search(sent[-1].text)
    assert match, "the sent message has no reset-password link"
    response = await client.post(
        "/api/auth/reset-password", json={"token": match.group(1), "password": password}
    )
    assert response.status_code == 200, response.text


@pytest.mark.asyncio
async def test_a_reset_ends_the_sessions_issued_before_it(
    client: AsyncClient, test_user: User, sent_emails
):
    old_session = await _sign_in(client, "testpass123")
    assert (await client.get("/api/users/me", headers=old_session)).status_code == 200

    await _reset_by_link(client, sent_emails, "brandnewpass1")

    assert (await client.get("/api/users/me", headers=old_session)).status_code == 401
    assert (await client.get("/api/accounts", headers=old_session)).status_code == 401


@pytest.mark.asyncio
async def test_a_session_with_the_new_password_works_after_a_reset(
    client: AsyncClient, test_user: User, sent_emails
):
    await _sign_in(client, "testpass123")
    await _reset_by_link(client, sent_emails, "brandnewpass1")

    new_session = await _sign_in(client, "brandnewpass1")
    response = await client.get("/api/users/me", headers=new_session)
    assert response.status_code == 200
    assert response.json()["email"] == "test@example.com"


@pytest.mark.asyncio
async def test_a_change_from_the_account_screen_ends_other_sessions(
    client: AsyncClient, test_user: User
):
    other_device = await _sign_in(client, "testpass123")
    this_device = await _sign_in(client, "testpass123")

    response = await client.patch(
        "/api/users/me", json={"password": "brandnewpass1"}, headers=this_device
    )
    assert response.status_code == 200, response.text

    assert (await client.get("/api/users/me", headers=other_device)).status_code == 401
    assert (await client.get("/api/users/me", headers=this_device)).status_code == 401
    # The person who changed it is handed a session under the new password.
    handed = {"Authorization": f"Bearer {response.headers[SESSION_TOKEN_HEADER]}"}
    assert (await client.get("/api/users/me", headers=handed)).status_code == 200


@pytest.mark.asyncio
async def test_a_profile_edit_without_a_password_keeps_the_session(
    client: AsyncClient, test_user: User
):
    session_headers = await _sign_in(client, "testpass123")
    response = await client.patch(
        "/api/users/me", json={"preferences": {"language": "en"}}, headers=session_headers
    )
    assert response.status_code == 200, response.text
    assert SESSION_TOKEN_HEADER not in response.headers
    assert (await client.get("/api/users/me", headers=session_headers)).status_code == 200


@pytest.mark.asyncio
async def test_a_token_from_before_the_rule_is_refused(client: AsyncClient, test_user: User):
    """A token without the password claim cannot say which password it was issued under."""
    strategy = get_jwt_strategy()
    legacy = generate_jwt(
        {"sub": str(test_user.id), "aud": strategy.token_audience},
        strategy.encode_key,
        strategy.lifetime_seconds,
    )
    response = await client.get("/api/users/me", headers={"Authorization": f"Bearer {legacy}"})
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_an_account_that_never_set_a_password_keeps_its_session(
    client: AsyncClient, session: AsyncSession, test_user: User
):
    """An account signed in through the identity provider has no password stamp."""
    test_user.password_set_at = None
    await session.commit()
    token = await get_jwt_strategy().write_token(test_user)
    response = await client.get("/api/users/me", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200
