"""The operator suspends an account across the workspaces it created (#1970, ADR 0060).

The account still signs in, reads and exports; nothing writes into the
workspaces it created, by request, by MCP or by a scheduled job. A workspace it
was invited into is not touched, and the administrator's suspension of one
workspace and the operator's never lift each other.
"""
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from httpx import AsyncClient
from pydantic import SecretStr
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.admin_access_log import AdminAccessLog
from app.models.recurring_transaction import RecurringTransaction
from app.models.transaction import Transaction
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from app.services import recurring_transaction_service, user_removal_service, workspace_service
from app.services.workspace_status_service import SUSPENDED_DETAIL, hold_active, is_suspended

TOKEN = "operator-secret-token"
REASON = "The contract is on hold"


@pytest.fixture
def operator(monkeypatch):
    monkeypatch.setattr(get_settings(), "managed_instance", True)
    monkeypatch.setattr(get_settings(), "operator_token", SecretStr(TOKEN))
    return {"Authorization": f"Bearer {TOKEN}"}


def _url(user_id) -> str:
    return f"/api/operator/accounts/{user_id}/suspension"


async def _suspend(client: AsyncClient, headers, user_id, reason=REASON):
    return await client.put(_url(user_id), headers=headers, json={"reason": reason})


async def _lift(client: AsyncClient, headers, user_id, reason=REASON):
    return await client.request("DELETE", _url(user_id), headers=headers, json={"reason": reason})


def _category():
    return {"name": f"c-{uuid.uuid4().hex[:8]}", "type": "expense"}


async def _write(client: AsyncClient, auth_headers, workspace_id):
    return await client.post(
        "/api/categories", headers={**auth_headers, "X-Workspace-Id": str(workspace_id)}, json=_category()
    )


async def _owned(session: AsyncSession, creator: User, **extra) -> Workspace:
    workspace = Workspace(name=f"w-{uuid.uuid4().hex[:6]}", created_by_user_id=creator.id, **extra)
    session.add(workspace)
    await session.flush()
    session.add(WorkspaceMember(workspace_id=workspace.id, user_id=creator.id, role="owner"))
    await session.commit()
    return workspace


async def _invited(session: AsyncSession, test_user: User) -> Workspace:
    """A workspace someone else created, where the account is an editor."""
    other = User(email="other-owner@example.com", hashed_password="x", is_active=True, is_verified=True)
    session.add(other)
    await session.flush()
    workspace = await _owned(session, other)
    session.add(WorkspaceMember(workspace_id=workspace.id, user_id=test_user.id, role="editor"))
    await session.commit()
    return workspace


# --- the switch and the token ----------------------------------------------


async def test_the_routes_do_not_exist_off_a_managed_instance(monkeypatch, client, test_user):
    monkeypatch.setattr(get_settings(), "operator_token", SecretStr(TOKEN))
    headers = {"Authorization": f"Bearer {TOKEN}"}
    assert (await _suspend(client, headers, test_user.id)).status_code == 404
    assert (await _lift(client, headers, test_user.id)).status_code == 404


async def test_without_an_operator_token_the_routes_do_not_exist(monkeypatch, client, test_user):
    monkeypatch.setattr(get_settings(), "managed_instance", True)
    assert (await _suspend(client, {"Authorization": "Bearer anything"}, test_user.id)).status_code == 404


async def test_a_superuser_and_the_account_itself_are_refused(
    operator, client, test_user, admin_auth_headers, auth_headers
):
    for headers in (admin_auth_headers, auth_headers):
        assert (await _suspend(client, headers, test_user.id)).status_code == 403
        assert (await _lift(client, headers, test_user.id)).status_code == 403


async def test_a_reason_is_required_and_an_unknown_account_is_not_found(operator, client, test_user):
    assert (await _suspend(client, operator, test_user.id, reason="")).status_code == 422
    missing = await client.put(_url(test_user.id), headers=operator, json={})
    assert missing.status_code == 422
    assert (await _suspend(client, operator, uuid.uuid4())).status_code == 404


# --- what follows the account ----------------------------------------------


async def test_every_workspace_it_created_follows_and_an_invited_one_does_not(
    operator, client, session, test_user, test_workspace, auth_headers
):
    archived = await _owned(session, test_user, is_archived=True)
    second = await _owned(session, test_user)
    invited = await _invited(session, test_user)

    resp = await _suspend(client, operator, test_user.id)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["suspended_at"] is not None
    assert set(body["workspaces"]) == {str(test_workspace.id), str(archived.id), str(second.id)}

    for workspace in (test_workspace, second):
        refused = await _write(client, auth_headers, workspace.id)
        assert refused.status_code == 403
        assert refused.json()["detail"] == SUSPENDED_DETAIL
    assert await is_suspended(session, archived.id)
    assert (await _write(client, auth_headers, invited.id)).status_code == 201

    listed = {w["id"]: w["status"] for w in (await client.get("/api/workspaces", headers=auth_headers)).json()}
    assert listed[str(test_workspace.id)] == "suspended"
    assert listed[str(invited.id)] == "active"

    lifted = await _lift(client, operator, test_user.id)
    assert lifted.status_code == 200
    assert lifted.json()["suspended_at"] is None
    assert (await _write(client, auth_headers, test_workspace.id)).status_code == 201
    assert not await is_suspended(session, archived.id)


async def test_reading_and_exporting_still_work(operator, client, test_user, auth_headers, test_account):
    await _suspend(client, operator, test_user.id)
    for path in ("/api/users/me", "/api/transactions", "/api/accounts", "/api/categories"):
        resp = await client.get(path, headers=auth_headers)
        assert resp.status_code == 200, f"{path}: {resp.text}"
    export = await client.get("/api/export/backup", headers=auth_headers)
    assert export.status_code == 200
    assert export.content[:2] == b"PK"


async def test_a_workspace_created_meanwhile_is_born_suspended(
    operator, client, session, test_user, auth_headers
):
    await _suspend(client, operator, test_user.id)
    created = await client.post(
        "/api/workspaces", headers=auth_headers, json={"name": "New", "kind": "personal", "self_membership": True}
    )
    assert created.status_code == 201, created.text
    assert created.json()["status"] == "suspended"
    assert (await _write(client, auth_headers, created.json()["id"])).status_code == 403

    lifted = await _lift(client, operator, test_user.id)
    assert created.json()["id"] in lifted.json()["workspaces"]
    assert (await _write(client, auth_headers, created.json()["id"])).status_code == 201


async def test_the_first_personal_workspace_reads_the_suspension_from_the_database(
    session, test_user
):
    """The caller's User object may predate the suspension; the stored value wins."""
    stamp = datetime.now(timezone.utc)
    other = User(email="fresh@example.com", hashed_password="x", is_active=True, is_verified=True)
    session.add(other)
    await session.commit()
    # Suspend behind the loaded object's back, as a concurrent operator would.
    await session.execute(
        update(User)
        .where(User.id == other.id)
        .values(suspended_at=stamp)
        .execution_options(synchronize_session=False)
    )
    assert other.suspended_at is None

    workspace = await workspace_service.create_personal_workspace_for_user(session, other)
    assert workspace.account_suspended_at is not None


async def test_removing_the_account_lifts_the_mark_on_a_workspace_another_owner_keeps(
    operator, client, session, test_user
):
    kept = await _owned(session, test_user)
    other = User(email="co-owner@example.com", hashed_password="x", is_active=True, is_verified=True)
    session.add(other)
    await session.flush()
    session.add(WorkspaceMember(workspace_id=kept.id, user_id=other.id, role="owner"))
    await session.commit()
    await _suspend(client, operator, test_user.id)

    user = await session.get(User, test_user.id)
    await user_removal_service.remove_user(session, user)

    survivor = await session.scalar(
        select(Workspace).where(Workspace.id == kept.id).execution_options(populate_existing=True)
    )
    assert survivor is not None
    assert survivor.account_suspended_at is None
    assert not await is_suspended(session, kept.id)


async def test_the_two_suspensions_do_not_lift_each_other(
    operator, client, session, test_user, test_workspace, auth_headers, admin_auth_headers
):
    async def admin(status):
        resp = await client.patch(
            f"/api/admin/workspaces/{test_workspace.id}/status",
            headers=admin_auth_headers,
            json={"status": status, "reason": REASON},
        )
        assert resp.status_code == 200, resp.text

    # The operator lifts its own; the administrator's stays.
    await admin("suspended")
    await _suspend(client, operator, test_user.id)
    await _lift(client, operator, test_user.id)
    assert (await _write(client, auth_headers, test_workspace.id)).status_code == 403

    # The administrator lifts theirs; the operator's stays.
    await _suspend(client, operator, test_user.id)
    await admin("active")
    assert (await _write(client, auth_headers, test_workspace.id)).status_code == 403

    await _lift(client, operator, test_user.id)
    assert (await _write(client, auth_headers, test_workspace.id)).status_code == 201


# --- the record --------------------------------------------------------------


async def test_each_change_is_recorded_once_and_the_account_reads_it(
    operator, client, session, test_user, test_workspace, auth_headers, viewer_auth_headers
):
    await _suspend(client, operator, test_user.id)
    await _suspend(client, operator, test_user.id)
    await _lift(client, operator, test_user.id, reason="The contract resumed")

    entries = list(
        await session.scalars(
            select(AdminAccessLog)
            .where(AdminAccessLog.target_user_id == test_user.id)
            .order_by(AdminAccessLog.created_at)
        )
    )
    assert [(e.action, e.reason, e.actor_email) for e in entries] == [
        ("account.suspension", REASON, "operator"),
        ("account.suspension", "The contract resumed", "operator"),
    ]
    assert entries[0].changes["suspended"] == {"from": False, "to": True}
    assert str(test_workspace.id) in entries[0].changes["workspaces"]

    mine = (await client.get("/api/access-log/mine", headers=auth_headers)).json()
    assert [i["reason"] for i in mine["items"] if i["action"] == "account.suspension"] == [
        "The contract resumed",
        REASON,
    ]
    # A viewer of the workspace answers for nothing in it, and reads nothing.
    theirs = (await client.get("/api/access-log/mine", headers=viewer_auth_headers)).json()
    assert not [i for i in theirs["items"] if i["action"] == "account.suspension"]


async def test_the_lookup_says_since_when(operator, client, test_user):
    await _suspend(client, operator, test_user.id)
    found = await client.get("/api/operator/accounts", headers=operator, params={"user_id": str(test_user.id)})
    assert found.status_code == 200
    assert found.json()["suspended_at"] is not None


# --- MCP and the scheduled jobs ----------------------------------------------


async def test_an_external_agent_cannot_apply(operator, client, session, test_user, test_workspace):
    from mcp_server.auth import CallContext, ToolAccessDenied
    from mcp_server.registry import call_tool
    import mcp_server.tools.proposals  # noqa: F401

    user_id, workspace_id = test_user.id, test_workspace.id
    await _suspend(client, operator, user_id)
    # A tool call opens its own session; drop what this one already loaded.
    session.expire_all()
    ctx = CallContext(user_id=user_id, workspace_id=workspace_id, external=True)
    with pytest.raises(ToolAccessDenied, match="suspended"):
        await call_tool(session, ctx, "propose_categorize", {"apply": True})
    assert ctx.can_write is False


@pytest.mark.parametrize("suspend,calls", [(True, 0), (False, 1)])
async def test_the_recurring_job(
    operator, client, session, test_user, test_workspace, test_account, suspend, calls
):
    session.add(
        RecurringTransaction(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            account_id=test_account.id,
            description="Rent",
            amount=Decimal("10.00"),
            currency=test_account.currency,
            type="debit",
            frequency="yearly",
            start_date=date.today() - timedelta(days=1),
            next_occurrence=date.today() - timedelta(days=1),
            auto_generate=True,
            is_active=True,
        )
    )
    await session.commit()
    if suspend:
        await _suspend(client, operator, test_user.id)
    assert await recurring_transaction_service.generate_pending(session, test_user.id) == calls
    count = await session.scalar(
        select(func.count()).select_from(Transaction).where(Transaction.description == "Rent")
    )
    assert count == calls


async def test_a_job_holding_its_workspaces_leaves_the_suspended_ones_out(
    operator, client, session, test_user, test_workspace
):
    invited = await _invited(session, test_user)
    await _suspend(client, operator, test_user.id)
    assert await hold_active(session, [test_workspace.id, invited.id]) == {invited.id}
