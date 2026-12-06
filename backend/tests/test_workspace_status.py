"""Suspending a workspace stops every write and scheduled job, and nothing else."""
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.agents.config import get_agent_settings
from app.agents.models.agent import Agent
from app.agents.models.knowledge import KnowledgeChunk, KnowledgeDoc
from app.agents.providers.base import LLMUnavailableError
from app.agents.services import knowledge_service
from app.agents.tasks.ingest import _do_ingest
from app.api import workspaces as workspaces_api
from app.core.app_clock import app_today
from app.core.auth import UserManager, get_jwt_strategy
from app.core.config import get_settings
from app.models.account import Account
from app.models.admin_access_log import AdminAccessLog
from app.models.asset import Asset
from app.models.asset_value import AssetValue
from app.models.bank_connection import BankConnection
from app.models.document_extraction import DocumentExtraction
from app.models.fx_rate import FxRate
from app.models.group_settlement import GroupSettlement
from app.models.notification import Notification, NotificationDelivery
from app.models.plugin_connection import PluginConnection, PluginConnectionRoutine
from app.models.recurring_transaction import RecurringTransaction
from app.models.transaction import Transaction
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from app.providers.base import AccountData, TransactionData
from app.providers.market_price import LatestClose
from app.schemas.group import GroupCreate, GroupMemberCreate
from app.schemas.group_settlement import GroupSettlementCreate, GroupSettlementUpdate
from app.schemas.transaction import TransactionPaybackInput
from app.services import (
    connection_service,
    document_extraction_service,
    document_reader,
    group_service,
    invitation_service,
    invoice_schedule_service,
    notification_channels,
    notification_service,
    quota_service,
    recurring_transaction_service,
    settlement_service,
    workspace_service,
    workspace_status_service,
)
from app.services import document_ai_settings_service as ai_settings
from app.services.asset_service import refresh_all_market_prices
from app.services.invoice_schedule_service import due_schedule_ids
from app.services.workspace_status_service import SUSPENDED_DETAIL, in_active_workspace, is_suspended
from app.tasks import asset_tasks, notification_tasks, plugin_tasks, sync_tasks
from tests.test_document_ai import (
    STATEMENT_ANSWER,
    STATEMENT_LINES,
    FakeProvider,
    MemoryStorage,
    text_pdf,
    text_scan_text_pdf,
    turn_on,
)


@pytest.fixture
async def suspended(session, test_workspace):
    test_workspace.status = "suspended"
    await session.commit()
    return test_workspace


REASON = "Support asked for a pause while the books are audited"


async def _set(client, headers, workspace_id, status, **extra):
    return await client.patch(
        f"/api/admin/workspaces/{workspace_id}/status",
        headers=headers,
        json={"status": status, "reason": REASON, **extra},
    )


def _category():
    return {"name": f"c-{uuid.uuid4().hex[:8]}", "type": "expense"}


# --- transitions -----------------------------------------------------------


async def test_a_workspace_starts_active(client, auth_headers, test_workspace):
    resp = await client.get("/api/workspaces/current", headers=auth_headers)
    assert resp.json()["status"] == "active"


async def test_suspend_then_reactivate(
    client, auth_headers, admin_auth_headers, test_workspace, test_categories
):
    resp = await _set(client, admin_auth_headers, test_workspace.id, "suspended")
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "suspended"
    assert resp.json()["status_changed_at"] is not None

    refused = await client.post("/api/categories", headers=auth_headers, json=_category())
    assert refused.status_code == 403
    assert refused.json()["detail"] == SUSPENDED_DETAIL

    resp = await _set(client, admin_auth_headers, test_workspace.id, "active")
    assert resp.json()["status"] == "active"
    allowed = await client.post("/api/categories", headers=auth_headers, json=_category())
    assert allowed.status_code == 201, allowed.text


async def test_setting_the_same_status_keeps_its_date(client, admin_auth_headers, test_workspace):
    first = await _set(client, admin_auth_headers, test_workspace.id, "suspended")
    again = await _set(client, admin_auth_headers, test_workspace.id, "suspended")
    # SQLite gives the date back without its offset.
    dates = [r.json()["status_changed_at"].rstrip("Z") for r in (first, again)]
    assert dates[0] == dates[1]


async def test_a_status_change_needs_a_reason(client, session, admin_auth_headers, test_workspace):
    """ADR 0042: the reason is part of the request, not an optional note."""
    for body in ({"status": "suspended"}, {"status": "suspended", "reason": "  "}):
        resp = await client.patch(
            f"/api/admin/workspaces/{test_workspace.id}/status",
            headers=admin_auth_headers,
            json=body,
        )
        assert resp.status_code == 422, resp.text
    workspace = await session.get(Workspace, test_workspace.id)
    await session.refresh(workspace)
    assert workspace.status == "active"
    assert await session.scalar(select(func.count()).select_from(AdminAccessLog)) == 0


async def test_the_change_is_recorded_and_the_owner_reads_it(
    client, session, admin_auth_headers, auth_headers, viewer_auth_headers, test_workspace
):
    resp = await _set(client, admin_auth_headers, test_workspace.id, "suspended")
    assert resp.status_code == 200, resp.text

    entry = await session.scalar(
        select(AdminAccessLog).where(AdminAccessLog.action == "workspace.status")
    )
    assert entry is not None
    assert entry.actor_email == "admin@example.com"
    assert entry.target_user_id is None
    assert entry.target_email is None
    assert entry.target_workspace_id == test_workspace.id
    assert entry.target_workspace_name == test_workspace.name
    assert entry.reason == REASON
    assert entry.changes == {"status": {"from": "active", "to": "suspended"}}
    assert entry.ip is not None

    mine = await client.get("/api/access-log/mine", headers=auth_headers)
    assert mine.status_code == 200, mine.text
    items = mine.json()["items"]
    assert [item["target_workspace_name"] for item in items] == [test_workspace.name]
    assert items[0]["reason"] == REASON
    assert items[0]["target_email"] is None
    assert items[0]["changes"] == {"status": {"from": "active", "to": "suspended"}}

    # A member who is not an owner runs the workspace day to day but does not
    # answer for it, so the record of a suspension is not theirs to read.
    member = await client.get("/api/access-log/mine", headers=viewer_auth_headers)
    assert member.status_code == 200, member.text
    assert member.json()["total"] == 0


async def test_asking_for_the_status_it_has_leaves_no_record(
    client, session, admin_auth_headers, test_workspace
):
    assert (await _set(client, admin_auth_headers, test_workspace.id, "suspended")).status_code == 200
    assert (await _set(client, admin_auth_headers, test_workspace.id, "suspended")).status_code == 200
    count = await session.scalar(select(func.count()).select_from(AdminAccessLog))
    assert count == 1


async def test_an_unknown_status_is_refused(client, admin_auth_headers, test_workspace):
    assert (await _set(client, admin_auth_headers, test_workspace.id, "paused")).status_code == 422


async def test_an_unknown_or_archived_workspace_is_not_found(
    client, session, admin_auth_headers, test_workspace
):
    assert (await _set(client, admin_auth_headers, uuid.uuid4(), "suspended")).status_code == 404
    test_workspace.is_archived = True
    await session.commit()
    resp = await _set(client, admin_auth_headers, test_workspace.id, "suspended")
    assert resp.status_code == 404


async def test_only_an_administrator_changes_the_status(client, auth_headers, suspended):
    assert (await _set(client, auth_headers, suspended.id, "active")).status_code == 403
    resp = await client.get("/api/admin/workspaces", headers=auth_headers)
    assert resp.status_code == 403


async def test_the_owner_cannot_lift_it_through_the_workspace_route(
    client, session, auth_headers, suspended
):
    await client.patch(
        f"/api/workspaces/{suspended.id}", headers=auth_headers, json={"status": "active"}
    )
    assert await is_suspended(session, suspended.id)


async def test_the_list_finds_by_name_and_by_owner(
    client, admin_auth_headers, test_workspace, test_user, session
):
    # Matched by "100%_none" if the % and _ were read as wildcards.
    session.add(Workspace(id=uuid.uuid4(), name="100XAnone"))
    await session.commit()
    for term in (test_workspace.name, test_user.email):
        resp = await client.get(
            "/api/admin/workspaces", params={"search": term}, headers=admin_auth_headers
        )
        assert resp.status_code == 200, resp.text
        found = [w for w in resp.json()["items"] if w["id"] == str(test_workspace.id)]
        assert found and found[0]["owners"] == [test_user.email]
        assert found[0]["status"] == "active"
    none = await client.get(
        "/api/admin/workspaces", params={"search": "100%_none"}, headers=admin_auth_headers
    )
    assert none.json() == {"items": [], "total": 0}


async def test_the_list_names_and_finds_a_managed_workspace_by_its_manager(
    client, session, admin_auth_headers, test_workspace, test_user
):
    """A managed workspace may have no owner member: its manager answers for it (#676)."""
    manager = User(
        id=uuid.uuid4(), email="manager@example.com", hashed_password="x", is_active=True, is_verified=True
    )
    session.add(manager)
    await session.flush()
    managed = Workspace(
        id=uuid.uuid4(), name="Managed home", kind="personal", managed_by_user_id=manager.id
    )
    session.add(managed)
    session.add(WorkspaceMember(workspace_id=test_workspace.id, user_id=manager.id, role="viewer"))
    await session.commit()

    for term in (manager.email, "manager@", managed.name):
        resp = await client.get(
            "/api/admin/workspaces", params={"search": term}, headers=admin_auth_headers
        )
        assert resp.status_code == 200, resp.text
        found = [w for w in resp.json()["items"] if w["id"] == str(managed.id)]
        assert found, term
        assert found[0]["owners"] == [] and found[0]["manager"] == manager.email

    # A workspace with no manager answers null, and the manager's search
    # does not bring in workspaces they only belong to elsewhere.
    resp = await client.get(
        "/api/admin/workspaces", params={"search": manager.email}, headers=admin_auth_headers
    )
    assert [w["id"] for w in resp.json()["items"]] == [str(managed.id)]
    resp = await client.get(
        "/api/admin/workspaces", params={"search": test_user.email}, headers=admin_auth_headers
    )
    [own] = [w for w in resp.json()["items"] if w["id"] == str(test_workspace.id)]
    assert own["manager"] is None

    # The status answer carries the manager as well.
    resp = await _set(client, admin_auth_headers, managed.id, "suspended")
    assert resp.status_code == 200, resp.text
    assert resp.json()["manager"] == manager.email and resp.json()["owners"] == []


# --- what a suspended workspace keeps and loses ----------------------------


async def test_reading_and_exporting_still_work(client, auth_headers, suspended, test_account):
    for path in ("/api/transactions", "/api/accounts", "/api/categories", "/api/budgets"):
        resp = await client.get(path, headers=auth_headers)
        assert resp.status_code == 200, f"{path}: {resp.text}"
    export = await client.get("/api/export/backup", headers=auth_headers)
    assert export.status_code == 200
    assert export.content[:2] == b"PK"


async def test_a_viewer_is_still_told_about_the_role(client, viewer_auth_headers, suspended):
    resp = await client.post("/api/categories", headers=viewer_auth_headers, json=_category())
    assert resp.status_code == 403
    assert "read-only" in resp.json()["detail"].lower()


async def test_settings_and_roster_cannot_grow(client, auth_headers, suspended, test_user):
    rename = await client.patch(
        f"/api/workspaces/{suspended.id}", headers=auth_headers, json={"name": "Renamed"}
    )
    invite = await client.post(
        f"/api/workspaces/{suspended.id}/invitations",
        headers=auth_headers,
        json={"email": "someone@example.com", "role": "editor"},
    )
    role = await client.patch(
        f"/api/workspaces/{suspended.id}/members/{test_user.id}",
        headers=auth_headers,
        json={"role": "owner"},
    )
    for resp in (rename, invite, role):
        assert resp.status_code == 403
        assert resp.json()["detail"] == SUSPENDED_DETAIL


async def test_update_workspace_currency_change_skips_fx_fetch_when_already_suspended(
    client, session, auth_headers, suspended
):
    original_currency = suspended.default_currency
    original_name = suspended.name
    fetch_fx = AsyncMock()
    with patch.object(workspaces_api, "fetch_missing_today_rates", fetch_fx):
        resp = await client.patch(
            f"/api/workspaces/{suspended.id}",
            headers=auth_headers,
            json={"default_currency": "EUR", "name": "Blocked"},
        )
    assert resp.status_code == 403
    assert resp.json()["detail"] == SUSPENDED_DETAIL
    fetch_fx.assert_not_awaited()
    stored = await session.get(Workspace, suspended.id, populate_existing=True)
    assert stored is not None
    assert stored.default_currency == original_currency
    assert stored.name == original_name


async def test_update_workspace_currency_change_locks_after_fx_fetch_and_aborts_if_suspended_mid_request(
    client, session, auth_headers, test_user, test_workspace, test_account
):
    """`fetch_missing_today_rates` commits on its own via `sync_rates`. It must
    run before `require_not_suspended(..., lock=True)` so the row lock is never
    dropped prior to mutations and a suspension during the FX fetch aborts
    cleanly without mutating workspace, user preferences, or primary amounts."""
    original_currency = test_workspace.default_currency
    original_name = test_workspace.name
    original_prefs = dict(test_user.preferences or {})
    tx = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=test_account.id,
        description="Coffee",
        amount=Decimal("10.00"),
        amount_primary=Decimal("10.00"),
        currency="USD",
        type="debit",
        source="manual",
        date=app_today(),
    )
    session.add(tx)
    await session.commit()
    tx_id = tx.id
    workspace_id = test_workspace.id

    events: list[str] = []
    real_require = workspace_status_service.require_not_suspended
    real_restamp = workspaces_api.restamp_user_primary_amounts

    async def tracked_require(s, ws_id, *, lock=False):
        events.append(f"check(lock={lock})")
        return await real_require(s, ws_id, lock=lock)

    async def suspend_during_fx(s, _user_id, _currency):
        events.append("fetch_fx")
        await _suspend(s, workspace_id)
        await s.commit()

    async def tracked_restamp(s, user_id):
        events.append("restamp")
        return await real_restamp(s, user_id)

    with (
        patch.object(workspace_status_service, "require_not_suspended", side_effect=tracked_require),
        patch.object(workspaces_api, "fetch_missing_today_rates", side_effect=suspend_during_fx),
        patch.object(workspaces_api, "restamp_user_primary_amounts", side_effect=tracked_restamp),
    ):
        resp = await client.patch(
            f"/api/workspaces/{workspace_id}",
            headers=auth_headers,
            json={"default_currency": "EUR", "name": "Euro Books"},
        )

    assert resp.status_code == 403
    assert resp.json()["detail"] == SUSPENDED_DETAIL
    assert events == ["check(lock=False)", "fetch_fx", "check(lock=True)"]

    stored_ws = await session.get(Workspace, workspace_id, populate_existing=True)
    stored_user = await session.get(User, test_user.id, populate_existing=True)
    stored_tx = await session.get(Transaction, tx_id, populate_existing=True)
    assert stored_ws is not None and stored_user is not None and stored_tx is not None
    assert stored_ws.default_currency == original_currency
    assert stored_ws.name == original_name
    assert (stored_user.preferences or {}) == original_prefs
    assert stored_tx.amount_primary == Decimal("10.00")


async def test_update_workspace_currency_change_succeeds_under_lock_after_fx_fetch(
    client, session, auth_headers, test_user, test_workspace, test_account
):
    today = app_today()
    session.add(
        FxRate(
            base_currency="USD",
            quote_currency="EUR",
            date=today,
            rate=Decimal("0.80"),
            source="test",
        )
    )
    tx = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=test_account.id,
        description="Coffee",
        amount=Decimal("10.00"),
        amount_primary=Decimal("10.00"),
        currency="USD",
        type="debit",
        source="manual",
        date=today,
    )
    session.add(tx)
    await session.commit()
    tx_id = tx.id

    events: list[str] = []
    real_require = workspace_status_service.require_not_suspended
    real_fetch = workspaces_api.fetch_missing_today_rates
    real_restamp = workspaces_api.restamp_user_primary_amounts

    async def tracked_require(s, ws_id, *, lock=False):
        events.append(f"check(lock={lock})")
        return await real_require(s, ws_id, lock=lock)

    async def tracked_fetch(s, user_id, currency):
        events.append("fetch_fx")
        return await real_fetch(s, user_id, currency)

    async def tracked_restamp(s, user_id):
        events.append("restamp")
        return await real_restamp(s, user_id)

    with (
        patch.object(workspace_status_service, "require_not_suspended", side_effect=tracked_require),
        patch.object(workspaces_api, "fetch_missing_today_rates", side_effect=tracked_fetch),
        patch.object(workspaces_api, "restamp_user_primary_amounts", side_effect=tracked_restamp),
    ):
        resp = await client.patch(
            f"/api/workspaces/{test_workspace.id}",
            headers=auth_headers,
            json={"default_currency": "EUR", "name": "Euro Books"},
        )

    assert resp.status_code == 200, resp.text
    assert resp.json()["default_currency"] == "EUR"
    assert resp.json()["name"] == "Euro Books"
    assert events == ["check(lock=False)", "fetch_fx", "check(lock=True)", "restamp"]

    stored_user = await session.get(User, test_user.id, populate_existing=True)
    stored_tx = await session.get(Transaction, tx_id, populate_existing=True)
    assert stored_user is not None and stored_tx is not None
    assert (stored_user.preferences or {}).get("currency_display") == "EUR"
    assert stored_tx.amount_primary == Decimal("8.00")


async def test_update_workspace_without_currency_change_locks_once(
    client, auth_headers, test_workspace
):
    events: list[str] = []
    real_require = workspace_status_service.require_not_suspended
    fetch_fx = AsyncMock()

    async def tracked_require(s, ws_id, *, lock=False):
        events.append(f"check(lock={lock})")
        return await real_require(s, ws_id, lock=lock)

    with (
        patch.object(workspace_status_service, "require_not_suspended", side_effect=tracked_require),
        patch.object(workspaces_api, "fetch_missing_today_rates", fetch_fx),
    ):
        resp = await client.patch(
            f"/api/workspaces/{test_workspace.id}",
            headers=auth_headers,
            json={"name": "Renamed"},
        )

    assert resp.status_code == 200, resp.text
    assert resp.json()["name"] == "Renamed"
    fetch_fx.assert_not_awaited()
    assert events == ["check(lock=True)"]


async def _pending(session, workspace_id, owner, email):
    """An invitation sent while the workspace was active; returns its token."""
    _invitation, token = await invitation_service.create_invitation(
        session, workspace_id=workspace_id, email=email, role="editor", invited_by=owner
    )
    await session.commit()
    return token


async def test_an_invitation_is_not_revoked_while_suspended(
    client, session, auth_headers, test_user, test_workspace
):
    await _pending(session, test_workspace.id, test_user, "kept@example.com")
    pending = await client.get(f"/api/workspaces/{test_workspace.id}/invitations", headers=auth_headers)
    invitation_id = pending.json()[0]["id"]
    await _suspend(session, test_workspace.id)
    await session.commit()

    resp = await client.delete(
        f"/api/workspaces/{test_workspace.id}/invitations/{invitation_id}", headers=auth_headers
    )

    assert resp.status_code == 403
    assert resp.json()["detail"] == SUSPENDED_DETAIL
    still = await client.get(f"/api/workspaces/{test_workspace.id}/invitations", headers=auth_headers)
    assert [row["id"] for row in still.json()] == [invitation_id]


async def test_new_account_accepting_while_suspended_mid_request_returns_403_and_cleans_up(
    client, session, test_user, test_workspace
):
    """If the workspace is suspended after `user_manager.create` commits,
    `require_not_suspended(..., lock=True)` before `add_member` raises 403 and
    the `except HTTPException` cleanup removes the newly created account and
    rolls back its personal workspace."""
    workspace_id = test_workspace.id
    token = await _pending(session, workspace_id, test_user, "midrace-new@example.com")
    workspaces_before = await session.scalar(select(func.count()).select_from(Workspace))
    members_before = await session.scalar(
        select(func.count()).select_from(WorkspaceMember).where(WorkspaceMember.workspace_id == workspace_id)
    )

    events: list[str] = []
    real_require = workspace_status_service.require_not_suspended
    real_create = UserManager.create
    real_add = workspace_service.add_member
    drop = AsyncMock(wraps=workspace_service.drop_unattached_account)

    async def tracked_require(s, ws_id, *, lock=False):
        events.append(f"check(lock={lock})")
        return await real_require(s, ws_id, lock=lock)

    async def create_then_suspend(self, user_create, safe=False, request=None):
        created = await real_create(self, user_create, safe=safe, request=request)
        events.append("user_create")
        await _suspend(session, workspace_id)
        await session.commit()
        return created

    async def tracked_add(*args, **kwargs):
        events.append("add_member")
        return await real_add(*args, **kwargs)

    with (
        patch.object(workspace_status_service, "require_not_suspended", side_effect=tracked_require),
        patch.object(UserManager, "create", create_then_suspend),
        patch.object(workspace_service, "add_member", side_effect=tracked_add),
        patch.object(workspace_service, "drop_unattached_account", drop),
    ):
        resp = await client.post(
            "/api/invitations/accept-new",
            json={"token": token, "password": "a-long-password-1"},
        )

    assert resp.status_code == 403
    assert resp.json()["detail"] == SUSPENDED_DETAIL
    assert events == ["check(lock=False)", "user_create", "check(lock=True)"]
    drop.assert_awaited_once()

    session.expire_all()
    leftover = await session.scalar(select(User).where(User.email == "midrace-new@example.com"))
    assert leftover is None
    assert await session.scalar(select(func.count()).select_from(Workspace)) == workspaces_before
    assert (
        await session.scalar(
            select(func.count()).select_from(WorkspaceMember).where(WorkspaceMember.workspace_id == workspace_id)
        )
        == members_before
    )


async def test_existing_account_accepting_into_a_suspended_workspace_is_refused_and_kept(
    client, session, test_user, test_workspace
):
    existing = User(
        id=uuid.uuid4(),
        email="existing-race@example.com",
        hashed_password="unused",
        is_active=True,
        is_verified=True,
    )
    session.add(existing)
    await session.commit()
    existing_id = existing.id
    workspace_id = test_workspace.id
    token = await _pending(session, workspace_id, test_user, "existing-race@example.com")
    await _suspend(session, workspace_id)
    await session.commit()
    drop = AsyncMock(wraps=workspace_service.drop_unattached_account)
    headers = {"Authorization": f"Bearer {await get_jwt_strategy().write_token(existing)}"}

    with patch.object(workspace_service, "drop_unattached_account", drop):
        resp = await client.post("/api/invitations/accept", json={"token": token}, headers=headers)

    assert resp.status_code == 403
    assert resp.json()["detail"] == SUSPENDED_DETAIL
    drop.assert_not_awaited()

    session.expire_all()
    assert await session.get(User, existing_id) is not None
    assert await workspace_service.get_membership(session, workspace_id, existing_id) is None


async def test_acceptance_locks_the_workspace_before_add_member(
    client, session, test_user, test_workspace
):
    existing = User(
        id=uuid.uuid4(),
        email="active-existing@example.com",
        hashed_password="unused",
        is_active=True,
        is_verified=True,
    )
    session.add(existing)
    await session.commit()
    existing_token = await _pending(session, test_workspace.id, test_user, "active-existing@example.com")
    new_token = await _pending(session, test_workspace.id, test_user, "active-new@example.com")
    headers = {"Authorization": f"Bearer {await get_jwt_strategy().write_token(existing)}"}

    events: list[str] = []
    real_require = workspace_status_service.require_not_suspended
    real_add = workspace_service.add_member

    async def tracked_require(s, ws_id, *, lock=False):
        events.append(f"check(lock={lock})")
        return await real_require(s, ws_id, lock=lock)

    async def tracked_add(*args, **kwargs):
        events.append("add_member")
        return await real_add(*args, **kwargs)

    with (
        patch.object(workspace_status_service, "require_not_suspended", side_effect=tracked_require),
        patch.object(workspace_service, "add_member", side_effect=tracked_add),
    ):
        existing_resp = await client.post(
            "/api/invitations/accept", json={"token": existing_token}, headers=headers
        )
        assert existing_resp.status_code == 200, existing_resp.text
        assert events == ["check(lock=True)", "add_member"]

        events.clear()
        new_resp = await client.post(
            "/api/invitations/accept-new",
            json={"token": new_token, "password": "a-long-password-1"},
        )
        assert new_resp.status_code == 200, new_resp.text
        assert events == ["check(lock=False)", "check(lock=True)", "add_member"]


async def test_a_member_can_still_leave(
    client, session, auth_headers, viewer_auth_headers, suspended
):
    members = await client.get(f"/api/workspaces/{suspended.id}/members", headers=auth_headers)
    viewer = next(m for m in members.json() if m["role"] == "viewer")
    resp = await client.delete(
        f"/api/workspaces/{suspended.id}/members/{viewer['user_id']}", headers=viewer_auth_headers
    )
    assert resp.status_code == 204


async def test_another_workspace_is_untouched(client, auth_headers, suspended):
    created = await client.post(
        "/api/workspaces",
        headers=auth_headers,
        json={"name": "Other", "kind": "personal", "self_membership": True},
    )
    headers = {**auth_headers, "X-Workspace-Id": created.json()["id"]}
    resp = await client.post("/api/categories", headers=headers, json=_category())
    assert resp.status_code == 201, resp.text


async def test_an_external_agent_cannot_apply(session, test_user, suspended):
    from mcp_server.auth import CallContext, ToolAccessDenied
    from mcp_server.registry import call_tool
    import mcp_server.tools.proposals  # noqa: F401

    ctx = CallContext(user_id=test_user.id, workspace_id=suspended.id, external=True)
    with pytest.raises(ToolAccessDenied, match="suspended"):
        await call_tool(session, ctx, "propose_categorize", {"apply": True})
    assert ctx.can_write is False


async def _shared_group(session, owner, workspace):
    """A group of `workspace` whose payer acts from a workspace of their own."""
    payer = User(
        id=uuid.uuid4(), email="payer@example.com", hashed_password="x", is_active=True,
        is_verified=True, preferences={"currency_display": "BRL"},
    )
    session.add(payer)
    await session.flush()
    payer_ws = await workspace_service.create_personal_workspace_for_user(
        session, payer, commit=True
    )
    group = await group_service.create_group(
        session, workspace.id, owner.id, GroupCreate(name="Trip", default_currency="BRL")
    )
    me = await group_service.create_member(
        session, group.id, workspace.id, GroupMemberCreate(name="Me", is_self=True)
    )
    member = await group_service.create_member(
        session, group.id, workspace.id,
        GroupMemberCreate(name="Payer", linked_user_id=payer.id),
    )
    assert me is not None and member is not None
    data = GroupSettlementCreate(
        from_member_id=member.id, to_member_id=me.id,
        amount=Decimal("3.00"), currency="BRL", date=date.today(),
    )
    return group, payer, payer_ws, data


async def test_a_linked_member_cannot_settle_into_it(session, test_user, test_workspace):
    group, payer, payer_ws, data = await _shared_group(session, test_user, test_workspace)
    settlement = await settlement_service.create_settlement(
        session, group.id, payer_ws.id, payer.id, data
    )
    assert settlement is not None
    test_workspace.status = "suspended"
    await session.commit()
    where = (session, group.id, settlement.id, payer_ws.id, payer.id)
    for attempt in (
        settlement_service.create_settlement(session, group.id, payer_ws.id, payer.id, data),
        settlement_service.update_settlement(*where, GroupSettlementUpdate(amount=Decimal("4"))),
        settlement_service.delete_settlement(*where),
    ):
        with pytest.raises(HTTPException) as refused:
            await attempt
        assert refused.value.detail == SUSPENDED_DETAIL
    assert await settlement_service.list_settlements(
        session, group.id, payer_ws.id, payer.id
    ) == [settlement]


async def test_replacing_a_payback_does_not_write_into_a_suspended_group(
    session, test_user, test_workspace, test_account
):
    """The replaced settlements may belong to a suspended workspace, while
    the credit being saved lives in an active one: the delete is refused
    before it happens, not after (#1875 review)."""
    group, _payer, _payer_ws, data = await _shared_group(session, test_user, test_workspace)
    credit = Transaction(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        account_id=test_account.id, description="Received", amount=Decimal("10.00"),
        currency="BRL", type="credit", source="manual", date=date.today(),
    )
    session.add(credit)
    await session.flush()
    settlement = await settlement_service.create_settlement(
        session, group.id, test_workspace.id, test_user.id,
        data.model_copy(update={"receiver_transaction_id": credit.id}),
    )
    assert settlement is not None
    settlement_id, credit_id = settlement.id, credit.id
    test_workspace.status = "suspended"
    await session.commit()
    with pytest.raises(HTTPException) as refused:
        await settlement_service.replace_receiver_settlements(
            session, await session.get(Transaction, credit_id),
            TransactionPaybackInput(), test_workspace.id, test_user.id,
        )
    assert refused.value.detail == SUSPENDED_DETAIL
    assert await session.get(GroupSettlement, settlement_id) is not None


async def test_clearing_a_payback_checks_the_group_workspace_too(
    session, test_user, test_workspace
):
    """The settlement records the workspace it was written from (the owner's
    second workspace), while its group lives in another. Suspending the
    group's workspace must stop the replacement even though the row's own
    workspace is still active (#1875 review)."""
    group, _payer, _payer_ws, data = await _shared_group(session, test_user, test_workspace)
    # The group's owner also belongs to a second workspace, and records the
    # payback from there with their own incoming credit (the only way
    # `create_settlement` lets the writer and the receiver differ).
    other = await workspace_service.create_workspace(
        session, name="Other", creator=test_user, self_membership=True
    )
    other_account = Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=other.id,
        name="Cash", type="checking", currency="BRL", balance=Decimal("0"),
    )
    session.add(other_account)
    credit = Transaction(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=other.id,
        account_id=other_account.id, description="Received", amount=Decimal("10.00"),
        currency="BRL", type="credit", source="manual", date=date.today(),
    )
    session.add(credit)
    await session.flush()
    settlement = await settlement_service.create_settlement(
        session, group.id, other.id, test_user.id,
        data.model_copy(update={"receiver_transaction_id": credit.id}),
    )
    assert settlement is not None
    assert settlement.workspace_id == other.id
    settlement_id, credit_id = settlement.id, credit.id
    # The group's workspace goes away; the row's own does not.
    test_workspace.status = "suspended"
    await session.commit()
    with pytest.raises(HTTPException) as refused:
        await settlement_service.replace_receiver_settlements(
            session, await session.get(Transaction, credit_id),
            TransactionPaybackInput(), other.id, test_user.id,
        )
    assert refused.value.detail == SUSPENDED_DETAIL
    assert await session.get(GroupSettlement, settlement_id) is not None


async def test_editing_and_deleting_a_settlement_from_a_suspended_workspace_are_refused(
    session, test_user, test_workspace
):
    """The payer records the settlement from their own workspace; the owner
    of an active group must not edit or delete that row once the payer's
    workspace is suspended (#1875 review)."""
    group, payer, payer_ws, data = await _shared_group(session, test_user, test_workspace)
    settlement = await settlement_service.create_settlement(
        session, group.id, payer_ws.id, payer.id, data
    )
    assert settlement is not None
    settlement_id = settlement.id
    payer_ws.status = "suspended"
    await session.commit()
    where = (session, group.id, settlement_id, test_workspace.id, test_user.id)
    for attempt in (
        settlement_service.update_settlement(*where, GroupSettlementUpdate(amount=Decimal("4"))),
        settlement_service.delete_settlement(*where),
    ):
        with pytest.raises(HTTPException) as refused:
            await attempt
        assert refused.value.detail == SUSPENDED_DETAIL
    assert await session.get(GroupSettlement, settlement_id) is not None


@pytest.mark.parametrize("status,picked", [("suspended", False), ("active", True)])
async def test_a_settlement_credit_skips_its_accounts(
    session, test_user, test_workspace, test_account, status, picked
):
    test_workspace.status = status
    test_account.type = "checking"
    await session.commit()
    account = await settlement_service._pick_default_account_for_user(session, test_user.id)
    assert (account is not None and account.id == test_account.id) is picked


# --- scheduled work --------------------------------------------------------


def _bank(user, workspace_id):
    return BankConnection(
        id=uuid.uuid4(),
        user_id=user.id,
        workspace_id=workspace_id,
        provider="test",
        external_id=uuid.uuid4().hex,
        institution_name="Test Bank",
        credentials={"token": "fake"},
        status="active",
        last_sync_at=None,
        created_at=datetime.now(timezone.utc),
    )


class _Engine:
    async def dispose(self):
        return None


@pytest.mark.parametrize("status,calls", [("suspended", 0), ("active", 1)])
async def test_the_scheduled_bank_sync(session, test_user, test_workspace, status, calls):
    test_workspace.status = status
    session.add(_bank(test_user, test_workspace.id))
    await session.commit()
    with (
        patch.object(sync_tasks, "_make_session_maker", lambda: (_Engine(), lambda: session)),
        patch.object(sync_tasks, "_sync_one", new_callable=AsyncMock, return_value="refreshed") as one,
    ):
        result = await sync_tasks._sync_all()
    assert one.await_count == calls
    assert result["synced"] == calls


async def test_a_connection_skipped_after_the_selection_is_not_counted(
    session, test_user, test_workspace
):
    """Suspended after the run picked the connection: `_sync_one` skips it."""
    session.add(_bank(test_user, test_workspace.id))
    await session.commit()
    with (
        patch.object(sync_tasks, "_make_session_maker", lambda: (_Engine(), lambda: session)),
        patch.object(sync_tasks, "_sync_one", new_callable=AsyncMock, return_value=None),
    ):
        result = await sync_tasks._sync_all()
    assert result["synced"] == 0


@pytest.mark.parametrize("status,calls", [("suspended", 0), ("active", 1)])
async def test_a_sync_already_queued(session, test_user, test_workspace, status, calls):
    """Suspended between being picked up and run."""
    conn = _bank(test_user, test_workspace.id)
    session.add(conn)
    test_workspace.status = status
    await session.commit()
    with (
        patch.object(sync_tasks, "_make_session_maker", lambda: (_Engine(), lambda: session)),
        patch.object(
            sync_tasks.connection_service,
            "sync_connection",
            new_callable=AsyncMock,
            return_value=(conn, 0, "refreshed"),
        ) as sync,
    ):
        await sync_tasks._sync_one(lambda: session, conn.id, test_user.id)
        assert sync.await_count == calls
        await sync_tasks._sync_one_celery(str(conn.id), str(test_user.id))
        assert sync.await_count == calls * 2


@pytest.mark.parametrize("status,calls", [("suspended", 0), ("active", 1)])
async def test_the_plugin_sync(session, test_user, test_workspace, status, calls):
    connection = PluginConnection(
        id=uuid.uuid4(),
        plugin_id="demo",
        integration="demo",
        name="Demo",
        workspace_id=test_workspace.id,
        created_by=test_user.id,
        sync_minutes=15,
        status="active",
    )
    session.add(connection)
    test_workspace.status = status
    await session.commit()
    with (
        patch.object(plugin_tasks, "_session_maker", lambda: (_Engine(), lambda: session)),
        patch.object(plugin_tasks, "close_redis", new_callable=AsyncMock),
        patch.object(plugin_tasks.connections, "due", lambda c: True),
        patch.object(plugin_tasks.connections, "sync", new_callable=AsyncMock) as sync,
    ):
        assert await plugin_tasks.sync_due(session) == calls
        await plugin_tasks._sync_one(str(connection.id))
        assert sync.await_count == calls * 2


async def test_a_queued_sync_refuses_when_the_lock_comes_after_a_suspension(
    session, test_user, test_workspace
):
    """The suspension lands while the run waits for the connection lock. The
    sync stops there: the provider is never asked and nothing is written."""
    conn = _bank(test_user, test_workspace.id)
    session.add(conn)
    await session.commit()
    provider = AsyncMock()
    locked_lookup = connection_service.get_connection

    async def lock_then_suspend(*args, **kwargs):
        # The workspace is active while the run waits; the suspension lands
        # once the real locked lookup has returned the connection.
        found = await locked_lookup(*args, **kwargs)
        await _suspend(session, test_workspace.id)
        return found

    with (
        patch.object(connection_service, "get_connection", side_effect=lock_then_suspend),
        pytest.raises(connection_service.WorkspaceSuspendedError),
    ):
        await connection_service.sync_connection(
            session, conn.id, test_workspace.id, test_user.id, provider=provider
        )

    assert provider.mock_calls == []
    accounts = await session.scalar(
        select(func.count()).select_from(Account).where(Account.workspace_id == test_workspace.id)
    )
    assert accounts == 0


async def _suspend(session, workspace_id):
    """The administrator's change, as the next statement of the run reads it."""
    await session.execute(
        update(Workspace).where(Workspace.id == workspace_id).values(status="suspended")
    )


def _bank_provider():
    provider = AsyncMock()
    provider.refresh_credentials.return_value = {"token": "fake"}
    provider.get_institution_logo.return_value = None
    provider.get_holdings.return_value = []
    provider.rereads_by_date = False
    provider.rate_limited_account_ids = set()
    provider.rate_limit_retry_after = None
    provider.presence_required_account_ids = set()
    provider.action_required_warnings = []
    provider.get_accounts.return_value = [
        AccountData(
            external_id="acc-1", name="Checking", type="checking",
            balance=Decimal("100.00"), currency="BRL",
        )
    ]
    provider.get_transactions.return_value = [
        TransactionData(
            external_id="tx-1", description="Coffee", amount=Decimal("5.00"),
            date=date.today(), type="debit", currency="BRL",
        )
    ]
    return provider


async def _synced_rows(session, workspace_id):
    accounts = await session.scalar(
        select(func.count()).select_from(Account).where(Account.workspace_id == workspace_id)
    )
    transactions = await session.scalar(
        select(func.count()).select_from(Transaction).where(Transaction.workspace_id == workspace_id)
    )
    return accounts, transactions


@pytest.mark.parametrize("during", ["get_accounts", "get_transactions"])
async def test_a_sync_suspended_while_the_provider_answers_writes_nothing(
    session, test_user, test_workspace, during
):
    """The workspace is suspended after the run took the connection lock, while
    the bank answers: before the account loop, or inside it. The run stops,
    writes nothing and leaves the connection as it was, not failed."""
    workspace_id, user_id = test_workspace.id, test_user.id
    conn = _bank(test_user, workspace_id)
    session.add(conn)
    await session.commit()
    conn_id = conn.id
    provider = _bank_provider()
    answer = getattr(provider, during).return_value

    async def suspend_then_answer(*_args, **_kwargs):
        await _suspend(session, workspace_id)
        return answer

    getattr(provider, during).side_effect = suspend_then_answer

    with (
        patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock),
        pytest.raises(connection_service.WorkspaceSuspendedError),
    ):
        await connection_service.sync_connection(
            session, conn_id, workspace_id, user_id, provider=provider
        )

    assert await _synced_rows(session, workspace_id) == (0, 0)
    status, last_sync_at = (
        await session.execute(
            select(BankConnection.status, BankConnection.last_sync_at).where(
                BankConnection.id == conn_id
            )
        )
    ).one()
    assert (status, last_sync_at) == ("active", None)
    if during == "get_accounts":
        # Stopped before the bank was asked for each account's rows.
        provider.get_transactions.assert_not_awaited()


@pytest.mark.parametrize("ending", ["needs_user_action", "provider_error"])
async def test_a_sync_suspended_before_it_fails_leaves_the_connection_alone(
    session, test_user, test_workspace, ending
):
    """The run fails after the workspace was suspended: the bank asks for a
    reconnect on refresh, or the provider errors. Neither marks the connection,
    since nothing is written into a suspended workspace."""
    workspace_id = test_workspace.id
    conn = _bank(test_user, workspace_id)
    session.add(conn)
    await session.commit()
    conn_id = conn.id
    provider = _bank_provider()

    async def suspend_then(*_args, **_kwargs):
        # Committed, as the administrator's own transaction would be: the
        # run's rollback must not take the suspension back with it.
        await _suspend(session, workspace_id)
        await session.commit()
        if ending == "provider_error":
            raise RuntimeError("bank is down")
        return "needs_user_action"

    if ending == "provider_error":
        provider.get_accounts.side_effect = suspend_then
    else:
        provider.trigger_refresh.side_effect = suspend_then

    with (
        patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock),
        pytest.raises((connection_service.WorkspaceSuspendedError, RuntimeError)),
    ):
        await connection_service.sync_connection(
            session, conn_id, workspace_id, test_user.id,
            trigger_provider_refresh=ending == "needs_user_action", provider=provider,
        )

    status = await session.scalar(
        select(BankConnection.status).where(BankConnection.id == conn_id)
    )
    assert status == "active"


async def test_the_same_sync_writes_while_the_workspace_stays_active(
    session, test_user, test_workspace
):
    """The run the test above stops, left alone: it does write, so the zeros
    there come from the suspension."""
    conn = _bank(test_user, test_workspace.id)
    session.add(conn)
    await session.commit()
    with patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock):
        await connection_service.sync_connection(
            session, conn.id, test_workspace.id, test_user.id, provider=_bank_provider()
        )
    accounts, transactions = await _synced_rows(session, test_workspace.id)
    assert accounts == 1 and transactions > 0


@pytest.mark.parametrize("status,calls", [("suspended", 0), ("active", 1)])
async def test_the_plugin_routines(session, test_user, test_workspace, status, calls):
    connection = PluginConnection(
        id=uuid.uuid4(),
        plugin_id="demo",
        integration="demo",
        name="Demo",
        workspace_id=test_workspace.id,
        created_by=test_user.id,
        status="active",
    )
    session.add(connection)
    await session.flush()
    session.add(
        PluginConnectionRoutine(connection_id=connection.id, routine="tidy", every_minutes=15)
    )
    test_workspace.status = status
    await session.commit()
    with (
        patch.object(plugin_tasks, "_session_maker", lambda: (_Engine(), lambda: session)),
        patch.object(plugin_tasks, "close_redis", new_callable=AsyncMock),
        patch.object(plugin_tasks.connections, "routine_due", lambda r, c: True),
        patch.object(
            plugin_tasks.connections, "run_routine", new_callable=AsyncMock, return_value="ran"
        ) as run,
    ):
        assert await plugin_tasks.run_due_routines(session) == calls
        await plugin_tasks._run_routines_of(str(connection.id))
        assert run.await_count == calls * 2


async def test_the_plugin_routines_stop_when_a_suspension_lands_between_two(
    session, test_user, test_workspace
):
    """The round started while the workspace was active; the suspension lands
    while the first routine runs. The next one does not run."""
    connection = PluginConnection(
        id=uuid.uuid4(),
        plugin_id="demo",
        integration="demo",
        name="Demo",
        workspace_id=test_workspace.id,
        created_by=test_user.id,
        status="active",
    )
    session.add(connection)
    await session.flush()
    session.add_all(
        [
            PluginConnectionRoutine(connection_id=connection.id, routine="tidy", every_minutes=15),
            PluginConnectionRoutine(connection_id=connection.id, routine="sweep", every_minutes=15),
        ]
    )
    await session.commit()

    async def suspend_while_running(*_args, **_kwargs):
        await session.execute(
            update(Workspace).where(Workspace.id == test_workspace.id).values(status="suspended")
        )
        return "ran"

    with (
        patch.object(plugin_tasks, "_session_maker", lambda: (_Engine(), lambda: session)),
        patch.object(plugin_tasks, "close_redis", new_callable=AsyncMock),
        patch.object(plugin_tasks.connections, "routine_due", lambda r, c: True),
        patch.object(
            plugin_tasks.connections,
            "run_routine",
            new_callable=AsyncMock,
            side_effect=suspend_while_running,
        ) as run,
    ):
        assert await plugin_tasks._run_routines_of(str(connection.id)) == []
    assert run.await_count == 1


@pytest.mark.parametrize("status,calls", [("suspended", 0), ("active", 1)])
async def test_the_recurring_job(session, test_user, test_workspace, test_account, status, calls):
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
    test_workspace.status = status
    await session.commit()
    assert await recurring_transaction_service.generate_pending(session, test_user.id) == calls
    count = await session.scalar(
        select(func.count()).select_from(Transaction).where(Transaction.description == "Rent")
    )
    assert count == calls


async def test_the_recurring_job_rechecks_each_workspace_before_its_bills(
    session, test_user, test_workspace
):
    """The job picked bills of two workspaces while both were active; one is
    suspended while the other's bill is being written. The suspended one's
    bill is left as it was: no transaction, pointer not moved."""
    other = await workspace_service.create_workspace(
        session, name="Other", creator=test_user, seed_defaults=False
    )
    due = date.today() - timedelta(days=1)
    bills = {}
    for workspace in (test_workspace, other):
        account = Account(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=workspace.id,
            name=f"Account {workspace.name}", type="checking", balance=Decimal("0"),
            currency="BRL",
        )
        bill = RecurringTransaction(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=workspace.id,
            account_id=account.id, description=f"Rent {workspace.name}",
            amount=Decimal("10.00"), currency="BRL", type="debit", frequency="yearly",
            start_date=due, next_occurrence=due, auto_generate=True, is_active=True,
        )
        session.add_all([account, bill])
        bills[workspace.id] = bill.id
    await session.commit()

    match = recurring_transaction_service.recurring_match_service.find_real_tx_for_occurrence
    suspended_ids = []

    async def suspend_the_other(_session, recurring, occurrence):
        # The first bill to be written: the administrator suspends the
        # workspace of the other one meanwhile.
        if not suspended_ids:
            target = other.id if recurring.workspace_id == test_workspace.id else test_workspace.id
            await _suspend(session, target)
            suspended_ids.append(target)
        return await match(_session, recurring, occurrence)

    with patch.object(
        recurring_transaction_service.recurring_match_service,
        "find_real_tx_for_occurrence",
        side_effect=suspend_the_other,
    ):
        assert await recurring_transaction_service.generate_pending(session, test_user.id) == 1

    [suspended_id] = suspended_ids
    written = await session.scalar(
        select(func.count()).select_from(Transaction).where(Transaction.workspace_id == suspended_id)
    )
    assert written == 0
    left = await session.get(RecurringTransaction, bills[suspended_id])
    await session.refresh(left)
    assert left.next_occurrence == due


@pytest.mark.parametrize("status,calls", [("suspended", 0), ("active", 1)])
async def test_the_invoice_job(session, test_user, test_workspace, status, calls):
    """The statement the job runs, over a schedule row of this workspace."""
    from app.models.invoice_schedule import InvoiceSchedule
    from app.models.payee import Payee

    payee = Payee(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="ACME")
    session.add(payee)
    await session.flush()
    session.add(
        InvoiceSchedule(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            payee_id=payee.id,
            status="active",
            origin="local",
            currency="BRL",
            name="Retainer",
            frequency="monthly",
            start_date=date.today(),
        )
    )
    test_workspace.status = status
    await session.commit()
    assert len(await due_schedule_ids(session)) == calls


async def test_the_invoice_job_rechecks_the_workspace_before_emitting(
    session, test_user, test_workspace
):
    """The job's select ran while the workspace was active; the suspension
    lands before the row is locked. Nothing is emitted into it."""
    from app.models.invoice import Invoice
    from app.models.invoice_schedule import InvoiceSchedule
    from app.models.payee import Payee

    payee = Payee(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="ACME")
    session.add(payee)
    await session.flush()
    schedule = InvoiceSchedule(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        payee_id=payee.id,
        status="active",
        origin="local",
        currency="BRL",
        name="Retainer",
        frequency="monthly",
        start_date=date.today(),
    )
    session.add(schedule)
    await session.commit()
    # What the job did first: it picked the schedule while the workspace was
    # active, and loaded it.
    schedule_id = schedule.id
    assert await due_schedule_ids(session) == [schedule_id]
    loaded = await session.get(InvoiceSchedule, schedule_id)
    test_workspace.status = "suspended"
    await session.commit()

    assert await invoice_schedule_service.generate_due(session, loaded) == []
    count = await session.scalar(
        select(func.count()).select_from(Invoice).where(Invoice.schedule_id == schedule_id)
    )
    assert count == 0


def _asset(user, workspace_id, **kw):
    return Asset(
        id=uuid.uuid4(), user_id=user.id, workspace_id=workspace_id, name="A", type="other",
        currency="BRL", **kw,
    )


@pytest.mark.parametrize("status,calls", [("suspended", 0), ("active", 1)])
async def test_the_growth_job(session, test_user, test_workspace, status, calls):
    asset = _asset(
        test_user, test_workspace.id, valuation_method="growth_rule", growth_type="absolute",
        growth_rate=Decimal("1"), growth_frequency="yearly",
    )
    session.add(asset)
    await session.flush()
    session.add(
        AssetValue(asset_id=asset.id, amount=Decimal("5"), date=date.today() - timedelta(days=400), source="manual")
    )
    test_workspace.status = status
    await session.commit()
    with patch.object(asset_tasks, "_make_session_maker", lambda: (_Engine(), lambda: session)):
        assert await asset_tasks._apply_growth_rules() == calls


async def test_the_growth_job_rechecks_the_workspace_before_writing(
    session, test_user, test_workspace
):
    """The job picked the asset while the workspace was active; the suspension
    lands before the asset's own session opens. Nothing is written into it."""
    asset = _asset(
        test_user, test_workspace.id, valuation_method="growth_rule", growth_type="absolute",
        growth_rate=Decimal("1"), growth_frequency="yearly",
    )
    session.add(asset)
    await session.flush()
    session.add(
        AssetValue(asset_id=asset.id, amount=Decimal("5"), date=date.today() - timedelta(days=400), source="manual")
    )
    await session.commit()
    asset_id = asset.id

    class _SuspendingMaker:
        """The session the job opens per asset, after the administrator acted."""

        calls = 0

        def __call__(self):
            self.calls += 1
            return self

        async def __aenter__(self):
            if self.calls == 2:
                await session.execute(
                    update(Workspace)
                    .where(Workspace.id == test_workspace.id)
                    .values(status="suspended")
                )
            return session

        async def __aexit__(self, *_exc):
            return False

    with patch.object(asset_tasks, "_make_session_maker", lambda: (_Engine(), _SuspendingMaker())):
        assert await asset_tasks._apply_growth_rules() == 0
    count = await session.scalar(
        select(func.count()).select_from(AssetValue).where(AssetValue.asset_id == asset_id)
    )
    assert count == 1


@pytest.mark.parametrize("status,asked", [("suspended", 0), ("active", 1)])
async def test_the_price_job(session, test_user, test_workspace, status, asked):
    asset = _asset(test_user, test_workspace.id, valuation_method="market_price", ticker="TEST")
    session.add(asset)
    test_workspace.status = status
    await session.commit()
    asset_id = asset.id
    provider = AsyncMock()
    # A real close, so the run has a price to write: the assertions below are
    # about what lands in the row, not only about the provider being asked.
    provider.get_latest_closes.return_value = {"TEST": LatestClose(Decimal("42.50"), date.today())}
    provider.get_quote.return_value = None
    await refresh_all_market_prices(session, market_provider=provider)
    assert provider.get_latest_closes.await_count == asked
    stored = await session.get(Asset, asset_id)
    # The scheduled sweep leaves a suspended workspace out of its writes too.
    assert stored.last_price == (Decimal("42.50") if asked else None)


async def test_a_row_without_a_workspace_is_not_dropped(session):
    from sqlalchemy import Uuid, literal

    assert await session.scalar(select(in_active_workspace(literal(None, Uuid())))) in (True, 1)


# --- notifications ----------------------------------------------------------


class _Pigeon(notification_channels.Channel):
    name = "pigeon"

    def __init__(self, on_send=None) -> None:
        self.sent: list[notification_channels.Message] = []
        self.reaches_calls = 0
        self.on_send = on_send

    async def reaches(self, session, user) -> bool:
        self.reaches_calls += 1
        return True

    async def send(self, session, message: notification_channels.Message) -> None:
        if self.on_send is not None:
            await self.on_send(session, message)
        self.sent.append(message)


@pytest.mark.parametrize("status,ran", [("suspended", 0), ("active", 1)])
async def test_the_notification_evaluation_job(
    session, test_user, test_workspace, test_account, status, ran
):
    """Suspended workspaces are skipped by `_evaluate_all`: zero new
    notifications (no spurious `recurring_failed` while generation is paused)
    and zero resolved rows pruned."""
    now = datetime.now(timezone.utc)
    late = app_today() - timedelta(days=5)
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
            start_date=late,
            next_occurrence=late,
            auto_generate=True,
            is_active=True,
            created_at=now - timedelta(days=3),
        )
    )
    conn = _bank(test_user, test_workspace.id)
    conn.settings = {
        "last_sync_failure": {"code": "consent_expired", "at": now.isoformat(), "detail": None}
    }
    session.add(conn)
    old_resolved = Notification(
        workspace_id=test_workspace.id,
        user_id=test_user.id,
        kind="backup_failed",
        dedup_key="backup_failed:old",
        data={},
        resolved_at=now - timedelta(days=91),
    )
    session.add(old_resolved)
    test_workspace.status = status
    await session.commit()
    old_id = old_resolved.id

    with patch.object(notification_tasks, "_make_session_maker", lambda: (_Engine(), lambda: session)):
        evaluated = await notification_tasks._evaluate_all()

    assert evaluated == ran
    open_kinds = set(
        (
            await session.scalars(
                select(Notification.kind).where(
                    Notification.workspace_id == test_workspace.id,
                    Notification.resolved_at.is_(None),
                )
            )
        ).all()
    )
    assert open_kinds == ({"recurring_failed", "connection_error"} if ran else set())
    still_there = await session.get(Notification, old_id, populate_existing=True)
    assert (still_there is None) is bool(ran)


async def test_evaluate_workspace_skips_suspended_and_stops_mid_run(
    session, test_user, test_workspace, test_account, monkeypatch
):
    """A suspended workspace never raises `recurring_failed`, and a suspension
    that lands mid-check rolls back the uncommitted write and skips the rest."""
    now = datetime.now(timezone.utc)
    late = app_today() - timedelta(days=5)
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
            start_date=late,
            next_occurrence=late,
            auto_generate=True,
            is_active=True,
            created_at=now - timedelta(days=3),
        )
    )
    test_workspace.status = "suspended"
    await session.commit()

    await notification_service.evaluate_workspace(session, test_workspace.id)
    assert (
        await session.scalar(
            select(func.count()).select_from(Notification).where(Notification.workspace_id == test_workspace.id)
        )
        == 0
    )

    # Reactivate and simulate a suspension landing during the first check.
    test_workspace.status = "active"
    await session.commit()
    workspace_id, user_id = test_workspace.id, test_user.id
    second_ran = False

    async def first(s, _workspace):
        s.add(
            Notification(
                workspace_id=workspace_id,
                user_id=user_id,
                kind="backup_failed",
                dedup_key="mid-run",
                data={},
            )
        )
        await s.flush()
        await _suspend(s, workspace_id)

    async def second(_s, _workspace):
        nonlocal second_ran
        second_ran = True

    monkeypatch.setattr(notification_service, "_CHECKS", (first, second))
    await notification_service.evaluate_workspace(session, workspace_id)

    assert not second_ran
    assert (
        await session.scalar(
            select(func.count()).select_from(Notification).where(Notification.workspace_id == workspace_id)
        )
        == 0
    )


async def test_notification_prune_leaves_suspended_workspace_alone(
    session, test_user, test_workspace
):
    other = await workspace_service.create_workspace(
        session, name="Active Other", creator=test_user, seed_defaults=False
    )
    old = datetime.now(timezone.utc) - timedelta(days=91)
    for ws in (test_workspace, other):
        session.add_all(
            [
                Notification(
                    workspace_id=ws.id,
                    user_id=test_user.id,
                    kind="backup_failed",
                    dedup_key=f"resolved:{ws.id}",
                    data={},
                    resolved_at=old,
                ),
                Notification(
                    workspace_id=ws.id,
                    user_id=test_user.id,
                    kind="group_expense",
                    dedup_key=f"event:{ws.id}",
                    data={},
                    notified_at=old,
                ),
            ]
        )
    test_workspace.status = "suspended"
    await session.commit()

    await notification_service.prune(session)

    suspended_left = await session.scalar(
        select(func.count()).select_from(Notification).where(Notification.workspace_id == test_workspace.id)
    )
    active_left = await session.scalar(
        select(func.count()).select_from(Notification).where(Notification.workspace_id == other.id)
    )
    assert suspended_left == 2
    assert active_left == 0


@pytest.mark.parametrize("status,sent", [("suspended", 0), ("active", 1)])
async def test_notification_delivery_skips_suspended_workspace(
    session, test_user, test_workspace, status, sent, monkeypatch
):
    pigeon = _Pigeon()
    monkeypatch.setattr(notification_channels, "_CHANNELS", {})
    notification_channels.register(pigeon)
    await notification_channels.set_preference(
        session, test_workspace.id, test_user.id, "connection_error", "pigeon", enabled=True
    )
    now = datetime.now(timezone.utc)
    note = Notification(
        workspace_id=test_workspace.id,
        user_id=test_user.id,
        kind="connection_error",
        dedup_key="connection_error:1",
        data={"name": "Bank", "code": "consent_expired"},
        notified_at=now,
    )
    session.add(note)
    await session.flush()
    delivery = NotificationDelivery(
        workspace_id=test_workspace.id,
        notification_id=note.id,
        channel="pigeon",
        notified_at=now,
        next_attempt_at=now - timedelta(seconds=1),
    )
    session.add(delivery)
    test_workspace.status = status
    await session.commit()
    delivery_id = delivery.id

    with patch.object(notification_tasks, "_make_session_maker", lambda: (_Engine(), lambda: session)):
        delivered = await notification_tasks._deliver()

    assert delivered == sent
    assert len(pigeon.sent) == sent
    stored = await session.get(NotificationDelivery, delivery_id, populate_existing=True)
    assert stored is not None
    if sent == 0:
        assert (stored.status, stored.attempts, stored.sent_at, stored.error) == ("pending", 0, None, None)
    else:
        assert stored.status == "sent" and stored.attempts == 1 and stored.sent_at is not None


async def test_notification_delivery_suspended_after_claim_writes_nothing_and_does_not_send(
    session, test_user, test_workspace, monkeypatch
):
    pigeon = _Pigeon()
    monkeypatch.setattr(notification_channels, "_CHANNELS", {})
    notification_channels.register(pigeon)
    await notification_channels.set_preference(
        session, test_workspace.id, test_user.id, "connection_error", "pigeon", enabled=True
    )
    now = datetime.now(timezone.utc)
    note = Notification(
        workspace_id=test_workspace.id,
        user_id=test_user.id,
        kind="connection_error",
        dedup_key="connection_error:claimed",
        data={"name": "Bank", "code": "consent_expired"},
        notified_at=now,
    )
    session.add(note)
    await session.flush()
    delivery = NotificationDelivery(
        workspace_id=test_workspace.id,
        notification_id=note.id,
        channel="pigeon",
        notified_at=now,
        next_attempt_at=now - timedelta(seconds=1),
    )
    session.add(delivery)
    await session.commit()

    claimed = await notification_channels._claim(session)
    assert claimed is not None and claimed.attempts == 1
    delivery_id = claimed.id

    test_workspace.status = "suspended"
    await session.commit()

    assert await notification_channels._message(session, claimed, pigeon) is None
    assert pigeon.reaches_calls == 0
    assert await notification_channels._send(session, claimed) is False
    assert pigeon.sent == []

    stored = await session.get(NotificationDelivery, delivery_id, populate_existing=True)
    assert stored is not None
    assert (stored.status, stored.attempts, stored.sent_at, stored.error) == ("pending", 1, None, None)


async def test_notification_delivery_suspended_during_send_writes_nothing(
    session, test_user, test_workspace, monkeypatch
):
    workspace_id = test_workspace.id

    async def suspend_on_send(s, _message):
        await _suspend(s, workspace_id)
        await s.commit()

    pigeon = _Pigeon(on_send=suspend_on_send)
    monkeypatch.setattr(notification_channels, "_CHANNELS", {})
    notification_channels.register(pigeon)
    await notification_channels.set_preference(
        session, workspace_id, test_user.id, "connection_error", "pigeon", enabled=True
    )
    now = datetime.now(timezone.utc)
    note = Notification(
        workspace_id=workspace_id,
        user_id=test_user.id,
        kind="connection_error",
        dedup_key="connection_error:mid-send",
        data={"name": "Bank", "code": "consent_expired"},
        notified_at=now,
    )
    session.add(note)
    await session.flush()
    delivery = NotificationDelivery(
        workspace_id=workspace_id,
        notification_id=note.id,
        channel="pigeon",
        notified_at=now,
        next_attempt_at=now - timedelta(seconds=1),
    )
    session.add(delivery)
    await session.commit()

    claimed = await notification_channels._claim(session)
    assert claimed is not None
    delivery_id = claimed.id

    assert await notification_channels._send(session, claimed) is False
    stored = await session.get(NotificationDelivery, delivery_id, populate_existing=True)
    assert stored is not None
    assert (stored.status, stored.attempts, stored.sent_at, stored.error) == ("pending", 1, None, None)


async def test_notification_queue_and_connection_changed_skip_suspended_workspace(
    session, test_user, test_workspace, monkeypatch
):
    pigeon = _Pigeon()
    monkeypatch.setattr(notification_channels, "_CHANNELS", {})
    notification_channels.register(pigeon)
    await notification_channels.set_preference(
        session, test_workspace.id, test_user.id, "connection_error", "pigeon", enabled=True
    )
    now = datetime.now(timezone.utc)
    conn = _bank(test_user, test_workspace.id)
    conn.settings = {
        "last_sync_failure": {"code": "consent_expired", "at": now.isoformat(), "detail": None}
    }
    session.add(conn)
    note = Notification(
        workspace_id=test_workspace.id,
        user_id=test_user.id,
        kind="connection_error",
        dedup_key="connection_error:preexisting",
        data={},
        notified_at=now,
    )
    session.add(note)
    test_workspace.status = "suspended"
    await session.commit()

    await notification_service.connection_changed(session, conn)
    await notification_channels.queue(session, [note])
    await session.commit()

    count = await session.scalar(
        select(func.count()).select_from(Notification).where(Notification.workspace_id == test_workspace.id)
    )
    deliveries = await session.scalar(
        select(func.count())
        .select_from(NotificationDelivery)
        .where(NotificationDelivery.workspace_id == test_workspace.id)
    )
    assert count == 1
    assert deliveries == 0


async def test_quota_changed_skips_suspended_workspace_and_updates_active(
    session, test_user, test_workspace, monkeypatch
):
    """`notification_service.quota_changed` writes and resolves `quota_excess`
    notices only in active workspaces, leaving suspended workspaces untouched
    (ADR 0052)."""
    monkeypatch.setattr(get_settings(), "managed_instance", True)
    other = await workspace_service.create_workspace(
        session, name="Active Other", creator=test_user, seed_defaults=False
    )
    now = datetime.now(timezone.utc)
    # Put the account above its connection limit with an excess date set.
    session.add_all([_bank(test_user, other.id), _bank(test_user, other.id)])
    await quota_service.set_quota(session, test_user.id, {"max_bank_connections": 1})
    await quota_service.set_excess_date(session, test_user.id, now + timedelta(days=3))
    # Pre-existing open quota notice on the suspended workspace must not be touched or resolved.
    preexisting = Notification(
        workspace_id=test_workspace.id,
        user_id=test_user.id,
        kind=notification_service.QUOTA_EXCESS,
        dedup_key=f"{notification_service.QUOTA_EXCESS}:old",
        data={},
        notified_at=now - timedelta(days=1),
    )
    session.add(preexisting)
    test_workspace.status = "suspended"
    await session.commit()
    preexisting_id = preexisting.id
    suspended_id, active_id = test_workspace.id, other.id

    await notification_service.quota_changed(session, test_user.id)
    await session.commit()

    active_open = (
        await session.scalars(
            select(Notification).where(
                Notification.workspace_id == active_id,
                Notification.kind == notification_service.QUOTA_EXCESS,
                Notification.resolved_at.is_(None),
            )
        )
    ).all()
    suspended_all = (
        await session.scalars(
            select(Notification).where(Notification.workspace_id == suspended_id)
        )
    ).all()
    assert len(active_open) == 1
    assert [(n.id, n.resolved_at) for n in suspended_all] == [(preexisting_id, None)]

    # Clearing the excess date resolves the active workspace's notice while
    # still leaving the suspended workspace's pre-existing notice untouched.
    await quota_service.set_excess_date(session, test_user.id, None)
    await notification_service.quota_changed(session, test_user.id)
    await session.commit()

    active_still_open = await session.scalar(
        select(func.count())
        .select_from(Notification)
        .where(
            Notification.workspace_id == active_id,
            Notification.kind == notification_service.QUOTA_EXCESS,
            Notification.resolved_at.is_(None),
        )
    )
    suspended_note = await session.get(Notification, preexisting_id, populate_existing=True)
    assert active_still_open == 0
    assert suspended_note is not None and suspended_note.resolved_at is None


async def test_closing_changed_skips_suspended_workspace_and_updates_active(
    session, test_user, test_workspace, monkeypatch
):
    """`notification_service.closing_changed` writes and resolves `account_closing`
    notices only in active workspaces, leaving suspended workspaces (both member
    and managed) untouched (ADR 0052, ADR 0059)."""
    monkeypatch.setattr(get_settings(), "managed_instance", True)
    other = await workspace_service.create_workspace(
        session, name="Active Closing Target", creator=test_user, seed_defaults=False
    )
    managed_suspended = Workspace(
        name="Managed Account-Suspended",
        created_by_user_id=test_user.id,
        managed_by_user_id=test_user.id,
        account_suspended_at=datetime.now(timezone.utc),
    )
    session.add(managed_suspended)
    await session.flush()

    now = datetime.now(timezone.utc)
    # Pre-existing open closing notice on the admin-suspended workspace must not
    # be touched or resolved when closing_changed runs.
    preexisting = Notification(
        workspace_id=test_workspace.id,
        user_id=test_user.id,
        kind=notification_service.ACCOUNT_CLOSING,
        dedup_key=f"{notification_service.ACCOUNT_CLOSING}:old",
        data={"closing_on": (app_today() + timedelta(days=1)).isoformat()},
        notified_at=now - timedelta(days=1),
    )
    session.add(preexisting)
    test_workspace.status = "suspended"
    test_user.closing_on = app_today() + timedelta(days=7)
    await session.commit()

    preexisting_id = preexisting.id
    suspended_id, active_id, managed_id = test_workspace.id, other.id, managed_suspended.id

    await notification_service.closing_changed(session, test_user.id)
    await session.commit()

    active_open = (
        await session.scalars(
            select(Notification).where(
                Notification.workspace_id == active_id,
                Notification.kind == notification_service.ACCOUNT_CLOSING,
                Notification.resolved_at.is_(None),
            )
        )
    ).all()
    suspended_all = (
        await session.scalars(
            select(Notification).where(Notification.workspace_id == suspended_id)
        )
    ).all()
    managed_all = (
        await session.scalars(
            select(Notification).where(Notification.workspace_id == managed_id)
        )
    ).all()
    assert len(active_open) == 1
    assert [(n.id, n.resolved_at) for n in suspended_all] == [(preexisting_id, None)]
    assert managed_all == []

    # Clearing closing_on resolves the active workspace's notice while still
    # leaving suspended workspaces untouched.
    test_user.closing_on = None
    await session.commit()
    await notification_service.closing_changed(session, test_user.id)
    await session.commit()

    active_still_open = await session.scalar(
        select(func.count())
        .select_from(Notification)
        .where(
            Notification.workspace_id == active_id,
            Notification.kind == notification_service.ACCOUNT_CLOSING,
            Notification.resolved_at.is_(None),
        )
    )
    suspended_note = await session.get(Notification, preexisting_id, populate_existing=True)
    managed_after = await session.scalar(
        select(func.count()).select_from(Notification).where(Notification.workspace_id == managed_id)
    )
    assert active_still_open == 0
    assert suspended_note is not None and suspended_note.resolved_at is None
    assert managed_after == 0


# --- document extraction & agent knowledge ingest ---------------------------


@pytest.mark.parametrize("status,ran", [("suspended", False), ("active", True)])
async def test_document_extraction_skips_suspended_workspace(
    session, test_user, test_workspace, status, ran, monkeypatch
):
    async def no_probe(*_args, **_kwargs):
        return None

    monkeypatch.setattr("app.services.document_ai_capabilities.ollama_vision", no_probe)
    store = MemoryStorage()
    await turn_on(session, test_workspace, test_user)
    with patch.object(document_extraction_service, "get_storage_provider", return_value=store):
        extraction = await document_extraction_service.create_extraction(
            session,
            test_workspace.id,
            test_user.id,
            kind="statement",
            filename="statement.pdf",
            content=text_pdf(STATEMENT_LINES),
        )
    extraction_id = extraction.id
    test_workspace.status = status
    await session.commit()

    provider = FakeProvider([STATEMENT_ANSWER])
    with (
        patch.object(document_extraction_service, "get_storage_provider", return_value=store),
        patch.object(ai_settings, "build_provider", return_value=provider),
    ):
        await document_extraction_service.run_extraction(session, extraction_id)

    stored = await session.get(DocumentExtraction, extraction_id, populate_existing=True)
    assert stored is not None
    if ran:
        assert len(provider.calls) == 1
        assert stored.status == "done" and stored.result is not None and stored.completed_at is not None
    else:
        assert provider.calls == []
        assert stored.status == "pending" and stored.result is None and stored.completed_at is None


@pytest.mark.parametrize("outcome", ["done", "reader_error", "unexpected_error"])
async def test_document_extraction_suspended_during_llm_writes_nothing(
    session, test_user, test_workspace, outcome, monkeypatch
):
    """Suspended while the LLM reads the document: neither success nor failure
    writes into the suspended workspace."""

    async def no_probe(*_args, **_kwargs):
        return None

    monkeypatch.setattr("app.services.document_ai_capabilities.ollama_vision", no_probe)
    store = MemoryStorage()
    await turn_on(session, test_workspace, test_user)
    with patch.object(document_extraction_service, "get_storage_provider", return_value=store):
        extraction = await document_extraction_service.create_extraction(
            session,
            test_workspace.id,
            test_user.id,
            kind="statement",
            filename="statement.pdf",
            content=text_pdf(STATEMENT_LINES),
        )
    extraction_id = extraction.id
    workspace_id = test_workspace.id

    class _SuspendingProvider(FakeProvider):
        async def chat_stream(self, messages, *, model, tools=None, temperature=0.4, max_tokens=None):
            await _suspend(session, workspace_id)
            await session.commit()
            async for chunk in super().chat_stream(
                messages, model=model, tools=tools, temperature=temperature, max_tokens=max_tokens
            ):
                yield chunk

    error = None
    if outcome == "reader_error":
        error = LLMUnavailableError("model unreachable", status=503)
    elif outcome == "unexpected_error":
        error = RuntimeError("unexpected boom")
    provider = _SuspendingProvider([STATEMENT_ANSWER] if error is None else [], error=error)

    with (
        patch.object(document_extraction_service, "get_storage_provider", return_value=store),
        patch.object(ai_settings, "build_provider", return_value=provider),
    ):
        await document_extraction_service.run_extraction(session, extraction_id)

    stored = await session.get(DocumentExtraction, extraction_id, populate_existing=True)
    assert stored is not None
    assert stored.status == "processing"
    assert stored.result is None
    assert stored.error is None
    assert stored.error_code is None
    assert stored.completed_at is None


async def test_document_extraction_suspended_before_llm_skips_provider(
    session, test_user, test_workspace, monkeypatch
):
    async def no_probe(*_args, **_kwargs):
        return None

    monkeypatch.setattr("app.services.document_ai_capabilities.ollama_vision", no_probe)
    workspace_id = test_workspace.id

    class _SuspendingStorage(MemoryStorage):
        async def download(self, storage_key):
            data = await super().download(storage_key)
            await _suspend(session, workspace_id)
            await session.commit()
            return data

    store = _SuspendingStorage()
    await turn_on(session, test_workspace, test_user)
    with patch.object(document_extraction_service, "get_storage_provider", return_value=store):
        extraction = await document_extraction_service.create_extraction(
            session,
            workspace_id,
            test_user.id,
            kind="statement",
            filename="statement.pdf",
            content=text_pdf(STATEMENT_LINES),
        )
    extraction_id = extraction.id
    provider = FakeProvider([STATEMENT_ANSWER])

    with (
        patch.object(document_extraction_service, "get_storage_provider", return_value=store),
        patch.object(ai_settings, "build_provider", return_value=provider),
    ):
        await document_extraction_service.run_extraction(session, extraction_id)

    assert provider.calls == []
    stored = await session.get(DocumentExtraction, extraction_id, populate_existing=True)
    assert stored is not None
    assert stored.status == "processing" and stored.result is None and stored.completed_at is None


@pytest.mark.parametrize("mode", ["text_chunks", "mixed_text_and_scan", "scanned_batches"])
async def test_document_extraction_suspended_mid_multichunk_stops_subsequent_calls(
    session, test_user, test_workspace, mode, monkeypatch
):
    """When a workspace is suspended after chunk/batch 1, subsequent chunks or
    scanned-page batches must never call the LLM provider and zero DB writes
    occur (ADR 0052)."""
    import io

    from reportlab.pdfgen import canvas

    async def no_probe(*_args, **_kwargs):
        return None

    monkeypatch.setattr("app.services.document_ai_capabilities.ollama_vision", no_probe)
    if mode == "text_chunks":
        monkeypatch.setattr(document_reader, "MAX_CHARS_PER_CHUNK", 100)
        pdf_bytes = text_pdf(STATEMENT_LINES, pages=2)
    elif mode == "mixed_text_and_scan":
        pdf_bytes = text_scan_text_pdf()
    else:
        monkeypatch.setattr(document_reader, "IMAGES_PER_CALL", 1)
        buf = io.BytesIO()
        pdf = canvas.Canvas(buf)
        for _ in range(2):
            pdf.rect(50, 50, 300, 300, fill=1)
            pdf.showPage()
        pdf.save()
        pdf_bytes = buf.getvalue()

    store = MemoryStorage()
    await turn_on(session, test_workspace, test_user)
    with patch.object(document_extraction_service, "get_storage_provider", return_value=store):
        extraction = await document_extraction_service.create_extraction(
            session,
            test_workspace.id,
            test_user.id,
            kind="statement",
            filename="multichunk.pdf",
            content=pdf_bytes,
        )
    extraction_id = extraction.id
    workspace_id = test_workspace.id
    maker = async_sessionmaker(session.bind, expire_on_commit=False)

    class _SuspendAfterFirstChunkProvider(FakeProvider):
        async def chat_stream(self, messages, *, model, tools=None, temperature=0.4, max_tokens=None):
            async for chunk in super().chat_stream(
                messages, model=model, tools=tools, temperature=temperature, max_tokens=max_tokens
            ):
                yield chunk
            if len(self.calls) == 1:
                async with maker() as admin_session:
                    await _suspend(admin_session, workspace_id)
                    await admin_session.commit()

    provider = _SuspendAfterFirstChunkProvider([STATEMENT_ANSWER, STATEMENT_ANSWER, STATEMENT_ANSWER])
    with (
        patch.object(document_extraction_service, "get_storage_provider", return_value=store),
        patch.object(ai_settings, "build_provider", return_value=provider),
    ):
        await document_extraction_service.run_extraction(session, extraction_id)

    assert len(provider.calls) == 1
    stored = await session.get(DocumentExtraction, extraction_id, populate_existing=True)
    assert stored is not None
    assert stored.status == "processing"
    assert stored.result is None
    assert stored.error is None
    assert stored.error_code is None
    assert stored.completed_at is None


async def test_document_extraction_get_does_not_mark_timeout_when_suspended(
    session, test_user, test_workspace, monkeypatch
):
    async def no_probe(*_args, **_kwargs):
        return None

    monkeypatch.setattr("app.services.document_ai_capabilities.ollama_vision", no_probe)
    store = MemoryStorage()
    await turn_on(session, test_workspace, test_user)
    with patch.object(document_extraction_service, "get_storage_provider", return_value=store):
        extraction = await document_extraction_service.create_extraction(
            session,
            test_workspace.id,
            test_user.id,
            kind="statement",
            filename="statement.pdf",
            content=text_pdf(STATEMENT_LINES),
        )
    extraction.updated_at = datetime.now(timezone.utc) - timedelta(hours=1)
    test_workspace.status = "suspended"
    await session.commit()

    found = await document_extraction_service.get_extraction(session, test_workspace.id, extraction.id)
    assert found is not None
    assert found.status == "pending" and found.error_code is None


@pytest.mark.parametrize("status,ran", [("suspended", False), ("active", True)])
async def test_knowledge_ingest_skips_suspended_workspace(
    session, test_user, test_workspace, status, ran, tmp_path, monkeypatch
):
    monkeypatch.setattr(get_agent_settings(), "knowledge_storage_path", str(tmp_path))
    agent = Agent(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Budget Bot",
        system_prompt="Help.",
    )
    session.add(agent)
    await session.commit()

    doc = await knowledge_service.upload_doc(
        session,
        agent_id=agent.id,
        user_id=test_user.id,
        filename="notes.txt",
        mime="text/plain",
        payload=b"hello world",
    )
    test_workspace.status = status
    await session.commit()

    embed_calls = 0

    async def fake_embed(chunks):
        nonlocal embed_calls
        embed_calls += 1
        return [[0.0] * 1536 for _ in chunks], "fake-model"

    monkeypatch.setattr(
        "app.agents.services.chunking.chunks_from_upload",
        lambda payload, mime, title: ["chunk-1", "chunk-2"],
    )
    monkeypatch.setattr("app.agents.services.embedding.embed_texts", fake_embed)

    maker = async_sessionmaker(session.bind, expire_on_commit=False)
    result = await _do_ingest(maker, doc.id, agent.id)

    stored_doc = await session.get(KnowledgeDoc, doc.id, populate_existing=True)
    chunk_count = await session.scalar(
        select(func.count()).select_from(KnowledgeChunk).where(KnowledgeChunk.doc_id == doc.id)
    )
    assert stored_doc is not None
    if ran:
        assert result == {"ok": True, "chunks": 2}
        assert embed_calls == 1
        assert stored_doc.status == "ready" and stored_doc.chunk_count == 2
        assert chunk_count == 2
    else:
        assert result == {"ok": False, "reason": "workspace suspended"}
        assert embed_calls == 0
        assert stored_doc.status == "pending" and stored_doc.chunk_count == 0 and stored_doc.error is None
        assert chunk_count == 0


async def test_knowledge_ingest_suspended_before_embedding_skips_embedder(
    session, test_user, test_workspace, tmp_path, monkeypatch
):
    monkeypatch.setattr(get_agent_settings(), "knowledge_storage_path", str(tmp_path))
    agent = Agent(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Budget Bot",
        system_prompt="Help.",
    )
    session.add(agent)
    await session.commit()

    doc = await knowledge_service.upload_doc(
        session,
        agent_id=agent.id,
        user_id=test_user.id,
        filename="notes.txt",
        mime="text/plain",
        payload=b"hello world",
    )
    workspace_id = test_workspace.id
    real_mark_status = knowledge_service.mark_status

    async def mark_then_suspend(s, doc_id, **kwargs):
        res = await real_mark_status(s, doc_id, **kwargs)
        if kwargs.get("status") == "processing":
            await _suspend(s, workspace_id)
            await s.commit()
        return res

    embed_calls = 0

    async def fake_embed(chunks):
        nonlocal embed_calls
        embed_calls += 1
        return [[0.0] * 1536 for _ in chunks], "fake-model"

    monkeypatch.setattr(knowledge_service, "mark_status", mark_then_suspend)
    monkeypatch.setattr(
        "app.agents.services.chunking.chunks_from_upload",
        lambda payload, mime, title: ["chunk-1"],
    )
    monkeypatch.setattr("app.agents.services.embedding.embed_texts", fake_embed)

    maker = async_sessionmaker(session.bind, expire_on_commit=False)
    result = await _do_ingest(maker, doc.id, agent.id)

    assert result == {"ok": False, "reason": "workspace suspended"}
    assert embed_calls == 0
    stored_doc = await session.get(KnowledgeDoc, doc.id, populate_existing=True)
    chunk_count = await session.scalar(
        select(func.count()).select_from(KnowledgeChunk).where(KnowledgeChunk.doc_id == doc.id)
    )
    assert stored_doc is not None and stored_doc.status == "processing" and stored_doc.error is None
    assert chunk_count == 0


@pytest.mark.parametrize("fails", [False, True])
async def test_knowledge_ingest_suspended_during_embedding_writes_nothing(
    session, test_user, test_workspace, fails, tmp_path, monkeypatch
):
    monkeypatch.setattr(get_agent_settings(), "knowledge_storage_path", str(tmp_path))
    agent = Agent(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Budget Bot",
        system_prompt="Help.",
    )
    session.add(agent)
    await session.commit()

    doc = await knowledge_service.upload_doc(
        session,
        agent_id=agent.id,
        user_id=test_user.id,
        filename="notes.txt",
        mime="text/plain",
        payload=b"hello world",
    )
    workspace_id = test_workspace.id
    maker = async_sessionmaker(session.bind, expire_on_commit=False)

    async def suspend_during_embed(chunks):
        async with maker() as admin_session:
            await _suspend(admin_session, workspace_id)
            await admin_session.commit()
        if fails:
            raise RuntimeError("provider 503")
        return [[0.0] * 1536 for _ in chunks], "fake-model"

    monkeypatch.setattr(
        "app.agents.services.chunking.chunks_from_upload",
        lambda payload, mime, title: ["chunk-1", "chunk-2"],
    )
    monkeypatch.setattr("app.agents.services.embedding.embed_texts", suspend_during_embed)

    result = await _do_ingest(maker, doc.id, agent.id)

    assert result == {"ok": False, "reason": "workspace suspended"}
    stored_doc = await session.get(KnowledgeDoc, doc.id, populate_existing=True)
    chunk_count = await session.scalar(
        select(func.count()).select_from(KnowledgeChunk).where(KnowledgeChunk.doc_id == doc.id)
    )
    assert stored_doc is not None
    assert stored_doc.status == "processing"
    assert stored_doc.chunk_count == 0
    assert stored_doc.error is None
    assert chunk_count == 0

