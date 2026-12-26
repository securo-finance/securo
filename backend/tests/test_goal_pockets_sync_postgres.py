"""PostgreSQL regression tests for sync account locking and joint connection removal."""

import asyncio
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.models.account import Account
from app.models.account_connection_link import AccountConnectionLink
from app.models.asset import Asset
from app.models.bank_connection import BankConnection
from app.models.credit_card_bill import CreditCardBill
from app.models.group import Group, GroupMember
from app.models.group_settlement import GroupSettlement
from app.models.transaction import Transaction
from app.providers.base import (
    AccountData,
    BillData,
    HoldingData,
    HoldingTradeData,
    TransactionData,
)
from app.providers.market_price import MarketPriceProvider, set_market_price_provider
from app.schemas.asset import MarketSymbolMatch, MarketSymbolQuote
from app.schemas.transaction import TransactionUpdate
from app.services import connection_service, settlement_service
from app.services.connection_service import (
    delete_connection,
    sync_connection,
    unlink_connection,
)
from app.services.transaction_service import delete_transaction, update_transaction

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def session(postgres_sessions):
    async with postgres_sessions() as session:
        yield session
        await session.rollback()


@pytest.fixture
def clean_db(postgres_sessions):
    """Reuse shared fixtures in a fresh per-test PostgreSQL schema."""


async def _backend_pid(db: AsyncSession) -> int:
    pid = await db.scalar(text("SELECT pg_backend_pid()"))
    assert pid is not None
    return int(pid)


async def _wait_for_lock(observer: AsyncSession, pid: int) -> None:
    """Wait until `pid` is blocked on a PostgreSQL lock."""
    async with asyncio.timeout(10):
        while not await observer.scalar(
            text("SELECT cardinality(pg_blocking_pids(:pid)) > 0"), {"pid": pid}
        ):
            await observer.rollback()
            await asyncio.sleep(0.01)


async def _make_connection(
    session: AsyncSession,
    user_id: uuid.UUID,
    workspace_id: uuid.UUID,
    *,
    conn_id: uuid.UUID | None = None,
    external_id: str | None = None,
    last_sync_at: datetime | None = None,
) -> BankConnection:
    conn = BankConnection(
        id=conn_id or uuid.uuid4(),
        user_id=user_id,
        workspace_id=workspace_id,
        provider="pluggy",
        external_id=external_id or f"item-{uuid.uuid4().hex[:8]}",
        institution_name="Slow Bank",
        credentials={"item_id": "item-1"},
        status="active",
        last_sync_at=last_sync_at,
    )
    session.add(conn)
    await session.flush()
    return conn


async def _make_connected_account(
    session: AsyncSession,
    conn: BankConnection,
    *,
    external_id: str,
    name: str,
    account_type: str = "checking",
    balance: Decimal = Decimal("1000.00"),
    last_synced_at: datetime | None = None,
) -> Account:
    account = Account(
        id=uuid.uuid4(),
        user_id=conn.user_id,
        workspace_id=conn.workspace_id,
        connection_id=conn.id,
        external_id=external_id,
        name=name,
        type=account_type,
        balance=balance,
        currency="BRL",
    )
    session.add(account)
    await session.flush()
    session.add(
        AccountConnectionLink(
            id=uuid.uuid4(),
            workspace_id=conn.workspace_id,
            account_id=account.id,
            connection_id=conn.id,
            external_id=external_id,
            status="active",
            is_primary_feed=True,
            last_synced_at=last_synced_at,
        )
    )
    await session.flush()
    return account


def _add_synced_tx(
    session: AsyncSession,
    account: Account,
    *,
    external_id: str,
    description: str,
    amount: Decimal = Decimal("40.00"),
    tx_date: date | None = None,
    status: str = "pending",
) -> Transaction:
    tx = Transaction(
        id=uuid.uuid4(),
        user_id=account.user_id,
        workspace_id=account.workspace_id,
        account_id=account.id,
        source_connection_id=account.connection_id,
        external_id=external_id,
        description=description,
        original_description=description,
        amount=amount,
        currency=account.currency,
        date=tx_date or app_today(),
        type="debit",
        source="sync",
        status=status,
    )
    session.add(tx)
    return tx


async def test_sync_one_checking_account_does_not_block_edits_during_fetch(
    session: AsyncSession, postgres_sessions, test_user, test_workspace
):
    """Editing, ignoring, and deleting transactions must not wait for a slow bank fetch."""
    synced_at = datetime.now(timezone.utc) - timedelta(hours=1)
    conn = await _make_connection(
        session, test_user.id, test_workspace.id, last_sync_at=synced_at
    )
    account = await _make_connected_account(
        session,
        conn,
        external_id="chk-1",
        name="Checking 1",
        last_synced_at=synced_at,
    )
    tx_edit = _add_synced_tx(
        session, account, external_id="tx-edit", description="GROCERY"
    )
    tx_ignore = _add_synced_tx(
        session, account, external_id="tx-ignore", description="CAFE"
    )
    tx_delete = _add_synced_tx(
        session,
        account,
        external_id="tx-delete",
        description="OLD FEE",
        tx_date=app_today() - timedelta(days=30),
        status="posted",
    )
    await session.commit()

    fetching = asyncio.Event()
    release = asyncio.Event()

    async def slow_get_transactions(credentials, external_id, since=None, payee_source="auto"):
        fetching.set()
        await release.wait()
        return [
            TransactionData(
                external_id="tx-edit",
                description="GROCERY",
                amount=Decimal("40.00"),
                date=app_today(),
                type="debit",
                currency="BRL",
                status="posted",
            ),
            TransactionData(
                external_id="tx-ignore",
                description="CAFE",
                amount=Decimal("40.00"),
                date=app_today(),
                type="debit",
                currency="BRL",
                status="posted",
            ),
            TransactionData(
                external_id="tx-new",
                description="NEW ENTRY",
                amount=Decimal("15.00"),
                date=app_today(),
                type="debit",
                currency="BRL",
                status="posted",
            ),
        ]

    provider = AsyncMock()
    provider.rereads_by_date = False
    provider.refresh_credentials = AsyncMock(return_value={"item_id": "item-1"})
    provider.get_institution_logo = AsyncMock(return_value=None)
    provider.get_accounts = AsyncMock(
        return_value=[
            AccountData(
                external_id="chk-1",
                name="Checking 1",
                type="checking",
                balance=Decimal("945.00"),
                currency="BRL",
            )
        ]
    )
    provider.get_bills = AsyncMock(return_value=[])
    provider.get_holdings = AsyncMock(return_value=[])
    provider.get_transactions = AsyncMock(side_effect=slow_get_transactions)
    provider.get_transactions_by_date = AsyncMock(return_value=[])

    with (
        patch("app.services.connection_service.get_provider", return_value=provider),
        patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
    ):
        async with postgres_sessions() as syncer:
            sync_task = asyncio.create_task(
                sync_connection(syncer, conn.id, test_workspace.id, test_user.id)
            )
            try:
                async with asyncio.timeout(10):
                    await fetching.wait()

                # While the bank fetch is still blocked on `release`, edit,
                # ignore, and delete must all complete immediately.
                async with asyncio.timeout(5):
                    async with postgres_sessions() as editor:
                        await update_transaction(
                            editor,
                            tx_edit.id,
                            test_workspace.id,
                            test_user.id,
                            TransactionUpdate(notes="edited while fetching"),
                        )
                        await update_transaction(
                            editor,
                            tx_ignore.id,
                            test_workspace.id,
                            test_user.id,
                            TransactionUpdate(is_ignored=True),
                        )
                        deleted = await delete_transaction(
                            editor,
                            tx_delete.id,
                            test_workspace.id,
                            test_user.id,
                        )
                        assert deleted is True
            finally:
                release.set()
            async with asyncio.timeout(10):
                await sync_task

    async with postgres_sessions() as check:
        edited_row = await check.get(Transaction, tx_edit.id)
        ignored_row = await check.get(Transaction, tx_ignore.id)
        deleted_row = await check.get(Transaction, tx_delete.id)
        new_row = await check.scalar(
            select(Transaction).where(Transaction.external_id == "tx-new")
        )
        assert edited_row is not None
        assert edited_row.notes == "edited while fetching"
        assert edited_row.status == "posted"
        assert ignored_row is not None
        assert ignored_row.is_ignored is True
        assert ignored_row.status == "pending"
        assert deleted_row is None
        assert new_row is not None


async def test_sync_two_checking_accounts_does_not_block_first_account_edit_during_second_fetch(
    session: AsyncSession, postgres_sessions, test_user, test_workspace
):
    """Account 1 must not be locked while sync is still fetching account 2."""
    synced_at = datetime.now(timezone.utc) - timedelta(hours=1)
    conn = await _make_connection(
        session, test_user.id, test_workspace.id, last_sync_at=synced_at
    )
    acc_1 = await _make_connected_account(
        session,
        conn,
        external_id="chk-1",
        name="Checking 1",
        last_synced_at=synced_at,
    )
    acc_2 = await _make_connected_account(
        session,
        conn,
        external_id="chk-2",
        name="Checking 2",
        last_synced_at=synced_at,
    )
    tx_acc_1 = _add_synced_tx(
        session, acc_1, external_id="tx-1", description="ACC1 PURCHASE"
    )
    await session.commit()

    fetched_first = asyncio.Event()
    fetching_second = asyncio.Event()
    release_second = asyncio.Event()

    async def get_transactions(credentials, external_id, since=None, payee_source="auto"):
        if external_id == "chk-1":
            fetched_first.set()
            return [
                TransactionData(
                    external_id="tx-1",
                    description="ACC1 PURCHASE",
                    amount=Decimal("40.00"),
                    date=app_today(),
                    type="debit",
                    currency="BRL",
                    status="posted",
                ),
                TransactionData(
                    external_id="tx-1-new",
                    description="ACC1 NEW",
                    amount=Decimal("10.00"),
                    date=app_today(),
                    type="debit",
                    currency="BRL",
                    status="posted",
                ),
            ]
        fetching_second.set()
        await release_second.wait()
        return [
            TransactionData(
                external_id="tx-2-new",
                description="ACC2 NEW",
                amount=Decimal("20.00"),
                date=app_today(),
                type="debit",
                currency="BRL",
                status="posted",
            ),
        ]

    provider = AsyncMock()
    provider.rereads_by_date = False
    provider.refresh_credentials = AsyncMock(return_value={"item_id": "item-1"})
    provider.get_institution_logo = AsyncMock(return_value=None)
    provider.get_accounts = AsyncMock(
        return_value=[
            AccountData(
                external_id="chk-1",
                name="Checking 1",
                type="checking",
                balance=Decimal("950.00"),
                currency="BRL",
            ),
            AccountData(
                external_id="chk-2",
                name="Checking 2",
                type="checking",
                balance=Decimal("980.00"),
                currency="BRL",
            ),
        ]
    )
    provider.get_bills = AsyncMock(return_value=[])
    provider.get_holdings = AsyncMock(return_value=[])
    provider.get_transactions = AsyncMock(side_effect=get_transactions)
    provider.get_transactions_by_date = AsyncMock(return_value=[])

    with (
        patch("app.services.connection_service.get_provider", return_value=provider),
        patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
    ):
        async with postgres_sessions() as syncer:
            sync_task = asyncio.create_task(
                sync_connection(syncer, conn.id, test_workspace.id, test_user.id)
            )
            try:
                async with asyncio.timeout(10):
                    await fetched_first.wait()
                    await fetching_second.wait()

                # Account 1's fetch has already returned, while account 2's
                # fetch is still in flight; editing account 1 must not block.
                async with asyncio.timeout(5):
                    async with postgres_sessions() as editor:
                        await update_transaction(
                            editor,
                            tx_acc_1.id,
                            test_workspace.id,
                            test_user.id,
                            TransactionUpdate(notes="edited during account 2 fetch"),
                        )
            finally:
                release_second.set()
            async with asyncio.timeout(10):
                await sync_task

    async with postgres_sessions() as check:
        row_1 = await check.get(Transaction, tx_acc_1.id)
        assert row_1 is not None
        assert row_1.notes == "edited during account 2 fetch"
        assert row_1.status == "posted"
        assert (
            await check.scalar(
                select(Transaction.id).where(Transaction.external_id == "tx-1-new")
            )
            is not None
        )
        assert (
            await check.scalar(
                select(Transaction.id).where(Transaction.external_id == "tx-2-new")
            )
            is not None
        )
        assert await check.get(Account, acc_2.id) is not None


async def test_sync_does_not_block_checking_edit_during_bills_and_reread_fetches(
    session: AsyncSession, postgres_sessions, test_user, test_workspace
):
    """Credit-card bill fetches and by-date rereads must also happen before locking accounts."""
    synced_at = datetime.now(timezone.utc) - timedelta(hours=1)
    conn = await _make_connection(
        session, test_user.id, test_workspace.id, last_sync_at=synced_at
    )
    chk = await _make_connected_account(
        session,
        conn,
        external_id="chk-1",
        name="Checking 1",
        last_synced_at=synced_at,
    )
    await _make_connected_account(
        session,
        conn,
        external_id="card-1",
        name="Card 1",
        account_type="credit_card",
        balance=Decimal("100.00"),
        last_synced_at=synced_at,
    )
    old_pending_date = app_today() - timedelta(days=25)
    tx_old_pending = _add_synced_tx(
        session,
        chk,
        external_id="old-pending",
        description="OLD PENDING",
        tx_date=old_pending_date,
        status="pending",
    )
    tx_editable = _add_synced_tx(
        session,
        chk,
        external_id="editable",
        description="EDITABLE",
        status="posted",
    )
    await session.commit()

    in_bills = asyncio.Event()
    release_bills = asyncio.Event()
    in_reread = asyncio.Event()
    release_reread = asyncio.Event()

    async def slow_get_bills(credentials, external_id):
        in_bills.set()
        await release_bills.wait()
        return [
            BillData(
                external_id="bill-1",
                due_date=app_today() + timedelta(days=10),
                total_amount=Decimal("100.00"),
                currency="BRL",
            )
        ]

    async def slow_reread(credentials, external_id, date_from, payee_source="auto"):
        in_reread.set()
        await release_reread.wait()
        return [
            TransactionData(
                external_id="old-pending",
                description="OLD PENDING",
                amount=Decimal("40.00"),
                date=old_pending_date,
                type="debit",
                currency="BRL",
                status="posted",
            )
        ]

    provider = AsyncMock()
    provider.rereads_by_date = True
    provider.refresh_credentials = AsyncMock(return_value={"item_id": "item-1"})
    provider.get_institution_logo = AsyncMock(return_value=None)
    provider.get_accounts = AsyncMock(
        return_value=[
            AccountData(
                external_id="chk-1",
                name="Checking 1",
                type="checking",
                balance=Decimal("920.00"),
                currency="BRL",
            ),
            AccountData(
                external_id="card-1",
                name="Card 1",
                type="credit_card",
                balance=Decimal("100.00"),
                currency="BRL",
            ),
        ]
    )
    provider.get_bills = AsyncMock(side_effect=slow_get_bills)
    provider.get_holdings = AsyncMock(return_value=[])
    provider.get_transactions = AsyncMock(return_value=[])
    provider.get_transactions_by_date = AsyncMock(side_effect=slow_reread)

    with (
        patch("app.services.connection_service.get_provider", return_value=provider),
        patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock),
        patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
        patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
    ):
        async with postgres_sessions() as syncer:
            sync_task = asyncio.create_task(
                sync_connection(syncer, conn.id, test_workspace.id, test_user.id)
            )
            try:
                async with asyncio.timeout(10):
                    await in_reread.wait()
                async with asyncio.timeout(5):
                    async with postgres_sessions() as editor:
                        await update_transaction(
                            editor,
                            tx_editable.id,
                            test_workspace.id,
                            test_user.id,
                            TransactionUpdate(notes="edited during reread"),
                        )
                release_reread.set()

                async with asyncio.timeout(10):
                    await in_bills.wait()
                async with asyncio.timeout(5):
                    async with postgres_sessions() as editor:
                        await update_transaction(
                            editor,
                            tx_editable.id,
                            test_workspace.id,
                            test_user.id,
                            TransactionUpdate(notes="edited during bills"),
                        )
            finally:
                release_reread.set()
                release_bills.set()
            async with asyncio.timeout(10):
                await sync_task

    async with postgres_sessions() as check:
        edited = await check.get(Transaction, tx_editable.id)
        promoted = await check.get(Transaction, tx_old_pending.id)
        bill = await check.scalar(
            select(CreditCardBill).where(CreditCardBill.external_id == "bill-1")
        )
        assert edited is not None and edited.notes == "edited during bills"
        assert promoted is not None and promoted.status == "posted"
        assert bill is not None


@pytest.mark.parametrize("mode", ["delete", "unlink"])
async def test_concurrent_removal_of_mutually_linked_joint_connections_does_not_deadlock(
    monkeypatch,
    session: AsyncSession,
    postgres_sessions,
    test_user,
    test_workspace,
    mode: str,
):
    """Concurrent removal of two mutually-linked joint connections must lock both in ID order."""
    conn_low_id = uuid.UUID(int=10)
    conn_high_id = uuid.UUID(int=20)
    conn_low = await _make_connection(
        session,
        test_user.id,
        test_workspace.id,
        conn_id=conn_low_id,
        external_id="item-low",
    )
    conn_high = await _make_connection(
        session,
        test_user.id,
        test_workspace.id,
        conn_id=conn_high_id,
        external_id="item-high",
    )
    # conn_low owns acc_a (linked to conn_high), conn_high owns acc_b (linked to conn_low).
    acc_a = await _make_connected_account(
        session, conn_low, external_id="ext-a-low", name="Joint A"
    )
    acc_b = await _make_connected_account(
        session, conn_high, external_id="ext-b-high", name="Joint B"
    )
    session.add_all(
        [
            AccountConnectionLink(
                id=uuid.uuid4(),
                workspace_id=test_workspace.id,
                account_id=acc_a.id,
                connection_id=conn_high.id,
                external_id="ext-a-high",
                status="active",
                is_primary_feed=False,
            ),
            AccountConnectionLink(
                id=uuid.uuid4(),
                workspace_id=test_workspace.id,
                account_id=acc_b.id,
                connection_id=conn_low.id,
                external_id="ext-b-low",
                status="active",
                is_primary_feed=False,
            ),
        ]
    )
    await session.commit()

    holding = asyncio.Event()
    release = asyncio.Event()
    orig_lock = connection_service._lock_connection_for_removal

    async def pausing_lock(db, connection_id, workspace_id):
        result = await orig_lock(db, connection_id, workspace_id)
        if connection_id == conn_high_id and not holding.is_set():
            holding.set()
            await release.wait()
        return result

    monkeypatch.setattr(
        connection_service, "_lock_connection_for_removal", pausing_lock
    )

    async def remove(db: AsyncSession, target_id: uuid.UUID) -> bool:
        if mode == "delete":
            return await delete_connection(db, target_id, test_workspace.id)
        ok = await unlink_connection(db, target_id, test_workspace.id)
        await db.commit()
        return ok

    async with (
        postgres_sessions() as worker_high,
        postgres_sessions() as worker_low,
        postgres_sessions() as observer,
    ):
        low_pid = await _backend_pid(worker_low)
        async with asyncio.timeout(30):
            async with asyncio.TaskGroup() as tasks:
                high_task = tasks.create_task(remove(worker_high, conn_high_id))
                await holding.wait()
                low_task = tasks.create_task(remove(worker_low, conn_low_id))
                await _wait_for_lock(observer, low_pid)
                release.set()

        assert high_task.result() is True
        assert low_task.result() is True

    async with postgres_sessions() as check:
        assert await check.get(BankConnection, conn_low_id) is None
        assert await check.get(BankConnection, conn_high_id) is None
        row_a = await check.get(Account, acc_a.id)
        row_b = await check.get(Account, acc_b.id)
        if mode == "delete":
            assert row_a is None
            assert row_b is None
        else:
            assert row_a is not None and row_a.connection_id is None
            assert row_b is not None and row_b.connection_id is None


async def test_sync_holdings_trades_and_quotes_do_not_block_checking_edits(
    session: AsyncSession, postgres_sessions, test_user, test_workspace
):
    """Outbound holding trade and ticker-quote calls must happen before Phase 2 locks checking accounts."""
    synced_at = datetime.now(timezone.utc) - timedelta(hours=1)
    conn = await _make_connection(
        session, test_user.id, test_workspace.id, last_sync_at=synced_at
    )
    conn.settings = {connection_service._HOLDING_TRADES: {}}
    chk = await _make_connected_account(
        session,
        conn,
        external_id="chk-1",
        name="Checking 1",
        last_synced_at=synced_at,
    )
    tx_editable = _add_synced_tx(
        session, chk, external_id="tx-edit", description="GROCERY", status="posted"
    )
    await session.commit()

    in_quote = asyncio.Event()
    release_quote = asyncio.Event()
    in_trades = asyncio.Event()
    release_trades = asyncio.Event()

    class _SlowMarket(MarketPriceProvider):
        name = "slow"

        async def search(self, query: str, limit: int = 20) -> list[MarketSymbolMatch]:
            return []

        async def get_quote(self, symbol: str) -> MarketSymbolQuote | None:
            in_quote.set()
            await release_quote.wait()
            return MarketSymbolQuote(
                symbol=symbol,
                price=50.0,
                currency="BRL",
                exchange="SAO",
                name="Slow Stock",
            )

    async def slow_get_holding_trades(credentials, targets):
        in_trades.set()
        await release_trades.wait()
        return {
            targets[0].external_id: [
                HoldingTradeData(
                    external_id="tr-1",
                    kind="buy",
                    date=app_today() - timedelta(days=5),
                    quantity=Decimal("10"),
                    price=Decimal("45.00"),
                )
            ]
        }

    provider = AsyncMock()
    provider.rereads_by_date = False
    provider.refresh_credentials = AsyncMock(return_value={"item_id": "item-1"})
    provider.get_institution_logo = AsyncMock(return_value=None)
    provider.get_accounts = AsyncMock(
        return_value=[
            AccountData(
                external_id="chk-1",
                name="Checking 1",
                type="checking",
                balance=Decimal("960.00"),
                currency="BRL",
            )
        ]
    )
    provider.get_bills = AsyncMock(return_value=[])
    provider.get_transactions = AsyncMock(return_value=[])
    provider.get_transactions_by_date = AsyncMock(return_value=[])
    provider.get_holdings = AsyncMock(
        return_value=[
            HoldingData(
                external_id="hold-1",
                name="Slow Stock",
                asset_type="stock",
                current_value=Decimal("500.00"),
                currency="BRL",
                quantity=Decimal("10"),
                ticker="PETR4.SA",
                ticker_quotable=True,
            )
        ]
    )
    provider.get_holding_trades = AsyncMock(side_effect=slow_get_holding_trades)

    set_market_price_provider(_SlowMarket())
    try:
        with (
            patch("app.services.connection_service.get_provider", return_value=provider),
            patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock),
            patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock),
            patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock),
        ):
            async with postgres_sessions() as syncer:
                sync_task = asyncio.create_task(
                    sync_connection(syncer, conn.id, test_workspace.id, test_user.id)
                )
                try:
                    async with asyncio.timeout(10):
                        await in_quote.wait()
                    async with asyncio.timeout(5):
                        async with postgres_sessions() as editor:
                            await update_transaction(
                                editor,
                                tx_editable.id,
                                test_workspace.id,
                                test_user.id,
                                TransactionUpdate(notes="edited during quote"),
                            )
                    release_quote.set()

                    async with asyncio.timeout(10):
                        await in_trades.wait()
                    async with asyncio.timeout(5):
                        async with postgres_sessions() as editor:
                            await update_transaction(
                                editor,
                                tx_editable.id,
                                test_workspace.id,
                                test_user.id,
                                TransactionUpdate(notes="edited during trades"),
                            )
                finally:
                    release_quote.set()
                    release_trades.set()
                async with asyncio.timeout(10):
                    await sync_task
    finally:
        set_market_price_provider(None)

    async with postgres_sessions() as check:
        edited = await check.get(Transaction, tx_editable.id)
        asset = await check.scalar(select(Asset).where(Asset.external_id == "hold-1"))
        assert edited is not None and edited.notes == "edited during trades"
        assert asset is not None and asset.ticker == "PETR4.SA"


async def test_delete_settlement_does_not_lock_credit_card_account(
    session: AsyncSession, postgres_sessions, test_user, test_workspace
):
    """Deleting a settlement on a credit card must not wait on a lock held on the card row."""
    card = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Synced Card",
        type="credit_card",
        balance=Decimal("0.00"),
        currency="BRL",
    )
    chk = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Checking",
        type="checking",
        balance=Decimal("100.00"),
        currency="BRL",
    )
    group = Group(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Trip",
        default_currency="BRL",
    )
    session.add_all([card, chk, group])
    await session.flush()
    m1 = GroupMember(
        id=uuid.uuid4(),
        group_id=group.id,
        workspace_id=test_workspace.id,
        name="Me",
        linked_user_id=test_user.id,
    )
    m2 = GroupMember(
        id=uuid.uuid4(),
        group_id=group.id,
        workspace_id=test_workspace.id,
        name="Friend",
    )
    card_tx = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=card.id,
        description="Settlement on card",
        amount=Decimal("50.00"),
        currency="BRL",
        date=app_today(),
        type="debit",
        source="settlement",
    )
    chk_tx = Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=chk.id,
        description="Settlement credit",
        amount=Decimal("50.00"),
        currency="BRL",
        date=app_today(),
        type="credit",
        source="settlement",
    )
    session.add_all([m1, m2, card_tx, chk_tx])
    await session.flush()
    settlement = GroupSettlement(
        id=uuid.uuid4(),
        group_id=group.id,
        workspace_id=test_workspace.id,
        from_member_id=m1.id,
        to_member_id=m2.id,
        amount=Decimal("50.00"),
        currency="BRL",
        date=app_today(),
        transaction_id=card_tx.id,
        receiver_transaction_id=chk_tx.id,
    )
    session.add(settlement)
    await session.commit()

    # Hold an exclusive row lock on the credit card account while deleting the settlement.
    async with postgres_sessions() as card_holder:
        await card_holder.execute(
            select(Account.id).where(Account.id == card.id).with_for_update()
        )
        async with asyncio.timeout(5):
            async with postgres_sessions() as deleter:
                deleted = await settlement_service.delete_settlement(
                    deleter, group.id, settlement.id, test_workspace.id, test_user.id
                )
                assert deleted is True
        await card_holder.rollback()

    async with postgres_sessions() as check:
        assert await check.get(GroupSettlement, settlement.id) is None
        assert await check.get(Transaction, card_tx.id) is None
        assert await check.get(Transaction, chk_tx.id) is None


async def test_lock_connection_for_removal_raises_on_retry_exhaustion(
    monkeypatch, session: AsyncSession, test_user, test_workspace
):
    """Exhausting retries while fallback links keep changing must raise instead of returning unlocked rows."""
    conn = await _make_connection(session, test_user.id, test_workspace.id)
    await session.commit()

    async def always_new_fallback(db, connection_id):
        return {uuid.uuid4()}

    monkeypatch.setattr(
        connection_service, "_fallback_connection_ids", always_new_fallback
    )

    with pytest.raises(ValueError, match="Connection links changed; retry this operation"):
        await connection_service._lock_connection_for_removal(
            session, conn.id, test_workspace.id
        )
