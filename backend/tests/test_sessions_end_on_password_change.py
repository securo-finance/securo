"""A new password ends the sessions issued under the old one (#2096, ADR 0063).

A session token used to stay valid until it expired, so whoever held one kept
access for up to a day after the owner reset or changed the password.
"""

import re
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import Depends
from fastapi_users.jwt import generate_jwt
from fastapi_users.db import SQLAlchemyUserDatabase
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import users_me
from app.core.auth import SESSION_TOKEN_HEADER, fastapi_users, get_jwt_strategy
from app.core.config import get_settings
from app.main import app
from app.models.user import User
from app.services import email_service
from tests.conftest import TestSessionLocal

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


async def _reset_elsewhere(user_id) -> None:
    """A reset committing from another request, on its own connection."""
    async with TestSessionLocal() as other:
        await other.execute(
            update(User)
            .where(User.id == user_id)
            .values(password_set_at=datetime.now(timezone.utc) + timedelta(seconds=5))
        )
        await other.commit()


@pytest.mark.asyncio
async def test_a_reset_between_the_session_check_and_the_lock_refuses_the_edit(
    client: AsyncClient, session: AsyncSession, test_user: User
):
    """The session was valid when the account loaded; the row it then locks
    says a reset ended it, so the old session changes nothing."""
    old_session = await _sign_in(client, "testpass123")
    loads_the_account = fastapi_users.current_user(active=True)

    async def reset_after_the_check(user: User = Depends(loads_the_account)) -> User:
        await _reset_elsewhere(user.id)
        return user

    app.dependency_overrides[users_me.current_user] = reset_after_the_check
    try:
        response = await client.patch(
            "/api/users/me", json={"preferences": {"language": "de"}}, headers=old_session
        )
    finally:
        del app.dependency_overrides[users_me.current_user]

    assert response.status_code == 401, response.text
    await session.refresh(test_user)
    assert (test_user.preferences or {}).get("language") == "pt-BR"


@pytest.mark.asyncio
async def test_a_reset_after_the_change_commits_ends_the_handed_session(
    client: AsyncClient, test_user: User, monkeypatch
):
    """The handed session carries the stamp this change wrote. A reset that
    commits before the row is read back must still end it."""
    this_device = await _sign_in(client, "testpass123")

    async def update_then_reset(self, user, update_dict):
        for key, value in update_dict.items():
            setattr(user, key, value)
        self.session.add(user)
        await self.session.commit()
        await _reset_elsewhere(user.id)
        await self.session.refresh(user)
        return user

    monkeypatch.setattr(SQLAlchemyUserDatabase, "update", update_then_reset)
    response = await client.patch(
        "/api/users/me", json={"password": "brandnewpass1"}, headers=this_device
    )
    monkeypatch.undo()
    assert response.status_code == 200, response.text

    handed = {"Authorization": f"Bearer {response.headers[SESSION_TOKEN_HEADER]}"}
    assert (await client.get("/api/users/me", headers=handed)).status_code == 401


@pytest.mark.asyncio
async def test_a_password_and_currency_change_holds_the_row_until_the_password_is_written(
    client: AsyncClient, test_user: User, monkeypatch
):
    """With no rate stored for today, switching the display currency fetches
    one. Storing it must not commit the request's transaction early: that
    would release the row lock before the password is written, and a reset
    committing in the gap would be overwritten (ADR 0063)."""
    this_device = await _sign_in(client, "testpass123")
    hashes_at_commit: list[str] = []
    real_commit = AsyncSession.commit

    async def stored_hash() -> str:
        async with TestSessionLocal() as reader:
            stored = await reader.execute(
                select(User.hashed_password).where(User.id == test_user.id)
            )
            return stored.scalar_one()

    async def commit_and_look(self):
        await real_commit(self)
        hashes_at_commit.append(await stored_hash())

    # Read after signing in, which may rehash the stored password.
    old_hash = await stored_hash()

    # USD is the base and always has a rate; EUR has none stored for today.
    prefs = {**(test_user.preferences or {}), "currency_display": "EUR"}
    monkeypatch.setattr(AsyncSession, "commit", commit_and_look)
    response = await client.patch(
        "/api/users/me",
        json={"password": "brandnewpass1", "preferences": prefs},
        headers=this_device,
    )
    monkeypatch.undo()

    assert response.status_code == 200, response.text
    assert hashes_at_commit, "the change was never committed"
    # Every commit the request made already carries the new password.
    assert old_hash not in hashes_at_commit
