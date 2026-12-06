"""Joining a workspace takes an invitation the person accepts (#2097, ADR 0062).

The owner names an address, never an account: the answer is the same whether
the address has one or not, and nobody becomes a member until they open the
link and accept it themselves.
"""
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import access_token_scopes
from app.core.auth import get_jwt_strategy
from app.core.config import get_settings
from app.models.user import User
from app.models.workspace_invitation import WorkspaceInvitation
from app.services import (
    email_service,
    invitation_service,
    workspace_service,
    workspace_status_service,
)
from tests.invitation_helpers import invite, join, token_of

pytestmark = pytest.mark.asyncio

GONE = {"detail": invitation_service.GONE}


async def _account(session: AsyncSession, email: str, name: str | None = None) -> User:
    user = User(
        id=uuid.uuid4(),
        email=email,
        hashed_password="not-used-here",
        is_active=True,
        is_verified=True,
        preferences={"display_name": name} if name else None,
    )
    session.add(user)
    await session.commit()
    return user


async def _headers(user: User) -> dict:
    return {"Authorization": f"Bearer {await get_jwt_strategy().write_token(user)}"}


async def _member_ids(client: AsyncClient, headers: dict, workspace_id) -> set[str]:
    rows = await client.get(f"/api/workspaces/{workspace_id}/members", headers=headers)
    assert rows.status_code == 200, rows.text
    return {row["user_id"] for row in rows.json()}


async def test_a_known_and_an_unknown_address_get_the_same_answer(
    client: AsyncClient, session, auth_headers, test_workspace
):
    known = await _account(session, "known@example.com", "Known Person")

    with_account = await invite(client, auth_headers, test_workspace.id, "known@example.com")
    without_account = await invite(client, auth_headers, test_workspace.id, "nobody@example.com")

    assert with_account.status_code == without_account.status_code == 201
    first, second = with_account.json(), without_account.json()
    assert first.keys() == second.keys() == {
        "id", "email", "role", "created_at", "expires_at", "link"
    }
    # Nothing about the account behind the address.
    assert str(known.id) not in with_account.text
    assert "Known Person" not in with_account.text
    assert first["email"] == "known@example.com"
    assert first["role"] == second["role"] == "editor"
    # Adding someone needs their acceptance: the account is not a member yet.
    assert str(known.id) not in await _member_ids(client, auth_headers, test_workspace.id)


async def test_with_email_on_both_addresses_are_written_to_and_no_link_is_returned(
    client: AsyncClient, session, auth_headers, test_workspace, monkeypatch
):
    monkeypatch.setattr(get_settings(), "email_enabled", True)
    await _account(session, "known@example.com")
    deliver = AsyncMock()
    with patch.object(email_service, "deliver", deliver):
        answers = [
            await invite(client, auth_headers, test_workspace.id, address)
            for address in ("known@example.com", "nobody@example.com")
        ]

    assert [a.status_code for a in answers] == [201, 201]
    assert [a.json()["link"] for a in answers] == [None, None]
    sent = [call.args[0] for call in deliver.await_args_list]
    assert [message.to for message in sent] == ["known@example.com", "nobody@example.com"]
    for message in sent:
        assert "/invitation?token=" in message.text
        # The names the inviter typed stay out of the email.
        assert test_workspace.name not in message.text
        # In the inviter's language (the test account's is Portuguese).
        assert "7 dias" in message.text


async def test_accepting_makes_the_member_with_the_invited_role(
    client: AsyncClient, session, auth_headers, test_workspace
):
    person = await _account(session, "person@example.com")
    sent = await invite(client, auth_headers, test_workspace.id, "Person@Example.com", "viewer")
    token = token_of(sent.json())

    preview = await client.get(f"/api/invitations/{token}")
    assert preview.status_code == 200, preview.text
    assert preview.json()["workspace_name"] == test_workspace.name
    assert preview.json()["email"] == "person@example.com"
    assert preview.json()["role"] == "viewer"

    accepted = await client.post(
        "/api/invitations/accept", json={"token": token}, headers=await _headers(person)
    )
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["id"] == str(test_workspace.id)
    assert accepted.json()["role"] == "viewer"
    member = await workspace_service.get_membership(session, test_workspace.id, person.id)
    assert member is not None and member.role == "viewer"

    # The link is spent.
    again = await client.post(
        "/api/invitations/accept", json={"token": token}, headers=await _headers(person)
    )
    assert (again.status_code, again.json()) == (404, GONE)
    pending = await client.get(
        f"/api/workspaces/{test_workspace.id}/invitations", headers=auth_headers
    )
    assert pending.json() == []


async def test_an_expired_invitation_is_refused(
    client: AsyncClient, session, auth_headers, test_workspace
):
    person = await _account(session, "late@example.com")
    sent = await invite(client, auth_headers, test_workspace.id, "late@example.com")
    token = token_of(sent.json())
    assert datetime.fromisoformat(sent.json()["expires_at"]) - datetime.fromisoformat(
        sent.json()["created_at"]
    ) == timedelta(days=7)
    await session.execute(
        update(WorkspaceInvitation)
        .where(WorkspaceInvitation.id == uuid.UUID(sent.json()["id"]))
        .values(expires_at=datetime.now(timezone.utc) - timedelta(minutes=1))
    )
    await session.commit()

    preview = await client.get(f"/api/invitations/{token}")
    accepted = await client.post(
        "/api/invitations/accept", json={"token": token}, headers=await _headers(person)
    )
    created = await client.post(
        "/api/invitations/accept-new", json={"token": token, "password": "a-long-password-1"}
    )

    for resp in (preview, accepted, created):
        assert (resp.status_code, resp.json()) == (404, GONE)
    assert await workspace_service.get_membership(session, test_workspace.id, person.id) is None


async def test_a_revoked_invitation_does_not_let_anyone_in(
    client: AsyncClient, session, auth_headers, test_workspace
):
    person = await _account(session, "revoked@example.com")
    sent = await invite(client, auth_headers, test_workspace.id, "revoked@example.com")
    token = token_of(sent.json())
    invitation_id = sent.json()["id"]

    revoked = await client.delete(
        f"/api/workspaces/{test_workspace.id}/invitations/{invitation_id}", headers=auth_headers
    )
    assert revoked.status_code == 204
    accepted = await client.post(
        "/api/invitations/accept", json={"token": token}, headers=await _headers(person)
    )

    assert (accepted.status_code, accepted.json()) == (404, GONE)
    assert await workspace_service.get_membership(session, test_workspace.id, person.id) is None
    again = await client.delete(
        f"/api/workspaces/{test_workspace.id}/invitations/{invitation_id}", headers=auth_headers
    )
    assert again.status_code == 404


async def test_only_the_owner_sends_lists_and_revokes(
    client: AsyncClient, session, auth_headers, test_workspace
):
    editor = await _account(session, "editor@example.com")
    await join(client, auth_headers, test_workspace.id, editor.email, "editor", as_user=editor)
    sent = await invite(client, auth_headers, test_workspace.id, "later@example.com")
    editor_headers = await _headers(editor)
    base = f"/api/workspaces/{test_workspace.id}/invitations"

    assert (await invite(client, editor_headers, test_workspace.id, "x@example.com")).status_code == 403
    assert (await client.get(base, headers=editor_headers)).status_code == 403
    assert (
        await client.delete(f"{base}/{sent.json()['id']}", headers=editor_headers)
    ).status_code == 403


async def test_another_account_cannot_accept_it(
    client: AsyncClient, session, auth_headers, test_workspace
):
    await _account(session, "meant@example.com")
    other = await _account(session, "other@example.com")
    token = token_of((await invite(client, auth_headers, test_workspace.id, "meant@example.com")).json())

    resp = await client.post(
        "/api/invitations/accept", json={"token": token}, headers=await _headers(other)
    )

    assert resp.status_code == 403
    assert resp.json()["detail"] == invitation_service.OTHER_ADDRESS
    assert await workspace_service.get_membership(session, test_workspace.id, other.id) is None
    # Still open for the person it was sent to.
    assert (await client.get(f"/api/invitations/{token}")).status_code == 200


async def test_a_new_account_is_created_with_the_password_its_owner_chose(
    client: AsyncClient, session, auth_headers, test_workspace
):
    token = token_of((await invite(client, auth_headers, test_workspace.id, "fresh@example.com")).json())

    created = await client.post(
        "/api/invitations/accept-new",
        json={"token": token, "password": "chosen-by-me-1", "language": "pt-BR"},
    )
    assert created.status_code == 200, created.text
    assert created.json()["access_token"]

    login = await client.post(
        "/api/auth/login",
        data={"username": "fresh@example.com", "password": "chosen-by-me-1"},
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert login.status_code == 200, login.text
    user = await session.scalar(select(User).where(User.email == "fresh@example.com"))
    assert user is not None and user.is_verified
    assert user.preferences["language"] == "pt-BR"
    assert user.preferences["currency_display"] == test_workspace.default_currency
    assert await workspace_service.get_membership(session, test_workspace.id, user.id) is not None


async def test_an_address_with_an_account_is_told_to_sign_in(
    client: AsyncClient, session, auth_headers, test_workspace
):
    person = await _account(session, "has-one@example.com")
    token = token_of((await invite(client, auth_headers, test_workspace.id, "has-one@example.com")).json())

    resp = await client.post(
        "/api/invitations/accept-new", json={"token": token, "password": "a-long-password-1"}
    )

    assert resp.status_code == 409
    assert await workspace_service.get_membership(session, test_workspace.id, person.id) is None


async def test_sending_again_replaces_the_earlier_link(
    client: AsyncClient, session, auth_headers, test_workspace
):
    person = await _account(session, "twice@example.com")
    first = token_of((await invite(client, auth_headers, test_workspace.id, "twice@example.com")).json())
    second = token_of((await invite(client, auth_headers, test_workspace.id, "twice@example.com")).json())

    old = await client.post(
        "/api/invitations/accept", json={"token": first}, headers=await _headers(person)
    )
    assert (old.status_code, old.json()) == (404, GONE)
    pending = await client.get(
        f"/api/workspaces/{test_workspace.id}/invitations", headers=auth_headers
    )
    assert [row["email"] for row in pending.json()] == ["twice@example.com"]
    new = await client.post(
        "/api/invitations/accept", json={"token": second}, headers=await _headers(person)
    )
    assert new.status_code == 200, new.text


async def test_a_revocation_after_the_first_read_is_seen_by_the_locked_read(
    client: AsyncClient, session, auth_headers, test_workspace
):
    """Creating the account commits between the two reads of the link, and a
    committed session keeps the values it loaded: the locked read reloads."""
    token = token_of((await invite(client, auth_headers, test_workspace.id, "late@example.com")).json())
    invitation = await invitation_service.open_invitation(session, token)
    await session.execute(
        update(WorkspaceInvitation)
        .where(WorkspaceInvitation.id == invitation.id)
        .values(revoked_at=datetime.now(timezone.utc))
        .execution_options(synchronize_session=False)
    )

    with pytest.raises(HTTPException) as refused:
        await invitation_service.open_invitation(session, token, lock=True)
    assert refused.value.status_code == 404


async def test_acceptance_locks_the_workspace_before_the_invitation(
    client: AsyncClient, session, auth_headers, test_workspace
):
    """Sending and revoking lock the workspace, then the invitations: an
    acceptance in the other order could deadlock with a resend."""
    person = await _account(session, "order@example.com")
    token = token_of((await invite(client, auth_headers, test_workspace.id, person.email)).json())
    events: list[str] = []
    real_open = invitation_service.open_invitation
    real_require = workspace_status_service.require_not_suspended

    async def tracked_open(s, t, *, lock=False):
        events.append(f"invitation(lock={lock})")
        return await real_open(s, t, lock=lock)

    async def tracked_require(s, ws_id, *, lock=False):
        events.append(f"workspace(lock={lock})")
        return await real_require(s, ws_id, lock=lock)

    with (
        patch.object(invitation_service, "open_invitation", side_effect=tracked_open),
        patch.object(workspace_status_service, "require_not_suspended", side_effect=tracked_require),
    ):
        resp = await client.post(
            "/api/invitations/accept", json={"token": token}, headers=await _headers(person)
        )

    assert resp.status_code == 200, resp.text
    assert events == ["invitation(lock=False)", "workspace(lock=True)", "invitation(lock=True)"]


async def test_a_member_is_not_invited_again(
    client: AsyncClient, auth_headers, test_workspace, test_user
):
    resp = await invite(client, auth_headers, test_workspace.id, test_user.email.upper())
    assert resp.status_code == 409


async def test_an_unknown_token_gets_the_same_answer_as_a_spent_one(client: AsyncClient):
    resp = await client.get("/api/invitations/not-a-real-token")
    assert (resp.status_code, resp.json()) == (404, GONE)


async def test_the_token_is_never_stored(client: AsyncClient, session, auth_headers, test_workspace):
    token = token_of((await invite(client, auth_headers, test_workspace.id, "hash@example.com")).json())
    stored = await session.scalar(select(WorkspaceInvitation.token_hash))
    assert stored == invitation_service.hash_token(token) != token


@pytest.mark.parametrize(
    "method,path",
    [
        ("POST", "/api/workspaces/{id}/invitations"),
        ("GET", "/api/workspaces/{id}/invitations"),
        ("DELETE", "/api/workspaces/{id}/invitations/{id}"),
        ("GET", "/api/invitations/token"),
        ("POST", "/api/invitations/accept"),
        ("POST", "/api/invitations/accept-new"),
    ],
)
async def test_access_tokens_never_reach_invitations(method, path):
    """Membership stays a signed-in session's business (ADR 0012)."""
    assert access_token_scopes.required_scope(method, path.replace("{id}", str(uuid.uuid4()))) is None
