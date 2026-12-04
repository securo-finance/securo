"""Someone who joins a managed instance through an invitation is a guest.

On a managed instance workspaces come with the account the operator opens
(ADR 0051). An account created by accepting an invitation gets none of its
own, and no room to create one, while a self-hosted instance keeps giving it
the Personal workspace every account starts with. Document reading, which
needs an LLM connection of one's own, is not offered there either (ADR 0064).
"""
import pytest
from httpx import AsyncClient
from sqlalchemy import func, select

from app.core.auth import get_jwt_strategy
from app.core.config import get_settings
from app.models.user import User
from app.models.user_quota import UserQuota
from app.models.workspace import Workspace
from app.services import workspace_service
from tests.invitation_helpers import invite, token_of

pytestmark = pytest.mark.asyncio


@pytest.fixture
def managed(monkeypatch):
    monkeypatch.setattr(get_settings(), "managed_instance", True)


async def _accept_new(client: AsyncClient, auth_headers, workspace_id, email: str):
    token = token_of((await invite(client, auth_headers, workspace_id, email, role="viewer")).json())
    created = await client.post(
        "/api/invitations/accept-new", json={"token": token, "password": "a-long-password-1"}
    )
    assert created.status_code == 200, created.text
    return created


async def _owned(session, user_id) -> int:
    return await session.scalar(
        select(func.count()).select_from(Workspace).where(Workspace.created_by_user_id == user_id)
    )


async def test_self_hosted_invitee_still_gets_a_personal_workspace(
    client: AsyncClient, session, auth_headers, test_workspace
):
    await _accept_new(client, auth_headers, test_workspace.id, "self-hosted@example.com")

    user = await session.scalar(select(User).where(User.email == "self-hosted@example.com"))
    assert await _owned(session, user.id) == 1
    assert await session.get(UserQuota, user.id) is None


async def test_managed_invitee_gets_no_workspace_of_their_own(
    managed, client: AsyncClient, session, auth_headers, test_workspace
):
    await _accept_new(client, auth_headers, test_workspace.id, "guest@example.com")

    user = await session.scalar(select(User).where(User.email == "guest@example.com"))
    assert await _owned(session, user.id) == 0
    member = await workspace_service.get_membership(session, test_workspace.id, user.id)
    assert member is not None and member.role == "viewer"

    headers = {"Authorization": f"Bearer {await get_jwt_strategy().write_token(user)}"}
    listed = await client.get("/api/workspaces", headers=headers)
    assert [w["id"] for w in listed.json()] == [str(test_workspace.id)]

    for kind in ("personal", "business"):
        resp = await client.post("/api/workspaces", json={"name": "Mine", "kind": kind}, headers=headers)
        assert resp.status_code == 403, resp.text
        assert resp.json()["detail"]["code"] == "quota_exceeded"

    mine = (await client.get("/api/quotas/mine", headers=headers)).json()
    limits = {c["counter"]: c["maximum"] for c in mine["counters"]}
    assert limits == {"max_personal_workspaces": 0, "max_business_workspaces": 0}


async def test_document_reading_is_not_offered_on_a_managed_instance(
    managed, client: AsyncClient, auth_headers
):
    info = await client.get("/api/info")
    assert info.json()["features"]["document_ai"] is False
    resp = await client.get("/api/document-ai/settings", headers=auth_headers)
    assert resp.status_code == 404


async def test_document_reading_stays_offered_when_self_hosted(client: AsyncClient):
    info = await client.get("/api/info")
    assert info.json()["features"]["document_ai"] is True
