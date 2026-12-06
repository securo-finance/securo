"""The operator closes an account on a managed instance: schedule, then delete (#1974, ADR 0059)."""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

import bcrypt
import pytest
from httpx import AsyncClient
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.core.config import get_settings
from app.models.access_token import AccessToken
from app.models.account import Account
from app.models.admin_access_log import AdminAccessLog, AdminAccessLogViewer
from app.models.bank_connection import BankConnection
from app.models.invoice import Invoice, InvoiceSettings
from app.models.notification import Notification
from app.models.plugin_connection import PluginConnection
from app.models.transaction import Transaction
from app.models.transaction_attachment import TransactionAttachment
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from app.services import (
    account_closing_service,
    backup_service,
    invoice_logo_service,
    notification_service,
    user_removal_service,
)
from app.services.workspace_status_service import CLOSING_DETAIL
from mcp_server.auth import CallContext

TOKEN = "operator-secret-token"


@pytest.fixture
def managed(monkeypatch):
    monkeypatch.setattr(get_settings(), "managed_instance", True)


@pytest.fixture(autouse=True)
def backup_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(backup_service, "BACKUP_STORAGE_PATH", tmp_path)
    return tmp_path


@pytest.fixture
def operator(monkeypatch):
    monkeypatch.setattr(get_settings(), "operator_token", SecretStr(TOKEN))
    return {"Authorization": f"Bearer {TOKEN}"}


def _closing(user_id) -> str:
    return f"/api/operator/accounts/{user_id}/closing"


def _close(user_id) -> str:
    return f"/api/operator/accounts/{user_id}/close"


async def _schedule(
    client: AsyncClient, operator: dict, user_id, on: date, reason: str = "Contract ended"
):
    return await client.put(
        _closing(user_id), json={"closing_on": on.isoformat(), "reason": reason}, headers=operator
    )


async def _cancel(client: AsyncClient, operator: dict, user_id, reason: str = "Customer stays"):
    return await client.request(
        "DELETE", _closing(user_id), json={"reason": reason}, headers=operator
    )


def _days_later(days: int):
    """Move the closing service's calendar forward."""
    return patch.object(
        account_closing_service, "app_today", lambda: app_today() + timedelta(days=days)
    )


async def _person(session: AsyncSession, email: str) -> User:
    user = User(
        id=uuid.uuid4(),
        email=email,
        hashed_password=bcrypt.hashpw(b"pass12345", bcrypt.gensalt()).decode(),
        is_active=True,
        is_superuser=False,
        is_verified=True,
        preferences={"currency_display": "BRL"},
    )
    session.add(user)
    await session.flush()
    return user


async def _workspace(session: AsyncSession, name: str, members: dict[User, str]) -> Workspace:
    creator = next(iter(members))
    workspace = Workspace(
        id=uuid.uuid4(),
        name=name,
        kind="personal",
        created_by_user_id=creator.id,
        default_currency="BRL",
    )
    session.add(workspace)
    await session.flush()
    for user, role in members.items():
        session.add(
            WorkspaceMember(id=uuid.uuid4(), workspace_id=workspace.id, user_id=user.id, role=role)
        )
    await session.commit()
    return workspace


async def _count(session: AsyncSession, model, *where) -> int:
    return int(await session.scalar(select(func.count()).select_from(model).where(*where)) or 0)


async def _log(session: AsyncSession, action: str) -> list[AdminAccessLog]:
    session.expunge_all()
    return list(
        await session.scalars(select(AdminAccessLog).where(AdminAccessLog.action == action))
    )


# --- Who reaches the routes ---------------------------------------------------------


@pytest.mark.asyncio
async def test_with_the_switch_off_the_routes_do_not_exist(
    operator, client: AsyncClient, test_user: User
):
    assert (await _schedule(client, operator, test_user.id, app_today())).status_code == 404
    assert (await _cancel(client, operator, test_user.id)).status_code == 404
    resp = await client.post(_close(test_user.id), json={"reason": "x"}, headers=operator)
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_an_instance_superuser_is_refused(
    managed,
    operator,
    client: AsyncClient,
    session: AsyncSession,
    test_user: User,
    admin_auth_headers,
):
    resp = await client.put(
        _closing(test_user.id),
        json={"closing_on": app_today().isoformat(), "reason": "x"},
        headers=admin_auth_headers,
    )
    assert resp.status_code == 403
    await session.refresh(test_user)
    assert test_user.closing_on is None


# --- Scheduling -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_scheduling_sets_the_day_and_leaves_a_record(
    managed, operator, client: AsyncClient, session: AsyncSession, test_user: User
):
    day = app_today() + timedelta(days=30)
    resp = await _schedule(client, operator, test_user.id, day)
    assert resp.status_code == 200, resp.text
    assert resp.json() == {
        "user_id": str(test_user.id),
        "closing_on": day.isoformat(),
        "workspaces_to_settle": [],
    }
    await session.refresh(test_user)
    assert test_user.closing_on == day
    [entry] = await _log(session, account_closing_service.SCHEDULE)
    assert entry.reason == "Contract ended"
    assert entry.actor_email == "operator"
    assert entry.changes == {"closing_on": {"from": None, "to": day.isoformat()}}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body", [{"closing_on": "2099-01-01"}, {"closing_on": "2099-01-01", "reason": ""}]
)
async def test_scheduling_needs_a_reason(
    managed, operator, client: AsyncClient, session: AsyncSession, test_user: User, body
):
    resp = await client.put(_closing(test_user.id), json=body, headers=operator)
    assert resp.status_code == 422
    await session.refresh(test_user)
    assert test_user.closing_on is None


@pytest.mark.asyncio
async def test_a_past_day_is_refused(
    managed, operator, client: AsyncClient, session: AsyncSession, test_user: User
):
    resp = await _schedule(client, operator, test_user.id, app_today() - timedelta(days=1))
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "closing_date_past"


@pytest.mark.asyncio
async def test_an_unknown_account_is_404(managed, operator, client: AsyncClient, clean_db):
    assert (await _schedule(client, operator, uuid.uuid4(), app_today())).status_code == 404


@pytest.mark.asyncio
async def test_while_scheduled_the_account_reads_and_writes_nothing(
    managed,
    operator,
    client: AsyncClient,
    session: AsyncSession,
    test_user: User,
    test_workspace,
    auth_headers,
):
    headers = auth_headers | {"X-Workspace-Id": str(test_workspace.id)}
    assert (
        await _schedule(client, operator, test_user.id, app_today() + timedelta(days=7))
    ).status_code == 200

    me = await client.get("/api/users/me", headers=auth_headers)
    assert me.json()["closing_on"] == (app_today() + timedelta(days=7)).isoformat()
    assert (await client.get("/api/accounts", headers=headers)).status_code == 200
    made = await client.post(
        "/api/accounts",
        json={"name": "Nova", "type": "checking", "currency": "BRL"},
        headers=headers,
    )
    assert made.status_code == 403
    assert made.json()["detail"] == CLOSING_DETAIL

    assert (await _cancel(client, operator, test_user.id)).status_code == 200
    again = await client.post(
        "/api/accounts",
        json={"name": "Nova", "type": "checking", "currency": "BRL"},
        headers=headers,
    )
    assert again.status_code == 201, again.text


@pytest.mark.asyncio
async def test_lifting_a_suspension_leaves_the_closing_hold(
    managed,
    operator,
    client: AsyncClient,
    test_user: User,
    test_workspace,
    auth_headers,
):
    """The operator's suspension (ADR 0060) and the closing (ADR 0059) hold apart."""
    headers = auth_headers | {"X-Workspace-Id": str(test_workspace.id)}
    suspension = f"/api/operator/accounts/{test_user.id}/suspension"
    body = {"name": "Nova", "type": "checking", "currency": "BRL"}

    assert (
        await client.put(suspension, json={"reason": "Unpaid"}, headers=operator)
    ).status_code == 200
    assert (
        await _schedule(client, operator, test_user.id, app_today() + timedelta(days=7))
    ).status_code == 200
    assert (await client.post("/api/accounts", json=body, headers=headers)).status_code == 403

    lifted = await client.request(
        "DELETE", suspension, json={"reason": "Paid"}, headers=operator
    )
    assert lifted.status_code == 200, lifted.text
    still = await client.post("/api/accounts", json=body, headers=headers)
    assert still.status_code == 403
    assert still.json()["detail"] == CLOSING_DETAIL

    assert (await _cancel(client, operator, test_user.id)).status_code == 200
    assert (await client.post("/api/accounts", json=body, headers=headers)).status_code == 201


@pytest.mark.asyncio
async def test_owner_routes_are_held_but_settling_is_not(
    managed,
    operator,
    client: AsyncClient,
    session: AsyncSession,
    test_user: User,
    test_workspace,
    auth_headers,
):
    """The routes that check ownership instead of the write gate hold too (ADR 0059)."""
    other = await _person(session, "partner@example.com")
    session.add(
        WorkspaceMember(
            id=uuid.uuid4(), workspace_id=test_workspace.id, user_id=other.id, role="editor"
        )
    )
    await session.commit()
    base = f"/api/workspaces/{test_workspace.id}"
    assert (
        await _schedule(client, operator, test_user.id, app_today() + timedelta(days=7))
    ).status_code == 200

    refused = [
        await client.post(
            "/api/workspaces",
            json={"name": "Nova", "kind": "business", "self_membership": True},
            headers=auth_headers,
        ),
        await client.patch(base, json={"name": "Renamed"}, headers=auth_headers),
        await client.post(
            f"{base}/invitations",
            json={"email": "friend@example.com", "role": "viewer"},
            headers=auth_headers,
        ),
        await client.post(f"{base}/archive", headers=auth_headers),
    ]
    assert [(r.status_code, r.json()["detail"]) for r in refused] == [
        (403, CLOSING_DETAIL)
    ] * 4

    # Handing the workspace over is how the person settles it.
    handed = await client.patch(
        f"{base}/members/{other.id}", json={"role": "owner"}, headers=auth_headers
    )
    assert handed.status_code == 200, handed.text
    assert handed.json()["role"] == "owner"


def test_mcp_writes_follow_the_same_rule():
    ctx = CallContext(user_id=uuid.uuid4(), role="owner")
    assert ctx.can_write
    ctx.closing = True
    assert not ctx.can_write


async def _closing_notices(session: AsyncSession) -> list[Notification]:
    session.expunge_all()
    rows = await session.execute(
        select(Notification).where(Notification.kind == notification_service.ACCOUNT_CLOSING)
    )
    return sorted(rows.scalars(), key=lambda row: str(row.workspace_id))


@pytest.mark.asyncio
async def test_the_person_is_told_the_day_in_every_workspace_they_are_in(
    managed, operator, client: AsyncClient, session: AsyncSession, clean_db
):
    person = await _person(session, "closing@example.com")
    other = await _person(session, "other@example.com")
    own = await _workspace(session, "Own", {person: "owner"})
    shared = await _workspace(session, "Shared", {other: "owner", person: "viewer"})
    day = app_today() + timedelta(days=10)

    assert (await _schedule(client, operator, person.id, day)).status_code == 200
    notices = await _closing_notices(session)
    # Their own and the one where they only read; `_person` may have made a personal one too.
    assert {n.user_id for n in notices} == {person.id}
    assert {own.id, shared.id} <= {n.workspace_id for n in notices}
    assert all(n.data["closing_on"] == day.isoformat() and n.resolved_at is None for n in notices)

    # Moved: a notice of its own, the old one over.
    later = day + timedelta(days=5)
    await _schedule(client, operator, person.id, later)
    open_days = {n.data["closing_on"] for n in await _closing_notices(session) if n.resolved_at is None}
    assert open_days == {later.isoformat()}

    # The scheduled check says the same, and the other member hears nothing.
    await notification_service.evaluate_workspace(session, shared.id)
    notices = await _closing_notices(session)
    assert {n.user_id for n in notices} == {person.id}
    assert {n.data["closing_on"] for n in notices if n.resolved_at is None} == {later.isoformat()}

    assert (await _cancel(client, operator, person.id)).status_code == 200
    assert all(n.resolved_at is not None for n in await _closing_notices(session))


@pytest.mark.asyncio
async def test_a_manager_off_the_roster_is_told_too(
    managed, operator, client: AsyncClient, session: AsyncSession, clean_db
):
    person = await _person(session, "manager@example.com")
    owner = await _person(session, "owner@example.com")
    managed_ws = await _workspace(session, "Client", {owner: "owner"})
    managed_ws.managed_by_user_id = person.id
    await session.commit()

    assert (
        await _schedule(client, operator, person.id, app_today() + timedelta(days=5))
    ).status_code == 200
    told = [n for n in await _closing_notices(session) if n.workspace_id == managed_ws.id]
    assert [n.user_id for n in told] == [person.id]

    # The scheduled check agrees.
    await notification_service.evaluate_workspace(session, managed_ws.id)
    told = [n for n in await _closing_notices(session) if n.workspace_id == managed_ws.id]
    assert [(n.user_id, n.resolved_at) for n in told] == [(person.id, None)]


@pytest.mark.asyncio
async def test_a_day_that_comes_back_is_told_again(
    managed, operator, client: AsyncClient, session: AsyncSession, test_user: User, test_workspace
):
    first = app_today() + timedelta(days=10)
    await _schedule(client, operator, test_user.id, first)
    [notice] = [n for n in await _closing_notices(session) if n.workspace_id == test_workspace.id]
    read = await session.get(Notification, notice.id)
    assert read is not None
    read.read_at = read.notified_at
    await session.commit()

    await _schedule(client, operator, test_user.id, first + timedelta(days=3))
    await _schedule(client, operator, test_user.id, first)
    [back] = [
        n
        for n in await _closing_notices(session)
        if n.workspace_id == test_workspace.id and n.data["closing_on"] == first.isoformat()
    ]
    assert back.resolved_at is None
    assert back.read_at is None


@pytest.mark.asyncio
async def test_off_a_managed_instance_nothing_is_told(session: AsyncSession, test_user: User, test_workspace):
    test_user.closing_on = app_today() + timedelta(days=3)
    await session.commit()
    await notification_service.evaluate_workspace(session, test_workspace.id)
    assert await _closing_notices(session) == []


@pytest.mark.asyncio
async def test_undo_clears_the_day_and_leaves_a_record(
    managed, operator, client: AsyncClient, session: AsyncSession, test_user: User
):
    day = app_today() + timedelta(days=3)
    await _schedule(client, operator, test_user.id, day)
    resp = await _cancel(client, operator, test_user.id)
    assert resp.status_code == 200, resp.text
    assert resp.json()["closing_on"] is None
    await session.refresh(test_user)
    assert test_user.closing_on is None
    [entry] = await _log(session, account_closing_service.CANCEL)
    assert entry.reason == "Customer stays"
    assert entry.changes == {"closing_on": {"from": day.isoformat(), "to": None}}


@pytest.mark.asyncio
async def test_undo_without_a_schedule_is_refused(
    managed, operator, client: AsyncClient, test_user: User
):
    resp = await _cancel(client, operator, test_user.id)
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "closing_not_scheduled"


# --- Closing ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_closing_without_a_schedule_is_refused(
    managed, operator, client: AsyncClient, session: AsyncSession, test_user: User
):
    resp = await client.post(_close(test_user.id), json={"reason": "x"}, headers=operator)
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "closing_not_scheduled"
    assert await session.get(User, test_user.id) is not None


@pytest.mark.asyncio
async def test_closing_before_the_day_is_refused(
    managed, operator, client: AsyncClient, session: AsyncSession, test_user: User, test_workspace
):
    await _schedule(client, operator, test_user.id, app_today() + timedelta(days=2))
    with _days_later(1):
        resp = await client.post(_close(test_user.id), json={"reason": "x"}, headers=operator)
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "closing_not_due"
    session.expunge_all()
    assert await session.get(Workspace, test_workspace.id) is not None


@pytest.mark.asyncio
async def test_closing_deletes_what_adr_0047_says_and_keeps_the_rest(
    managed, operator, client: AsyncClient, session: AsyncSession, test_user: User, test_workspace
):
    other = await _person(session, "owner@example.com")
    shared = await _workspace(session, "Shared", {other: "owner", test_user: "editor"})
    # What the person wrote in someone else's workspace stays theirs to keep.
    account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=shared.id,
        name="Joint",
        type="checking",
        balance=Decimal("0"),
        currency="BRL",
    )
    session.add(account)
    await session.flush()
    session.add(
        Transaction(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=shared.id,
            account_id=account.id,
            description="Groceries",
            amount=Decimal("10.00"),
            date=app_today(),
            type="debit",
            currency="BRL",
            source="manual",
        )
    )
    await session.commit()

    await _schedule(client, operator, test_user.id, app_today())
    resp = await client.post(
        _close(test_user.id), json={"reason": "Asked by the customer"}, headers=operator
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["deleted_workspaces"] == [str(test_workspace.id)]

    session.expunge_all()
    assert await session.get(Workspace, test_workspace.id) is None
    assert await session.get(Workspace, shared.id) is not None
    assert await _count(session, Transaction, Transaction.workspace_id == shared.id) == 1
    # The kept rows name the person, so the row stays as a closed shell.
    shell = await session.get(User, test_user.id)
    assert shell is not None and user_removal_service.is_removed(shell)
    assert shell.closing_on is None
    # A second call finds no account.
    again = await client.post(_close(test_user.id), json={"reason": "x"}, headers=operator)
    assert again.status_code == 404


@pytest.mark.asyncio
async def test_the_records_outlive_the_account(
    managed, operator, client: AsyncClient, session: AsyncSession, test_user: User
):
    await _schedule(client, operator, test_user.id, app_today())
    resp = await client.post(
        _close(test_user.id), json={"reason": "Asked by the customer"}, headers=operator
    )
    assert resp.status_code == 200, resp.text
    session.expunge_all()
    assert await session.get(User, test_user.id) is None
    [scheduled] = await _log(session, account_closing_service.SCHEDULE)
    [closed] = await _log(session, account_closing_service.CLOSE)
    assert scheduled.target_email == closed.target_email == "test@example.com"
    assert closed.reason == "Asked by the customer"


@pytest.mark.asyncio
async def test_the_close_record_is_read_by_the_other_owners(
    managed, operator, client: AsyncClient, session: AsyncSession, clean_db
):
    person = await _person(session, "leaving@example.com")
    partner = await _person(session, "partner@example.com")
    await _workspace(session, "Shared", {person: "owner", partner: "owner"})

    await _schedule(client, operator, person.id, app_today())
    resp = await client.post(_close(person.id), json={"reason": "x"}, headers=operator)
    assert resp.status_code == 200, resp.text
    for action in (account_closing_service.SCHEDULE, account_closing_service.CLOSE):
        [entry] = await _log(session, action)
        viewers = await session.scalars(
            select(AdminAccessLogViewer.viewer_id).where(AdminAccessLogViewer.entry_id == entry.id)
        )
        assert partner.id in set(viewers), action


@pytest.mark.asyncio
async def test_other_members_and_no_other_owner_refuse_and_are_named(
    managed, operator, client: AsyncClient, session: AsyncSession, test_user: User, test_workspace
):
    first = await _person(session, "a@example.com")
    second = await _person(session, "b@example.com")
    family = await _workspace(session, "Family", {test_user: "owner", first: "editor"})
    studio = await _workspace(session, "Studio", {test_user: "owner", second: "viewer"})
    expected = sorted(
        [{"id": str(family.id), "name": "Family"}, {"id": str(studio.id), "name": "Studio"}],
        key=lambda w: w["id"],
    )

    scheduled = await _schedule(client, operator, test_user.id, app_today())
    assert sorted(scheduled.json()["workspaces_to_settle"], key=lambda w: w["id"]) == expected

    resp = await client.post(_close(test_user.id), json={"reason": "x"}, headers=operator)
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert detail["code"] == "workspaces_to_settle"
    assert sorted(detail["workspaces"], key=lambda w: w["id"]) == expected
    session.expunge_all()
    assert await session.get(Workspace, test_workspace.id) is not None
    assert await _log(session, account_closing_service.CLOSE) == []


@pytest.mark.asyncio
async def test_outside_access_ends_before_the_rows_go(
    managed, operator, client: AsyncClient, session: AsyncSession, test_user: User, test_workspace
):
    connection = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="test",
        external_id="ext-1",
        institution_name="Bank",
        credentials={"token": "secret"},
        status="active",
    )
    token = AccessToken(
        id=uuid.uuid4(),
        workspace_id=test_workspace.id,
        user_id=test_user.id,
        name="plugin",
        token_prefix="sec_abcdef",
        token_hash="hash",
        scopes=["accounts:read"],
    )
    session.add_all([connection, token])
    await session.flush()
    session.add(
        PluginConnection(
            id=uuid.uuid4(),
            workspace_id=test_workspace.id,
            plugin_id="demo",
            integration="bank",
            name="Demo",
            created_by=test_user.id,
            access_token_id=token.id,
        )
    )
    await session.commit()

    seen = {}
    remove = user_removal_service.remove_user

    async def watching(s, user):
        stored = await s.get(BankConnection, connection.id)
        seen["credentials"], seen["status"] = stored.credentials, stored.status
        seen["revoked"] = (await s.get(AccessToken, token.id)).revoked_at
        await remove(s, user)

    await _schedule(client, operator, test_user.id, app_today())
    with patch.object(user_removal_service, "remove_user", watching):
        resp = await client.post(_close(test_user.id), json={"reason": "x"}, headers=operator)
    assert resp.status_code == 200, resp.text
    assert seen["credentials"] is None
    assert seen["status"] == "disconnected"
    assert seen["revoked"] is not None


@pytest.mark.asyncio
async def test_files_of_the_deleted_workspaces_are_removed(
    managed, operator, client: AsyncClient, session: AsyncSession, test_user: User, test_workspace
):
    account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Wallet",
        type="checking",
        balance=Decimal("0"),
        currency="BRL",
    )
    session.add(account)
    await session.flush()
    transaction = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        description="Receipt",
        amount=Decimal("1.00"),
        date=app_today(),
        type="debit",
        currency="BRL",
        source="manual",
    )
    session.add(transaction)
    await session.flush()
    key = f"{test_workspace.id}/{transaction.id}/a_receipt.pdf"
    session.add(
        TransactionAttachment(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            transaction_id=transaction.id,
            filename="receipt.pdf",
            content_type="application/pdf",
            size=3,
            storage_key=key,
        )
    )
    await session.commit()

    deleted: list[str] = []

    class Storage:
        async def delete(self, storage_key: str) -> None:
            deleted.append(storage_key)

    await _schedule(client, operator, test_user.id, app_today())
    with patch.object(account_closing_service, "get_storage_provider", lambda: Storage()):
        resp = await client.post(_close(test_user.id), json={"reason": "x"}, headers=operator)
    assert resp.status_code == 200, resp.text
    assert deleted == [key]
    assert resp.json()["files_removed"] == 1
    assert resp.json()["files_failed"] == 0


@pytest.mark.asyncio
async def test_logos_frozen_in_issued_invoices_are_removed_too(
    managed, operator, client: AsyncClient, session: AsyncSession, test_user: User, test_workspace
):
    current, older = uuid.uuid4(), uuid.uuid4()
    session.add_all(
        [
            InvoiceSettings(workspace_id=test_workspace.id, logo_id=current),
            Invoice(
                workspace_id=test_workspace.id,
                user_id=test_user.id,
                issue_date=app_today(),
                due_date=app_today() + timedelta(days=30),
                currency="BRL",
                total=Decimal("10.00"),
                snapshot={"issuer": {"logo_id": str(older)}},
            ),
            Invoice(
                workspace_id=test_workspace.id,
                user_id=test_user.id,
                issue_date=app_today(),
                due_date=app_today() + timedelta(days=30),
                currency="BRL",
                total=Decimal("10.00"),
                snapshot={"issuer": {"logo_id": "not-a-uuid"}},
            ),
        ]
    )
    await session.commit()

    deleted: list[str] = []

    class Storage:
        async def delete(self, storage_key: str) -> None:
            deleted.append(storage_key)

    await _schedule(client, operator, test_user.id, app_today())
    with patch.object(account_closing_service, "get_storage_provider", lambda: Storage()):
        resp = await client.post(_close(test_user.id), json={"reason": "x"}, headers=operator)
    assert resp.status_code == 200, resp.text
    expected = {
        invoice_logo_service.storage_key(test_workspace.id, current),
        invoice_logo_service.storage_key(test_workspace.id, older),
    }
    assert expected <= set(deleted)


@pytest.mark.asyncio
async def test_the_reference_and_the_address_are_free_again(
    managed, operator, client: AsyncClient, session: AsyncSession
):
    body = {
        "email": "ana@example.com",
        "external_reference": "crm-0042",
        "workspaces": [{"name": "Casa", "kind": "personal", "default_currency": "BRL"}],
        "first_access": "response",
    }
    opened = await client.post("/api/operator/accounts", json=body, headers=operator)
    assert opened.status_code == 201, opened.text
    user_id = opened.json()["user_id"]

    await _schedule(client, operator, user_id, app_today())
    closed = await client.post(_close(user_id), json={"reason": "x"}, headers=operator)
    assert closed.status_code == 200, closed.text

    reopened = await client.post("/api/operator/accounts", json=body, headers=operator)
    assert reopened.status_code == 201, reopened.text
    assert reopened.json()["created"] is True
    assert reopened.json()["user_id"] != user_id


@pytest.mark.asyncio
async def test_stored_backups_of_the_deleted_workspaces_go_too(
    managed,
    operator,
    client: AsyncClient,
    session: AsyncSession,
    test_user: User,
    auth_headers,
    backup_dir,
):
    run = await client.post("/api/backups/run", json={"content": "both"}, headers=auth_headers)
    assert run.status_code == 200, run.text
    assert len(list(backup_dir.glob("*.zip"))) == 1

    await _schedule(client, operator, test_user.id, app_today())
    resp = await client.post(_close(test_user.id), json={"reason": "x"}, headers=operator)
    assert resp.status_code == 200, resp.text
    assert resp.json()["backups_removed"] == 1
    assert list(backup_dir.glob("*.zip")) == []
