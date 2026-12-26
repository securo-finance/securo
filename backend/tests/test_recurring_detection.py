"""Recurring records created from patterns when transactions land (ADR 0077)."""
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, func, inspect, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.models.account import Account
from app.models.bank_connection import BankConnection
from app.models.fx_rate import FxRate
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
    currency: str = "BRL",
    rate: str = "1",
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
            amount_primary=Decimal(amount) * Decimal(rate),
            currency=currency,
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


async def test_an_import_runs_at_once_whatever_its_size(
    session: AsyncSession, test_user, test_workspace
):
    """An import's run is the one that ties its records to its log, so it is
    never left for later, however few rows it brought."""
    account = await _account(session, test_user, test_workspace)
    log = ImportLog(
        user_id=test_user.id, workspace_id=test_workspace.id, account_id=account.id,
        filename="small.csv", format="csv", transaction_count=1,
    )
    session.add(log)
    await session.commit()
    log_id = log.id

    assert (await _run(session, test_workspace, [account], "sync")).ran
    assert (await _run(session, test_workspace, [account], "import", log_id)).ran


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
    # Checking a record that exists, an old last charge is no reason to drop it.
    assert detector.meets_auto_create_thresholds(
        CadenceEnum.MONTHLY, 30.4375, monthly, [Decimal("100")] * 4, today + timedelta(days=60), still_running=False
    )
    assert not detector.meets_auto_create_thresholds(
        CadenceEnum.MONTHLY, 30.4375, monthly[-2:], [Decimal("100")] * 2, today, still_running=False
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


async def test_a_four_weekly_record_stands_for_its_monthly_looking_charges(
    session: AsyncSession, test_user, test_workspace
):
    # A gym billed every 28 days reads as a monthly pattern to the detector;
    # the manual every-4-weeks record already covers it, so none is added.
    account = await _account(session, test_user, test_workspace)
    today = app_today()
    await _charges(
        session, account, "Academia Forte", ["99.90"] * 5,
        [today - timedelta(days=3 + 28 * i) for i in reversed(range(5))],
    )
    manual = RecurringTransaction(
        user_id=test_user.id, workspace_id=test_workspace.id, account_id=account.id,
        description="Academia Forte", amount=Decimal("99.90"), currency="BRL", type="debit",
        frequency="fourweekly", start_date=today, next_occurrence=today,
    )
    session.add(manual)
    await session.commit()

    await _run(session, test_workspace, [account])

    records = await _records(session, test_workspace)
    assert [(record.description, record.frequency, record.source) for record in records] == [
        ("Academia Forte", "fourweekly", None),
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


# --- Waiting accounts and the deferred pass ------------------------------------------


async def _state(session: AsyncSession, workspace: Workspace) -> RecurringDetectionState:
    state = await session.scalar(
        select(RecurringDetectionState)
        .where(RecurringDetectionState.workspace_id == _id(workspace))
        .execution_options(populate_existing=True)
    )
    assert state is not None
    return state


async def _age_window(session: AsyncSession, workspace: Workspace) -> None:
    state = await _state(session, workspace)
    state.last_run_at = datetime.now(timezone.utc) - timedelta(hours=25)
    await session.commit()


class _Engine:
    async def dispose(self):
        return None


async def test_a_debounced_sync_leaves_its_accounts_for_the_deferred_run(
    session: AsyncSession, test_user, test_workspace, recurring_detection_queue
):
    """A sync of another account inside the window is not lost: its account
    waits in the state, the hourly pass queues a deferred run once the window
    is over, and that run reads it."""
    first = await _account(session, test_user, test_workspace)
    second = await _account(session, test_user, test_workspace, name="Savings")
    await _streaming(session, second)

    assert (await _run(session, test_workspace, [first], "sync")).ran
    waiting = await _run(session, test_workspace, [second], "sync")
    assert (waiting.ran, waiting.skipped) == (False, "debounced")
    assert (await _state(session, test_workspace)).pending_account_ids == [str(_id(second))]
    assert await _records(session, test_workspace) == []

    from app.tasks import recurring_tasks

    maker = lambda: (_Engine(), lambda: session)  # noqa: E731
    with patch.object(recurring_tasks, "_make_session_maker", maker):
        # Still inside the window: nothing is queued yet.
        assert await recurring_tasks._queue_deferred() == 0
        await _age_window(session, test_workspace)
        assert await recurring_tasks._queue_deferred() == 1
    [call] = recurring_detection_queue.call_args_list
    assert call.args == (str(test_workspace.id), [], "deferred", None)

    deferred = await _run(session, test_workspace, [], "deferred")

    assert deferred.ran and len(deferred.created_ids) == 1
    assert [record.description for record in await _records(session, test_workspace)] == ["Streaming Plus"]
    assert (await _state(session, test_workspace)).pending_account_ids is None

    await _age_window(session, test_workspace)
    assert (await _run(session, test_workspace, [], "deferred")).skipped == "nothing_pending"


async def test_a_run_reads_the_accounts_earlier_syncs_left_waiting(
    session: AsyncSession, test_user, test_workspace
):
    first = await _account(session, test_user, test_workspace)
    second = await _account(session, test_user, test_workspace, name="Savings")
    await _streaming(session, second)
    await _run(session, test_workspace, [first], "sync")
    await _run(session, test_workspace, [second], "sync")

    run = await _run(session, test_workspace, [first], "first_sync")

    assert len(run.created_ids) == 1
    assert (await _state(session, test_workspace)).pending_account_ids is None


# --- Races with an undo and a deletion ----------------------------------------------------


async def test_a_run_for_an_undone_import_writes_nothing(session: AsyncSession, test_user, test_workspace):
    account = await _account(session, test_user, test_workspace)
    await _streaming(session, account)

    run = await _run(session, test_workspace, [account], "import", uuid.uuid4())

    assert (run.ran, run.skipped) == (False, "import_undone")
    assert await _records(session, test_workspace) == []


async def test_deleting_a_detected_record_takes_the_detection_state(
    session: AsyncSession, client: AsyncClient, auth_headers, test_user, test_workspace
):
    """The deletion and a run both hold the workspace's state row until they
    commit, so a run never reads the dismissals from before the deletion and
    writes the record back after it."""
    account = await _account(session, test_user, test_workspace)
    await _streaming(session, account)
    await _run(session, test_workspace, [account])
    await session.execute(
        delete(RecurringDetectionState).where(RecurringDetectionState.workspace_id == _id(test_workspace))
    )
    await session.commit()
    [record] = await _records(session, test_workspace)

    locked = []
    real = recurring_detection_service.lock_state

    async def recording(session_, workspace_id):
        locked.append(workspace_id)
        return await real(session_, workspace_id)

    with patch.object(recurring_detection_service, "lock_state", recording):
        response = await client.delete(f"/api/recurring-transactions/{record.id}", headers=auth_headers)

    assert response.status_code == 204
    assert locked == [test_workspace.id]
    assert (await _state(session, test_workspace)).workspace_id == test_workspace.id


async def test_undoing_an_import_keeps_nothing_for_the_same_merchant_on_another_account(
    session: AsyncSession, client: AsyncClient, auth_headers, test_user, test_workspace
):
    """Another account's charges at the same merchant, at another price, do
    not hold a record the import alone made."""
    account = await _account(session, test_user, test_workspace)
    other = await _account(session, test_user, test_workspace, name="Savings")
    log = ImportLog(
        user_id=test_user.id, workspace_id=test_workspace.id, account_id=account.id,
        filename="statement.csv", format="csv", transaction_count=4,
    )
    session.add(log)
    await session.commit()
    await _charges(session, account, "Academia Forte", ["99.00"] * 4, _monthly(4), import_id=log.id)
    await _charges(session, other, "Academia Forte", ["250.00"] * 4, _monthly(4))
    await _run(session, test_workspace, [account], "import", log.id)
    [record] = await _records(session, test_workspace)
    assert (record.account_id, record.amount) == (account.id, Decimal("99.00"))

    response = await client.delete(f"/api/import-logs/{log.id}", headers=auth_headers)

    assert response.status_code == 204
    assert await _records(session, test_workspace) == []


async def test_a_record_two_imports_hold_goes_with_the_second_undo(
    session: AsyncSession, client: AsyncClient, auth_headers, test_user, test_workspace
):
    """The record is tied to the newer import its latest charges came from,
    even when the older one's run made it. Undoing the older one keeps it,
    since the newer one still holds it; undoing the newer one takes it back."""
    account = await _account(session, test_user, test_workspace)
    first, second = (
        ImportLog(
            user_id=test_user.id, workspace_id=test_workspace.id, account_id=account.id,
            filename=name, format="csv", transaction_count=3,
        )
        for name in ("old.csv", "new.csv")
    )
    session.add_all([first, second])
    await session.commit()
    first_id, second_id = first.id, second.id
    dates = _monthly(6, latest_days_ago=2)
    await _charges(session, account, "Streaming Plus", ["39.90"] * 3, dates[3:], import_id=second_id)
    await _charges(session, account, "Streaming Plus", ["39.90"] * 3, dates[:3], import_id=first_id)
    await _run(session, test_workspace, [account], "import", first_id)
    [record] = await _records(session, test_workspace)
    assert record.import_log_id == second_id

    assert (await client.delete(f"/api/import-logs/{first_id}", headers=auth_headers)).status_code == 204
    [record] = await _records(session, test_workspace)
    assert record.import_log_id == second_id

    assert (await client.delete(f"/api/import-logs/{second_id}", headers=auth_headers)).status_code == 204
    assert await _records(session, test_workspace) == []


def _logs(session: AsyncSession, user: User, workspace: Workspace, account: Account, *names: str) -> list[ImportLog]:
    logs = [
        ImportLog(
            user_id=user.id, workspace_id=workspace.id, account_id=account.id,
            filename=name, format="csv", transaction_count=3,
        )
        for name in names
    ]
    session.add_all(logs)
    return logs


async def test_a_record_is_tied_to_the_import_its_charges_came_from(
    session: AsyncSession, client: AsyncClient, auth_headers, test_user, test_workspace
):
    """Two imports land on one account before the first one's run: the run
    finds a pattern only the second one brought, and ties it to that one."""
    account = await _account(session, test_user, test_workspace)
    first, second = _logs(session, test_user, test_workspace, account, "a.csv", "b.csv")
    await session.commit()
    first_id, second_id = first.id, second.id
    await _charges(session, account, "Academia Forte", ["99.00"] * 4, _monthly(4), import_id=first_id)
    await _charges(
        session, account, "Streaming Plus", ["39.90"] * 4, _monthly(4, latest_days_ago=2), import_id=second_id
    )

    await _run(session, test_workspace, [account], "import", first_id)

    records = await _records(session, test_workspace)
    assert [(row.description, row.import_log_id) for row in records] == [
        ("Academia Forte", first_id), ("Streaming Plus", second_id),
    ]
    assert (await client.delete(f"/api/import-logs/{second_id}", headers=auth_headers)).status_code == 204
    assert [row.description for row in await _records(session, test_workspace)] == ["Academia Forte"]


async def test_any_import_a_kept_record_needed_checks_it_again(
    session: AsyncSession, client: AsyncClient, auth_headers, test_user, test_workspace
):
    """Undoing A leaves one charge from B and two newer ones from C: the
    record is kept, and undoing B (not C) still checks it, since C's two
    charges alone are no monthly bill."""
    account = await _account(session, test_user, test_workspace)
    a, b, c = _logs(session, test_user, test_workspace, account, "a.csv", "b.csv", "c.csv")
    await session.commit()
    a_id, b_id, c_id = a.id, b.id, c.id
    dates = _monthly(6, latest_days_ago=2)
    await _charges(session, account, "Streaming Plus", ["39.90"] * 3, dates[:3], import_id=a_id)
    await _charges(session, account, "Streaming Plus", ["39.90"], dates[3:4], import_id=b_id)
    await _charges(session, account, "Streaming Plus", ["39.90"] * 2, dates[4:], import_id=c_id)
    await _run(session, test_workspace, [account], "import", a_id)
    assert len(await _records(session, test_workspace)) == 1

    assert (await client.delete(f"/api/import-logs/{a_id}", headers=auth_headers)).status_code == 204
    assert len(await _records(session, test_workspace)) == 1

    assert (await client.delete(f"/api/import-logs/{b_id}", headers=auth_headers)).status_code == 204
    assert await _records(session, test_workspace) == []


async def test_undoing_an_import_keeps_another_imports_record_whose_charges_stopped(
    session: AsyncSession, client: AsyncClient, auth_headers, test_user, test_workspace
):
    """A's monthly record whose last charge is now 70 days old is no longer
    new-record material, but undoing B on the same account leaves it."""
    account = await _account(session, test_user, test_workspace)
    a, b = _logs(session, test_user, test_workspace, account, "a.csv", "b.csv")
    await session.commit()
    a_id, b_id = a.id, b.id
    charges = await _charges(session, account, "Academia Forte", ["99.00"] * 4, _monthly(4), import_id=a_id)
    await _run(session, test_workspace, [account], "import", a_id)
    for row in charges:
        row.date -= timedelta(days=65)
        row.effective_date = row.date
    await _charges(session, account, "Padaria Central", ["12.00"], [app_today()], import_id=b_id)

    assert (await client.delete(f"/api/import-logs/{b_id}", headers=auth_headers)).status_code == 204

    [record] = await _records(session, test_workspace)
    assert (record.description, record.import_log_id) == ("Academia Forte", a_id)


async def test_undoing_an_import_keeps_a_semiannual_record_with_a_quarterly_run_inside(
    session: AsyncSession, client: AsyncClient, auth_headers, test_user, test_workspace
):
    """Charges 880, 700, 344, 252 and 160 days ago make a semiannual record;
    its last three alone read as quarterly once recency is lifted, and
    undoing an unrelated import still finds the semiannual pattern."""
    account = await _account(session, test_user, test_workspace)
    a, b = _logs(session, test_user, test_workspace, account, "a.csv", "b.csv")
    await session.commit()
    a_id, b_id = a.id, b.id
    today = app_today()
    dates = [today - timedelta(days=days) for days in (880, 700, 344, 252, 160)]
    await _charges(session, account, "Seguro Auto", ["600.00"] * 5, dates, import_id=a_id)
    await _run(session, test_workspace, [account], "import", a_id)
    [record] = await _records(session, test_workspace)
    assert record.frequency == "semiannual"
    await _charges(session, account, "Padaria Central", ["12.00"], [today], import_id=b_id)

    assert (await client.delete(f"/api/import-logs/{b_id}", headers=auth_headers)).status_code == 204

    assert [row.description for row in await _records(session, test_workspace)] == ["Seguro Auto"]


async def test_undoing_an_import_values_another_currency_at_its_charges_dates(
    session: AsyncSession, client: AsyncClient, auth_headers, test_user, test_workspace
):
    """20 USD charges worth 100 BRL each on their dates still hold a 100 BRL
    record when the rate today is 10."""
    account = await _account(session, test_user, test_workspace)
    [log] = _logs(session, test_user, test_workspace, account, "statement.csv")
    await session.commit()
    log_id = log.id
    await _charges(session, account, "Academia Forte", ["100.00"] * 4, _monthly(4), import_id=log_id)
    await _run(session, test_workspace, [account], "import", log_id)
    usd_dates = _monthly(4, latest_days_ago=3)
    session.add_all(
        [
            FxRate(base_currency="USD", quote_currency="BRL", date=when, rate=Decimal("5"), source="test")
            for when in usd_dates
        ]
        + [FxRate(base_currency="USD", quote_currency="BRL", date=app_today(), rate=Decimal("10"), source="test")]
    )
    await _charges(session, account, "Academia Forte", ["20.00"] * 4, usd_dates, currency="USD", rate="5")

    assert (await client.delete(f"/api/import-logs/{log_id}", headers=auth_headers)).status_code == 204

    [record] = await _records(session, test_workspace)
    assert (record.amount, record.import_log_id) == (Decimal("100.00"), None)


@pytest.mark.parametrize(("usd_amount", "kept"), [("1000.00", False), ("20.00", True)])
async def test_undoing_an_import_compares_another_currency_in_the_records_currency(
    session: AsyncSession, client: AsyncClient, auth_headers, test_user, test_workspace, usd_amount, kept
):
    """A monthly pattern in another currency at the same merchant holds a
    record the import made only when its amount, converted, is in the band:
    1,000 USD (5,000 BRL) does not hold a 100 BRL record, 20 USD does."""
    session.add(
        FxRate(base_currency="USD", quote_currency="BRL", date=app_today(), rate=Decimal("5"), source="test")
    )
    account = await _account(session, test_user, test_workspace)
    log = ImportLog(
        user_id=test_user.id, workspace_id=test_workspace.id, account_id=account.id,
        filename="statement.csv", format="csv", transaction_count=4,
    )
    session.add(log)
    await session.commit()
    await _charges(session, account, "Academia Forte", ["100.00"] * 4, _monthly(4), import_id=log.id)
    await _run(session, test_workspace, [account], "import", log.id)
    [record] = await _records(session, test_workspace)
    assert (record.amount, record.currency) == (Decimal("100.00"), "BRL")
    await _charges(
        session, account, "Academia Forte", [usd_amount] * 4, _monthly(4, latest_days_ago=3),
        currency="USD", rate="5",
    )

    response = await client.delete(f"/api/import-logs/{log.id}", headers=auth_headers)

    assert response.status_code == 204
    records = await _records(session, test_workspace)
    assert [(row.id, row.import_log_id) for row in records] == ([(record.id, None)] if kept else [])


async def test_an_import_run_ties_only_its_own_accounts_records_to_its_log(
    session: AsyncSession, client: AsyncClient, auth_headers, test_user, test_workspace
):
    """A sync left another account waiting when an import runs: the import's
    run reads it too, but what it finds there is not the import's, so undoing
    the import never takes it."""
    imported = await _account(session, test_user, test_workspace)
    synced = await _account(session, test_user, test_workspace, name="Savings")
    await _streaming(session, synced)
    assert (await _run(session, test_workspace, [imported], "sync")).ran
    assert (await _run(session, test_workspace, [synced], "sync")).skipped == "debounced"
    log = ImportLog(
        user_id=test_user.id, workspace_id=test_workspace.id, account_id=imported.id,
        filename="statement.csv", format="csv", transaction_count=4,
    )
    session.add(log)
    await session.commit()
    await _charges(session, imported, "Academia Forte", ["99.00"] * 4, _monthly(4), import_id=log.id)

    await _run(session, test_workspace, [imported], "import", log.id)

    records = await _records(session, test_workspace)
    assert [(row.description, row.account_id, row.import_log_id) for row in records] == [
        ("Academia Forte", imported.id, log.id), ("Streaming Plus", synced.id, None),
    ]
    streaming_id = records[1].id

    # The streaming charges go quiet (stale), so nothing outside the import
    # would hold its record any more.
    with patch.object(recurring_detection_service, "_auto_patterns", AsyncMock(return_value=[])):
        response = await client.delete(f"/api/import-logs/{log.id}", headers=auth_headers)

    assert response.status_code == 204
    assert [row.id for row in await _records(session, test_workspace)] == [streaming_id]


async def test_charges_on_two_accounts_do_not_add_up_to_one_pattern(
    session: AsyncSession, test_user, test_workspace
):
    """Two charges on one account two months apart and one on another in
    between are no monthly bill on either."""
    first = await _account(session, test_user, test_workspace)
    second = await _account(session, test_user, test_workspace, name="Savings")
    today = app_today()
    await _charges(
        session, first, "Streaming Plus", ["39.90"] * 2, [today - timedelta(days=65), today - timedelta(days=5)]
    )
    await _charges(session, second, "Streaming Plus", ["39.90"], [today - timedelta(days=35)])

    run = await _run(session, test_workspace, [first, second])

    assert run.ran and run.created_ids == []
    assert await _records(session, test_workspace) == []


# --- Keys, cadences and amounts ------------------------------------------------------------


async def test_a_long_merchant_key_is_stored_bounded_and_stays_dismissed(
    session: AsyncSession, client: AsyncClient, auth_headers, test_user, test_workspace
):
    account = await _account(session, test_user, test_workspace)
    payee = "Clube " + "abcdefghij" * 30
    await _charges(session, account, payee, ["59.00"] * 4, _monthly(4))

    await _run(session, test_workspace, [account])

    [record] = await _records(session, test_workspace)
    key = record.detected_key
    assert key is not None and len(key) == recurring_detection_service.KEY_MAX_LENGTH and "#" in key
    assert key == recurring_detection_service.pattern_key(payee)

    response = await client.delete(f"/api/recurring-transactions/{record.id}", headers=auth_headers)
    assert response.status_code == 204
    [dismissal] = (await session.scalars(select(RecurringDismissal))).all()
    assert dismissal.merchant_key == key

    await _run(session, test_workspace, [account])
    assert await _records(session, test_workspace) == []


async def test_a_bounded_key_tells_two_long_keys_with_one_start_apart():
    bounded = recurring_detection_service.bounded_key
    start = "x" * 300
    assert bounded("short") == "short"
    assert bounded(start + "a") != bounded(start + "b")
    assert len(bounded(start + "a")) == recurring_detection_service.KEY_MAX_LENGTH


async def test_a_yearly_bill_seen_twice_is_created(session: AsyncSession, test_user, test_workspace):
    account = await _account(session, test_user, test_workspace)
    today = app_today()
    await _charges(
        session, account, "Seguro Residencial", ["1200.00", "1260.00"],
        [today - timedelta(days=370), today - timedelta(days=5)],
    )
    await _charges(
        session, account, "Anuidade Conselho", ["480.00", "480.00"],
        [today - timedelta(days=187), today - timedelta(days=4)],
    )

    await _run(session, test_workspace, [account])

    records = await _records(session, test_workspace)
    assert [(record.description, record.frequency) for record in records] == [
        ("Anuidade Conselho", "semiannual"), ("Seguro Residencial", "yearly"),
    ]


async def test_the_gate_reads_whole_charges_not_their_counted_parts(
    session: AsyncSession, test_user, test_workspace
):
    """Charges of 100, 200 and 300 whose counted part is 10 each are not one
    bill: a record would repeat the whole charge, which moves too much."""
    account = await _account(session, test_user, test_workspace)
    await _charges(session, account, "Loja Parcelada", ["100.00", "200.00", "300.00", "250.00"], _monthly(4))
    real = recurring_detector_service.amount_in_currency

    async def counted_parts(session_, tx, currency, amount=None):
        if amount is not None:
            return Decimal("10.00")
        return await real(session_, tx, currency)

    with patch.object(recurring_detector_service, "amount_in_currency", counted_parts):
        run = await _run(session, test_workspace, [account])

    assert run.ran and run.created_ids == []


# --- Editing ----------------------------------------------------------------------------------


async def test_editing_a_detected_record_into_another_ones_direction_is_a_conflict(
    session: AsyncSession, client: AsyncClient, auth_headers, test_user, test_workspace
):
    account = await _account(session, test_user, test_workspace)
    rows = [
        RecurringTransaction(
            user_id=test_user.id, workspace_id=test_workspace.id, account_id=account.id,
            description="Streaming Plus", amount=Decimal("39.90"), currency="BRL", type=kind,
            frequency="monthly", start_date=app_today() + timedelta(days=days),
            next_occurrence=app_today() + timedelta(days=days),
            source="detected", detected_key="streamingplus",
        )
        for kind, days in (("debit", 0), ("credit", 1))
    ]
    session.add_all(rows)
    await session.commit()

    response = await client.patch(
        f"/api/recurring-transactions/{rows[1].id}", json={"type": "debit"}, headers=auth_headers
    )

    assert response.status_code == 409, response.text
    assert "detected" in response.json()["detail"]


# --- Backup ---------------------------------------------------------------------------------


async def test_a_restored_detected_record_keeps_its_import(
    session: AsyncSession, client: AsyncClient, auth_headers, test_user, test_workspace, tmp_path, monkeypatch
):
    from app.services import backup_service

    monkeypatch.setattr(backup_service, "BACKUP_STORAGE_PATH", tmp_path)
    account = await _account(session, test_user, test_workspace)
    log = ImportLog(
        user_id=test_user.id, workspace_id=test_workspace.id, account_id=account.id,
        filename="statement.csv", format="csv", transaction_count=4,
    )
    session.add(log)
    await session.commit()
    log_id = log.id
    await _charges(session, account, "Academia Forte", ["99.00"] * 4, _monthly(4), import_id=log_id)
    await _run(session, test_workspace, [account], "import", log_id)

    backup = await client.post("/api/backups/run", json={"content": "both"}, headers=auth_headers)
    assert backup.status_code == 200, backup.text
    restored = await client.post(
        f"/api/backups/{backup.json()['id']}/restore",
        json={"content": "both", "mode": "new_workspace"},
        headers=auth_headers,
    )
    assert restored.status_code == 200, restored.text
    restored_id = uuid.UUID(restored.json()["workspace_id"])

    session.expire_all()
    [record] = (
        await session.scalars(select(RecurringTransaction).where(RecurringTransaction.workspace_id == restored_id))
    ).all()
    restored_log = await session.scalar(select(ImportLog).where(ImportLog.workspace_id == restored_id))
    assert restored_log is not None and restored_log.id != log_id
    assert (record.source, record.import_log_id) == ("detected", restored_log.id)


async def test_a_configuration_restore_keeps_the_link_to_a_live_import(
    session: AsyncSession, client: AsyncClient, auth_headers, test_user, test_workspace, tmp_path, monkeypatch
):
    """Restoring only the configuration into the same workspace leaves its
    import logs in place, so a detected record keeps pointing at its log and
    undoing that import still takes it back."""
    from app.services import backup_service

    monkeypatch.setattr(backup_service, "BACKUP_STORAGE_PATH", tmp_path)
    account = await _account(session, test_user, test_workspace)
    log = ImportLog(
        user_id=test_user.id, workspace_id=test_workspace.id, account_id=account.id,
        filename="statement.csv", format="csv", transaction_count=4,
    )
    session.add(log)
    await session.commit()
    log_id = log.id
    await _charges(session, account, "Academia Forte", ["99.00"] * 4, _monthly(4), import_id=log_id)
    await _run(session, test_workspace, [account], "import", log_id)

    backup = await client.post("/api/backups/run", json={"content": "configuration"}, headers=auth_headers)
    assert backup.status_code == 200, backup.text
    restored = await client.post(
        f"/api/backups/{backup.json()['id']}/restore",
        json={"content": "configuration", "mode": "current_workspace", "confirmation": "RESTORE"},
        headers=auth_headers,
    )
    assert restored.status_code == 200, restored.text

    [record] = await _records(session, test_workspace)
    assert (record.source, record.import_log_id) == ("detected", log_id)

    response = await client.delete(f"/api/import-logs/{log_id}", headers=auth_headers)
    assert response.status_code == 204
    assert await _records(session, test_workspace) == []


async def test_followed_amount_still_deduplicates_detected_pattern(session: AsyncSession, test_user, test_workspace):
    from app.services.recurring_match_service import follow_last_amount
    account = await _account(session, test_user, test_workspace)
    await _streaming(session, account)
    manual = RecurringTransaction(user_id=test_user.id, workspace_id=test_workspace.id,
        account_id=account.id, description="Streaming Plus", amount=Decimal("20.00"), currency="BRL",
        type="debit", frequency="monthly", start_date=app_today(), next_occurrence=app_today(), follow_last_amount=True)
    session.add(manual)
    await session.flush()
    actual = Transaction(user_id=test_user.id, workspace_id=test_workspace.id,
        account_id=account.id, description="Streaming Plus", amount=Decimal("42.00"), currency="BRL",
        date=app_today(), type="debit", source="sync", status="posted", recurring_transaction_id=manual.id)
    session.add(actual)
    await session.flush()
    await follow_last_amount(session, manual, actual)
    await session.commit()
    assert manual.amount == Decimal("42.00")
    await _run(session, test_workspace, [account])
    records = await _records(session, test_workspace)
    assert [(record.description, record.source) for record in records] == [("Streaming Plus", None)]
