"""Recurring records created from patterns when transactions land (ADR 0076)."""
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import func, inspect, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.models.account import Account
from app.models.bank_connection import BankConnection
from app.models.import_log import ImportLog
from app.models.notification import Notification, NotificationPreference
from app.models.recurring_detection import RecurringDetectionState, RecurringDismissal
from app.models.recurring_transaction import RecurringTransaction
from app.models.transaction import Transaction
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from app.providers.base import AccountData, ConnectionData, TransactionData
from app.schemas.transaction import TransactionImport
from app.services import (
    connection_service,
    import_service,
    notification_service,
    recurring_detection_service,
    recurring_detector_service,
)

pytestmark = pytest.mark.asyncio


# --- Helpers -------------------------------------------------------------------


async def _account(
    session: AsyncSession, user: User, workspace: Workspace, *, type: str = "checking", name: str = "Checking"
) -> Account:
    account = Account(
        id=uuid.uuid4(),
        user_id=user.id,
        workspace_id=workspace.id,
        name=name,
        type=type,
        balance=Decimal("0"),
        currency="BRL",
    )
    session.add(account)
    await session.commit()
    return account


def _monthly(count: int, *, latest_days_ago: int = 5) -> list[date]:
    today = app_today()
    return [today - timedelta(days=latest_days_ago + 30 * i) for i in reversed(range(count))]


async def _charges(
    session: AsyncSession,
    account: Account,
    payee: str,
    amounts: list[str],
    dates: list[date],
    *,
    type: str = "debit",
    import_id: uuid.UUID | None = None,
) -> list[Transaction]:
    rows = []
    for amount, when in zip(amounts, dates, strict=True):
        row = Transaction(
            id=uuid.uuid4(),
            user_id=account.user_id,
            workspace_id=account.workspace_id,
            account_id=account.id,
            description=payee.upper(),
            payee=payee,
            amount=Decimal(amount),
            amount_primary=Decimal(amount),
            currency="BRL",
            date=when,
            effective_date=when,
            type=type,
            source="csv" if import_id else "manual",
            status="posted",
            import_id=import_id,
        )
        session.add(row)
        rows.append(row)
    await session.commit()
    return rows


async def _rent(session: AsyncSession, account: Account) -> None:
    await _charges(session, account, "Imobiliaria Central", ["2500.00"] * 4, _monthly(4))


async def _utility(session: AsyncSession, account: Account) -> None:
    await _charges(
        session, account, "Energia Eletrica SA", ["180.00", "195.50", "172.30", "188.90"], _monthly(4, latest_days_ago=8)
    )


async def _streaming(session: AsyncSession, account: Account) -> None:
    await _charges(session, account, "Streaming Plus", ["39.90"] * 5, _monthly(5, latest_days_ago=2))


async def _supermarket(session: AsyncSession, account: Account) -> None:
    today = app_today()
    # Monthly-ish visits to one place, each a different purchase.
    await _charges(
        session,
        account,
        "Supermercado Bom Preco",
        ["54.20", "312.80", "98.10", "230.00"],
        [today - timedelta(days=days) for days in (93, 63, 33, 3)],
    )
    # And two purchases in one week at another one.
    await _charges(
        session,
        account,
        "Mercado da Esquina",
        ["41.00", "43.50", "40.20", "42.10"],
        [today - timedelta(days=days) for days in (64, 60, 34, 4)],
    )


def _id(row) -> uuid.UUID:
    """A row's id without loading it: a debounced run rolls the session back,
    which expires every row the test holds."""
    return inspect(row).identity[0]


async def _run(
    session: AsyncSession, workspace: Workspace, accounts: list[Account], trigger: str = "first_sync", import_log_id=None
) -> recurring_detection_service.DetectionRun:
    return await recurring_detection_service.detect_and_create_recurring(
        session, _id(workspace), [_id(account) for account in accounts], trigger, import_log_id
    )


async def _records(session: AsyncSession, workspace: Workspace) -> list[RecurringTransaction]:
    return list(
        (
            await session.scalars(
                select(RecurringTransaction)
                .where(RecurringTransaction.workspace_id == _id(workspace))
                .order_by(RecurringTransaction.description)
                .execution_options(populate_existing=True)
            )
        ).all()
    )


async def _notifications(session: AsyncSession, workspace: Workspace) -> list[Notification]:
    return list(
        (
            await session.scalars(
                select(Notification).where(
                    Notification.workspace_id == _id(workspace),
                    Notification.kind == "recurring_detected",
                )
            )
        ).all()
    )


async def _member(session: AsyncSession, workspace: Workspace, email: str, role: str | None) -> User:
    user = User(
        id=uuid.uuid4(), email=email, hashed_password="x", is_active=True, is_superuser=False, is_verified=True
    )
    session.add(user)
    await session.flush()
    if role is not None:
        session.add(WorkspaceMember(id=uuid.uuid4(), workspace_id=workspace.id, user_id=user.id, role=role))
    await session.commit()
    return user


def _recording_queue(queue, session: AsyncSession) -> list[tuple[tuple, bool]]:
    """Each queued run's arguments, and whether the caller's transaction was
    still open when it was queued (it must not be: queued after the commit)."""
    calls: list[tuple[tuple, bool]] = []
    queue.side_effect = lambda *args: calls.append((args, session.in_transaction()))
    return calls


# --- Queued from each entry point ------------------------------------------------


def _bank_provider(transactions: list[TransactionData]) -> AsyncMock:
    provider = AsyncMock()
    provider.refresh_credentials = AsyncMock(return_value={"token": "refreshed"})
    provider.get_accounts = AsyncMock(
        return_value=[
            AccountData(external_id="acc-1", name="Checking", type="checking", balance=Decimal("100"), currency="BRL")
        ]
    )
    provider.get_transactions = AsyncMock(return_value=transactions)
    return provider


def _bank_rows() -> list[TransactionData]:
    return [
        TransactionData(
            external_id=f"tx-{days}", description="STREAMING PLUS", amount=Decimal("39.90"),
            date=app_today() - timedelta(days=days), type="debit", currency="BRL",
        )
        for days in (1, 3)
    ]


async def _synced_rows(session: AsyncSession) -> int:
    """The rows the bank sent (the opening balance a sync adds left out)."""
    return await session.scalar(
        select(func.count()).select_from(Transaction).where(Transaction.external_id.like("tx-%"))
    ) or 0


async def _connection(session: AsyncSession, user: User, workspace: Workspace, *, synced: bool) -> BankConnection:
    connection = BankConnection(
        id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, provider="test",
        external_id=f"ext-{uuid.uuid4().hex[:8]}", institution_name="Bank", credentials={"token": "x"},
        status="active", last_sync_at=datetime.now(timezone.utc) if synced else None,
        created_at=datetime.now(timezone.utc),
    )
    session.add(connection)
    await session.commit()
    return connection


async def _sync(session: AsyncSession, connection: BankConnection, user: User, workspace: Workspace, rows):
    with patch("app.services.connection_service.get_provider", return_value=_bank_provider(rows)), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        return await connection_service.sync_connection(session, connection.id, workspace.id, user.id)


@pytest.mark.parametrize(("synced", "trigger"), [(True, "sync"), (False, "first_sync")])
async def test_sync_connection_queues_a_run_after_its_commit(
    session: AsyncSession, test_user, test_workspace, recurring_detection_queue, synced, trigger
):
    connection = await _connection(session, test_user, test_workspace, synced=synced)
    calls = _recording_queue(recurring_detection_queue, session)

    await _sync(session, connection, test_user, test_workspace, _bank_rows())

    account = await session.scalar(select(Account).where(Account.connection_id == connection.id))
    assert account is not None
    assert [args for args, _ in calls] == [(str(test_workspace.id), [str(account.id)], trigger, None)]
    assert [open_transaction for _, open_transaction in calls] == [False]


async def test_a_sync_without_new_transactions_queues_nothing(
    session: AsyncSession, test_user, test_workspace, recurring_detection_queue
):
    connection = await _connection(session, test_user, test_workspace, synced=True)
    await _sync(session, connection, test_user, test_workspace, [])
    recurring_detection_queue.assert_not_called()


async def test_a_failing_queue_does_not_fail_the_sync(
    session: AsyncSession, test_user, test_workspace, recurring_detection_queue
):
    connection = await _connection(session, test_user, test_workspace, synced=True)
    recurring_detection_queue.side_effect = ConnectionError("broker down")

    synced, _, outcome = await _sync(session, connection, test_user, test_workspace, _bank_rows())

    assert (synced.status, outcome) == ("active", "refreshed")
    recurring_detection_queue.assert_called_once()
    assert await _synced_rows(session) == 2


async def test_the_oauth_callback_is_a_first_sync(
    session: AsyncSession, test_user, test_workspace, recurring_detection_queue
):
    calls = _recording_queue(recurring_detection_queue, session)
    provider = _bank_provider(_bank_rows())
    provider.handle_oauth_callback = AsyncMock(
        return_value=ConnectionData(
            external_id="new-conn", institution_name="Bank", credentials={"token": "x"},
            accounts=[
                AccountData(external_id="acc-1", name="Checking", type="checking",
                            balance=Decimal("100"), currency="BRL"),
            ],
        )
    )
    with patch("app.services.connection_service.get_provider", return_value=provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        connection = await connection_service.handle_oauth_callback(
            session, test_workspace.id, test_user.id, "code", "test", sync_assets=False
        )

    account = await session.scalar(select(Account).where(Account.connection_id == connection.id))
    assert account is not None
    assert [args for args, _ in calls] == [(str(test_workspace.id), [str(account.id)], "first_sync", None)]
    assert [open_transaction for _, open_transaction in calls] == [False]


async def test_the_oauth_callback_survives_a_failing_queue(
    session: AsyncSession, test_user, test_workspace, recurring_detection_queue
):
    recurring_detection_queue.side_effect = RuntimeError("broker down")
    provider = _bank_provider(_bank_rows())
    provider.handle_oauth_callback = AsyncMock(
        return_value=ConnectionData(
            external_id="new-conn", institution_name="Bank", credentials={"token": "x"},
            accounts=[
                AccountData(external_id="acc-1", name="Checking", type="checking",
                            balance=Decimal("100"), currency="BRL"),
            ],
        )
    )
    with patch("app.services.connection_service.get_provider", return_value=provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        connection = await connection_service.handle_oauth_callback(
            session, test_workspace.id, test_user.id, "code", "test", sync_assets=False
        )

    assert connection.status == "active" and connection.last_sync_at is not None
    assert await _synced_rows(session) == 2


def _file_rows(count: int) -> list[TransactionImport]:
    return [
        TransactionImport(
            description=f"PURCHASE {i}", amount=Decimal("10.00") + i, date=app_today() - timedelta(days=i), type="debit"
        )
        for i in range(count)
    ]


async def test_an_import_queues_a_run_with_its_log(
    session: AsyncSession, test_user, test_workspace, recurring_detection_queue
):
    account = await _account(session, test_user, test_workspace)
    calls = _recording_queue(recurring_detection_queue, session)

    imported, _, _, log_id = await import_service.import_transactions(
        session, test_workspace.id, test_user.id, account.id, _file_rows(3), "csv",
        filename="statement.csv", detected_format="csv",
    )

    assert imported == 3
    assert [args for args, _ in calls] == [(str(test_workspace.id), [str(account.id)], "import", str(log_id))]
    assert [open_transaction for _, open_transaction in calls] == [False]


async def test_an_import_survives_a_failing_queue_and_an_empty_one_queues_nothing(
    session: AsyncSession, test_user, test_workspace, recurring_detection_queue
):
    account = await _account(session, test_user, test_workspace)
    recurring_detection_queue.side_effect = ConnectionError("broker down")

    imported, _, _, log_id = await import_service.import_transactions(
        session, test_workspace.id, test_user.id, account.id, _file_rows(2), "csv",
        filename="statement.csv", detected_format="csv",
    )
    assert imported == 2
    assert await session.get(ImportLog, log_id) is not None

    recurring_detection_queue.reset_mock()
    recurring_detection_queue.side_effect = None
    await import_service.import_transactions(
        session, test_workspace.id, test_user.id, account.id, [], "csv",
        filename="empty.csv", detected_format="csv",
    )
    recurring_detection_queue.assert_not_called()


async def test_the_task_name_is_registered():
    from app.tasks import recurring_tasks
    from app.worker import celery_app

    assert "app.tasks.recurring_tasks" in celery_app.conf.include
    assert recurring_tasks.detect_recurring_on_new_transactions.name == (
        "app.tasks.recurring_tasks.detect_recurring_on_new_transactions"
    )


# --- Full and debounced runs -------------------------------------------------------


async def test_a_sync_run_is_debounced_for_a_day_and_a_first_sync_is_not(
    session: AsyncSession, test_user, test_workspace
):
    account = await _account(session, test_user, test_workspace)

    first = await _run(session, test_workspace, [account], "sync")
    second = await _run(session, test_workspace, [account], "sync")
    full = await _run(session, test_workspace, [account], "first_sync")

    assert (first.ran, second.ran, second.skipped, full.ran) == (True, False, "debounced", True)

    state = await session.scalar(
        select(RecurringDetectionState).where(RecurringDetectionState.workspace_id == _id(test_workspace))
    )
    assert state is not None
    state.last_run_at = datetime.now(timezone.utc) - timedelta(hours=25)
    await session.commit()
    assert (await _run(session, test_workspace, [account], "sync")).ran


async def test_a_large_import_runs_in_full_and_a_small_one_is_debounced(
    session: AsyncSession, test_user, test_workspace
):
    account = await _account(session, test_user, test_workspace)
    small, large = (
        ImportLog(
            user_id=test_user.id, workspace_id=test_workspace.id, account_id=account.id,
            filename=f"{count}.csv", format="csv", transaction_count=count,
        )
        for count in (recurring_detection_service.FULL_RUN_MIN_IMPORTED - 1,
                      recurring_detection_service.FULL_RUN_MIN_IMPORTED)
    )
    session.add_all([small, large])
    await session.commit()
    small_id, large_id = small.id, large.id

    assert (await _run(session, test_workspace, [account], "sync")).ran
    assert (await _run(session, test_workspace, [account], "import", small_id)).skipped == "debounced"
    assert (await _run(session, test_workspace, [account], "import", large_id)).ran


# --- What becomes a record -------------------------------------------------------------


async def test_rent_a_variable_utility_and_a_subscription_are_created_and_supermarkets_are_not(
    session: AsyncSession, test_user, test_workspace
):
    account = await _account(session, test_user, test_workspace)
    await _rent(session, account)
    await _utility(session, account)
    await _streaming(session, account)
    await _supermarket(session, account)

    run = await _run(session, test_workspace, [account])

    records = await _records(session, test_workspace)
    assert [record.description for record in records] == [
        "Energia Eletrica SA", "Imobiliaria Central", "Streaming Plus",
    ]
    assert sorted(run.created_ids, key=str) == sorted((record.id for record in records), key=str)
    by_name = {record.description: record for record in records}
    rent = by_name["Imobiliaria Central"]
    assert (rent.amount, rent.currency, rent.type, rent.frequency) == (Decimal("2500.00"), "BRL", "debit", "monthly")
    assert isinstance(rent.amount, Decimal)
    assert by_name["Energia Eletrica SA"].amount == Decimal("184.18")
    for record in records:
        assert record.source == "detected"
        assert record.auto_generate is False
        assert record.workspace_id == test_workspace.id
        assert record.account_id == account.id
        assert record.import_log_id is None
        assert record.next_occurrence >= app_today()
        assert record.start_date == record.next_occurrence


async def test_the_thresholds_live_next_to_the_detector():
    from app.schemas.forecast import CadenceEnum

    detector = recurring_detector_service
    today = date(2026, 12, 7)
    monthly = [today - timedelta(days=5 + 30 * i) for i in reversed(range(4))]
    assert detector.meets_auto_create_thresholds(
        CadenceEnum.MONTHLY, 30.4375, monthly, [Decimal("100")] * 4, today
    )
    # Bi-weekly is not a cadence detected records are made for.
    assert not detector.meets_auto_create_thresholds(
        CadenceEnum.BI_WEEKLY, 14.0, monthly, [Decimal("100")] * 4, today
    )
    # Too few charges, too stale, amounts too far apart, two charges too close.
    assert not detector.meets_auto_create_thresholds(
        CadenceEnum.MONTHLY, 30.4375, monthly[-2:], [Decimal("100")] * 2, today
    )
    assert not detector.meets_auto_create_thresholds(
        CadenceEnum.MONTHLY, 30.4375, monthly, [Decimal("100")] * 4, today + timedelta(days=60)
    )
    assert not detector.meets_auto_create_thresholds(
        CadenceEnum.MONTHLY, 30.4375, monthly, [Decimal("100"), Decimal("100"), Decimal("100"), Decimal("140")], today
    )
    close = [*monthly[:-1], monthly[-2] + timedelta(days=3)]
    assert not detector.meets_auto_create_thresholds(
        CadenceEnum.MONTHLY, 30.4375, sorted(close), [Decimal("100")] * 4, today
    )


async def test_a_pattern_that_matches_a_manual_record_is_not_created_again(
    session: AsyncSession, test_user, test_workspace
):
    account = await _account(session, test_user, test_workspace)
    await _rent(session, account)
    await _streaming(session, account)
    manual = RecurringTransaction(
        user_id=test_user.id, workspace_id=test_workspace.id, account_id=account.id,
        description="Streaming Plus", amount=Decimal("42.00"), currency="BRL", type="debit",
        frequency="monthly", start_date=app_today(), next_occurrence=app_today(),
    )
    session.add(manual)
    await session.commit()

    await _run(session, test_workspace, [account])

    records = await _records(session, test_workspace)
    assert [(record.description, record.source) for record in records] == [
        ("Imobiliaria Central", "detected"), ("Streaming Plus", None),
    ]


async def test_credit_card_accounts_are_skipped(session: AsyncSession, test_user, test_workspace):
    card = await _account(session, test_user, test_workspace, type="credit_card", name="Card")
    await _streaming(session, card)

    run = await _run(session, test_workspace, [card])

    assert run.ran and run.created_ids == []
    assert await _records(session, test_workspace) == []


async def test_only_the_accounts_that_got_transactions_are_read(session: AsyncSession, test_user, test_workspace):
    synced = await _account(session, test_user, test_workspace)
    other = await _account(session, test_user, test_workspace, name="Savings")
    await _streaming(session, other)

    assert (await _run(session, test_workspace, [synced])).created_ids == []


# --- Dismissal and undo ------------------------------------------------------------------


async def test_deleting_a_detected_record_dismisses_its_pattern(
    session: AsyncSession, client: AsyncClient, auth_headers, test_user, test_workspace
):
    account = await _account(session, test_user, test_workspace)
    await _streaming(session, account)
    await _run(session, test_workspace, [account])
    [record] = await _records(session, test_workspace)

    response = await client.delete(f"/api/recurring-transactions/{record.id}", headers=auth_headers)
    assert response.status_code == 204

    dismissals = (await session.scalars(select(RecurringDismissal))).all()
    assert [(row.workspace_id, row.merchant_key, row.direction) for row in dismissals] == [
        (test_workspace.id, "streamingplus", "debit")
    ]
    await _run(session, test_workspace, [account])
    assert await _records(session, test_workspace) == []


async def test_deleting_a_manual_record_dismisses_nothing(
    session: AsyncSession, client: AsyncClient, auth_headers, test_user, test_workspace
):
    account = await _account(session, test_user, test_workspace)
    manual = RecurringTransaction(
        user_id=test_user.id, workspace_id=test_workspace.id, account_id=account.id,
        description="Streaming Plus", amount=Decimal("39.90"), currency="BRL", type="debit",
        frequency="monthly", start_date=app_today(), next_occurrence=app_today(),
    )
    session.add(manual)
    await session.commit()

    response = await client.delete(f"/api/recurring-transactions/{manual.id}", headers=auth_headers)

    assert response.status_code == 204
    assert (await session.scalars(select(RecurringDismissal))).all() == []


async def test_undoing_an_import_removes_only_what_it_alone_supports(
    session: AsyncSession, client: AsyncClient, auth_headers, test_user, test_workspace
):
    account = await _account(session, test_user, test_workspace)
    log = ImportLog(
        user_id=test_user.id, workspace_id=test_workspace.id, account_id=account.id,
        filename="statement.csv", format="csv", transaction_count=6,
    )
    session.add(log)
    await session.commit()
    dates = _monthly(4)
    # Only the import shows the gym.
    await _charges(session, account, "Academia Forte", ["99.00"] * 4, dates, import_id=log.id)
    # The rent is in the books already; the import adds its oldest charge.
    await _charges(session, account, "Imobiliaria Central", ["2500.00"] * 3, dates[1:])
    await _charges(session, account, "Imobiliaria Central", ["2500.00"], dates[:1], import_id=log.id)

    run = await _run(session, test_workspace, [account], "import", log.id)
    records = await _records(session, test_workspace)
    assert [(record.description, record.import_log_id) for record in records] == [
        ("Academia Forte", log.id), ("Imobiliaria Central", log.id),
    ]
    assert len(run.created_ids) == 2

    response = await client.delete(f"/api/import-logs/{log.id}", headers=auth_headers)
    assert response.status_code == 204

    records = await _records(session, test_workspace)
    assert [(record.description, record.import_log_id) for record in records] == [("Imobiliaria Central", None)]
    assert (await session.scalars(select(RecurringDismissal))).all() == []
    assert await session.scalar(select(ImportLog.id).where(ImportLog.id == log.id)) is None


# --- Idempotency -------------------------------------------------------------------------


async def test_two_runs_create_one_set_and_one_notification(session: AsyncSession, test_user, test_workspace):
    account = await _account(session, test_user, test_workspace)
    await _rent(session, account)
    await _streaming(session, account)

    first = await _run(session, test_workspace, [account])
    second = await _run(session, test_workspace, [account])

    assert len(first.created_ids) == 2 and second.created_ids == []
    assert len(await _records(session, test_workspace)) == 2
    assert len(await _notifications(session, test_workspace)) == 1


async def test_a_run_that_races_past_the_check_still_creates_one_set(
    session: AsyncSession, test_user, test_workspace
):
    """Two runs that both read before either wrote: the unique constraint
    keeps the second one's records out, and it tells nobody."""
    account = await _account(session, test_user, test_workspace)
    await _rent(session, account)
    await _streaming(session, account)
    await _run(session, test_workspace, [account])

    with patch.object(recurring_detection_service, "matches_record", return_value=False):
        racing = await _run(session, test_workspace, [account])

    assert racing.ran and racing.created_ids == []
    assert len(await _records(session, test_workspace)) == 2
    assert len(await _notifications(session, test_workspace)) == 1


# --- Notification ------------------------------------------------------------------------


async def test_a_run_tells_who_can_write_once(session: AsyncSession, test_user, test_workspace):
    editor = await _member(session, test_workspace, "editor@example.com", "editor")
    viewer = await _member(session, test_workspace, "viewer@example.com", "viewer")
    manager = await _member(session, test_workspace, "manager@example.com", None)
    test_workspace.managed_by_user_id = manager.id
    await session.commit()
    account = await _account(session, test_user, test_workspace)
    await _rent(session, account)
    await _streaming(session, account)

    run = await _run(session, test_workspace, [account])

    rows = await _notifications(session, test_workspace)
    assert {row.user_id for row in rows} == {test_user.id, editor.id, manager.id}
    assert viewer.id not in {row.user_id for row in rows}
    for row in rows:
        assert row.dedup_key == f"recurring_detected:{run.run_id}"
        assert row.data == {
            "count": 2,
            "recurring_ids": [str(value) for value in run.created_ids],
            "trigger": "first_sync",
            "assistant": True,
        }
        assert row.read_at is None and row.resolved_at is None


async def test_a_run_that_creates_nothing_tells_nobody(session: AsyncSession, test_user, test_workspace):
    account = await _account(session, test_user, test_workspace)
    await _supermarket(session, account)

    run = await _run(session, test_workspace, [account])

    assert run.ran and run.created_ids == []
    assert await _notifications(session, test_workspace) == []


async def test_the_wording_follows_whether_the_assistant_is_on(session: AsyncSession, test_user, test_workspace):
    account = await _account(session, test_user, test_workspace)
    await _streaming(session, account)

    with patch("app.agents.config.get_agent_settings", return_value=SimpleNamespace(enabled=False)):
        await _run(session, test_workspace, [account], "import")

    [row] = await _notifications(session, test_workspace)
    assert row.data["assistant"] is False and row.data["trigger"] == "import"


async def test_a_person_who_turned_the_kind_off_does_not_see_it(
    session: AsyncSession, test_user, test_workspace
):
    session.add(
        NotificationPreference(
            workspace_id=test_workspace.id, user_id=test_user.id, kind="recurring_detected",
            channel="in_app", enabled=False,
        )
    )
    await session.commit()
    account = await _account(session, test_user, test_workspace)
    await _streaming(session, account)

    await _run(session, test_workspace, [account])

    items, total = await notification_service.list_for_user(session, test_workspace.id, test_user.id, status="all")
    assert (items, total) == ([], 0)
    assert await notification_service.unread_count(session, test_workspace.id, test_user.id) == 0


async def test_the_notification_reads_back_through_the_api(
    session: AsyncSession, client: AsyncClient, auth_headers, test_user, test_workspace
):
    account = await _account(session, test_user, test_workspace)
    await _streaming(session, account)
    run = await _run(session, test_workspace, [account])

    body = (await client.get("/api/notifications", headers=auth_headers)).json()

    [item] = [item for item in body["items"] if item["kind"] == "recurring_detected"]
    assert item["data"]["recurring_ids"] == [str(value) for value in run.created_ids]
    recurring = (await client.get("/api/recurring-transactions", headers=auth_headers)).json()
    assert [entry["source"] for entry in recurring] == ["detected"]
