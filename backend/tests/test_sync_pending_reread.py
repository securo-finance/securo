"""Pending rows that post after they leave the incremental window (#844).

Pluggy lists incremental syncs by `createdAt`, and a row keeps its
`createdAt` when it flips PENDING → POSTED. A card purchase is pending until
its bill closes, weeks later, so the regular listing stops returning it
before it posts. The sync re-reads those rows by transaction date. That
listing also returns rows the user deleted or merged long ago, so it may only
upgrade pending rows, and it must stay out of the phantom cleanup's evidence.

Rows older than the 90-day window are only re-read by the catch-up, at most
once every 30 days per connection.
"""

import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import cast
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.models.account import Account
from app.models.bank_connection import BankConnection
from app.models.credit_card_bill import CreditCardBill
from app.models.transaction import Transaction
from app.providers.base import AccountData, BankProvider, BillData, TransactionData
from app.providers.pluggy import PluggyProvider
from app.services.installment_projection_service import PROJECTION_PREFIX
from app.services.connection_service import (
    _PENDING_REREAD_LOOKBACK,
    PENDING_CATCH_UP_KEY,
    sync_connection,
)

ACCOUNT_EXT_ID = "card-1"


def _stamp(days_ago: int) -> dict:
    when = datetime.now(timezone.utc) - timedelta(days=days_ago)
    return {PENDING_CATCH_UP_KEY: when.isoformat()}


async def _setup(session: AsyncSession, user_id, *, last_sync=True, settings=None):
    """By default the catch-up ran a day ago, so only the regular re-read runs."""
    conn = BankConnection(
        id=uuid.uuid4(), user_id=user_id, provider="test",
        external_id=f"ext-{uuid.uuid4().hex[:8]}",
        institution_name="Nubank", credentials={"token": "fake"},
        status="active", settings=_stamp(1) if settings is None else settings,
        last_sync_at=datetime.now(timezone.utc) if last_sync else None,
        created_at=datetime.now(timezone.utc),
    )
    session.add(conn)
    await session.flush()
    account = Account(
        id=uuid.uuid4(), user_id=user_id, connection_id=conn.id,
        external_id=ACCOUNT_EXT_ID, name="Card", type="credit_card",
        balance=Decimal("0"), currency="BRL",
    )
    session.add(account)
    await session.flush()
    return conn, account


def _add_tx(session, user_id, account, external_id, days_ago, **overrides):
    fields = dict(
        id=uuid.uuid4(), user_id=user_id, account_id=account.id,
        external_id=external_id, description=f"PURCHASE {external_id}",
        amount=Decimal("50"), date=app_today() - timedelta(days=days_ago),
        type="debit", currency="BRL", source="sync", status="pending",
        created_at=datetime.now(timezone.utc),
    )
    fields.update(overrides)
    tx = Transaction(**fields)
    session.add(tx)
    return tx


def _posted(
    external_id: str,
    days_ago: int,
    *,
    description: str | None = None,
    amount: Decimal = Decimal("50"),
    status: str = "posted",
    bill_external_id: str | None = None,
) -> TransactionData:
    return TransactionData(
        external_id=external_id,
        description=description or f"PURCHASE {external_id}",
        amount=amount, date=app_today() - timedelta(days=days_ago),
        type="debit", currency="BRL", status=status,
        bill_external_id=bill_external_id,
    )


def _provider(listed=(), reread=(), bills=()):
    provider = AsyncMock()
    provider.rereads_by_date = True
    provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    provider.get_accounts = AsyncMock(return_value=[
        AccountData(external_id=ACCOUNT_EXT_ID, name="Card", type="credit_card",
                    balance=Decimal("0"), currency="BRL"),
    ])
    provider.get_bills = AsyncMock(return_value=list(bills))
    provider.get_holdings = AsyncMock(return_value=[])
    provider.get_transactions = AsyncMock(return_value=list(listed))
    provider.get_transactions_by_date = AsyncMock(return_value=list(reread))
    return provider


async def _sync(session, conn, workspace_id, user_id, provider):
    with patch("app.services.connection_service.get_provider", return_value=provider), \
         patch("app.services.connection_service.detect_transfer_pairs", new_callable=AsyncMock), \
         patch("app.services.connection_service.stamp_primary_amount", new_callable=AsyncMock), \
         patch("app.services.connection_service.apply_rules_to_transaction", new_callable=AsyncMock):
        await sync_connection(session, conn.id, workspace_id, user_id)


async def _by_external_id(session, external_id):
    return (await session.execute(
        select(Transaction).where(Transaction.external_id == external_id)
    )).scalar_one_or_none()


@pytest.mark.asyncio
async def test_pending_row_outside_the_window_posts_and_joins_its_bill(
    session: AsyncSession, test_user, test_workspace,
):
    conn, account = await _setup(session, test_user.id)
    _add_tx(session, test_user.id, account, "old-pending", 30)
    await session.commit()

    provider = _provider(
        reread=[_posted("old-pending", 30, bill_external_id="bill-1")],
        bills=[BillData(external_id="bill-1", due_date=app_today(),
                        total_amount=Decimal("50"))],
    )
    await _sync(session, conn, test_workspace.id, test_user.id, provider)

    provider.get_transactions_by_date.assert_awaited_once()
    assert provider.get_transactions_by_date.await_args.args[2] == (
        app_today() - timedelta(days=30) - _PENDING_REREAD_LOOKBACK
    )
    row = await _by_external_id(session, "old-pending")
    bill = (await session.execute(
        select(CreditCardBill).where(CreditCardBill.external_id == "bill-1")
    )).scalar_one()
    assert row.status == "posted"
    assert row.bill_id == bill.id


@pytest.mark.asyncio
async def test_reread_starts_at_the_oldest_pending_row_not_returned(
    session: AsyncSession, test_user, test_workspace,
):
    conn, account = await _setup(session, test_user.id)
    _add_tx(session, test_user.id, account, "pending-20", 20)
    _add_tx(session, test_user.id, account, "pending-40", 40)
    # Older still, but the regular listing returned it: no reason to re-read.
    _add_tx(session, test_user.id, account, "pending-60-listed", 60)
    await session.commit()

    provider = _provider(listed=[
        _posted("pending-60-listed", 60, status="pending"),
    ])
    await _sync(session, conn, test_workspace.id, test_user.id, provider)

    assert provider.get_transactions_by_date.await_args.args[2] == (
        app_today() - timedelta(days=40) - _PENDING_REREAD_LOOKBACK
    )


def _listing_from(rows):
    """A by-date re-read that, like Pluggy's `dateFrom`, only returns rows
    dated on or after the requested day."""
    async def by_date(_credentials, _account_external_id, date_from, **_kwargs):
        return [row for row in rows if row.date >= date_from]
    return by_date


@pytest.mark.asyncio
async def test_row_posted_on_an_earlier_date_than_it_was_stored_still_posts(
    session: AsyncSession, test_user, test_workspace,
):
    """Itaú stores a scheduled installment on the bill's due day and posts it
    on the day it lands in the bill, 36 days before. Re-reading from the stored
    date alone would never return it."""
    conn, account = await _setup(session, test_user.id)
    pending = _add_tx(session, test_user.id, account, "installment-9", 20)
    await session.commit()

    provider = _provider()
    provider.get_transactions_by_date.side_effect = _listing_from(
        [_posted("installment-9", 56)]
    )
    await _sync(session, conn, test_workspace.id, test_user.id, provider)

    await session.refresh(pending)
    assert pending.status == "posted"
    assert pending.date == app_today() - timedelta(days=20)


@pytest.mark.asyncio
async def test_rekeyed_installment_posted_on_an_earlier_date_still_posts(
    session: AsyncSession, test_user, test_workspace,
):
    """The same case when the charge also comes back under a new id: the
    installment fingerprint, not the date, ties it to the pending row."""
    conn, account = await _setup(session, test_user.id)
    purchase_date = app_today() - timedelta(days=56)
    fingerprint = dict(
        installment_number=10, total_installments=12,
        installment_purchase_date=purchase_date,
    )
    pending = _add_tx(session, test_user.id, account, "scheduled-10", 20, **fingerprint)
    account_id = account.id
    await session.commit()

    posted = _posted("charged-10", 56)
    posted.installment_number = 10
    posted.total_installments = 12
    posted.installment_purchase_date = purchase_date
    provider = _provider()
    provider.get_transactions_by_date.side_effect = _listing_from([posted])
    await _sync(session, conn, test_workspace.id, test_user.id, provider)

    await session.refresh(pending)
    assert pending.status == "posted"
    assert pending.external_id == "charged-10"
    count = await session.scalar(
        select(func.count()).select_from(Transaction).where(
            Transaction.account_id == account_id,
            Transaction.source == "sync",
            # Installments 11 and 12 are projected; this is about the 10th.
            or_(
                Transaction.external_id.is_(None),
                Transaction.external_id.not_like(f"{PROJECTION_PREFIX}%"),
            ),
        )
    )
    assert count == 1


@pytest.mark.asyncio
async def test_no_reread_when_no_pending_row_qualifies(
    session: AsyncSession, test_user, test_workspace,
):
    """Future installments are pending by design, ignored rows are frozen,
    and a row still pending after the window is one the provider keeps
    pending; none of them may widen every sync."""
    conn, account = await _setup(session, test_user.id)
    _add_tx(session, test_user.id, account, "future-installment", -20)
    _add_tx(session, test_user.id, account, "ignored", 30, is_ignored=True)
    _add_tx(session, test_user.id, account, "ancient", 120)
    _add_tx(session, test_user.id, account, "posted", 30, status="posted")
    await session.commit()

    provider = _provider()
    await _sync(session, conn, test_workspace.id, test_user.id, provider)

    provider.get_transactions_by_date.assert_not_awaited()


@pytest.mark.asyncio
async def test_first_sync_does_not_reread(
    session: AsyncSession, test_user, test_workspace,
):
    """The first sync lists the full history, so nothing is out of reach."""
    conn, account = await _setup(session, test_user.id, last_sync=False)
    _add_tx(session, test_user.id, account, "old-pending", 30)
    await session.commit()

    provider = _provider()
    await _sync(session, conn, test_workspace.id, test_user.id, provider)

    provider.get_transactions_by_date.assert_not_awaited()


@pytest.mark.asyncio
async def test_reread_does_not_bring_back_deleted_rows(
    session: AsyncSession, test_user, test_workspace,
):
    conn, account = await _setup(session, test_user.id)
    _add_tx(session, test_user.id, account, "old-pending", 30)
    account_id = account.id
    await session.commit()

    provider = _provider(reread=[
        _posted("old-pending", 30),
        _posted("deleted-by-user", 25, amount=Decimal("80")),
    ])
    await _sync(session, conn, test_workspace.id, test_user.id, provider)

    assert await _by_external_id(session, "deleted-by-user") is None
    count = await session.scalar(
        select(func.count()).select_from(Transaction).where(
            Transaction.account_id == account_id,
            Transaction.source == "sync",
        )
    )
    assert count == 1


@pytest.mark.asyncio
async def test_reread_leaves_manual_rows_alone(
    session: AsyncSession, test_user, test_workspace,
):
    """The regular listing folds a matching manual row into a synced one.
    The re-read must not: that decision was made, or skipped, back when the
    row was new."""
    conn, account = await _setup(session, test_user.id)
    _add_tx(session, test_user.id, account, "old-pending", 30)
    manual = _add_tx(
        session, test_user.id, account, None, 25,
        source="manual", status="posted", amount=Decimal("80"),
        description="PURCHASE manual-twin",
    )
    await session.commit()

    provider = _provider(reread=[
        _posted("old-pending", 30),
        _posted("manual-twin", 25, amount=Decimal("80")),
    ])
    await _sync(session, conn, test_workspace.id, test_user.id, provider)

    await session.refresh(manual)
    assert manual.source == "manual"
    assert manual.external_id is None


@pytest.mark.asyncio
async def test_pending_row_rekeyed_on_posting_is_upgraded_in_place(
    session: AsyncSession, test_user, test_workspace,
):
    conn, account = await _setup(session, test_user.id)
    pending = _add_tx(session, test_user.id, account, "pending-id", 30)
    account_id = account.id
    await session.commit()

    provider = _provider(reread=[_posted("posted-id", 30, description="PURCHASE pending-id")])
    await _sync(session, conn, test_workspace.id, test_user.id, provider)

    await session.refresh(pending)
    assert pending.status == "posted"
    assert pending.external_id == "posted-id"
    count = await session.scalar(
        select(func.count()).select_from(Transaction).where(
            Transaction.account_id == account_id,
            Transaction.source == "sync",
        )
    )
    assert count == 1


@pytest.mark.asyncio
async def test_reread_leaves_ignored_rows_pending(
    session: AsyncSession, test_user, test_workspace,
):
    conn, account = await _setup(session, test_user.id)
    _add_tx(session, test_user.id, account, "old-pending", 30)
    ignored = _add_tx(session, test_user.id, account, "ignored", 20, is_ignored=True)
    await session.commit()

    provider = _provider(reread=[_posted("old-pending", 30), _posted("ignored", 20)])
    await _sync(session, conn, test_workspace.id, test_user.id, provider)

    await session.refresh(ignored)
    assert ignored.status == "pending"


@pytest.mark.asyncio
async def test_reread_ids_stay_out_of_phantom_cleanup(
    session: AsyncSession, test_user, test_workspace,
):
    """A re-read starting on an arbitrary date can return one twin of a pair
    that straddles that date, which the cleanup would read as a re-key
    (#1038). It only gets what the regular listing returned."""
    conn, account = await _setup(session, test_user.id)
    _add_tx(session, test_user.id, account, "old-pending", 30)
    account_id = account.id
    await session.commit()

    provider = _provider(
        listed=[_posted("recent", 1)],
        reread=[_posted("old-pending", 30), _posted("straddler", 29)],
    )
    with patch(
        "app.services.connection_service._cleanup_phantom_duplicates",
        new_callable=AsyncMock, return_value=set(),
    ) as cleanup:
        await _sync(session, conn, test_workspace.id, test_user.id, provider)

    cleanup.assert_awaited_once()
    live_ids = cleanup.await_args_list[0].args[2]
    assert live_ids == {account_id: {"recent"}}


@pytest.mark.asyncio
async def test_failed_reread_leaves_the_sync_intact(
    session: AsyncSession, test_user, test_workspace,
):
    """The re-read is supplementary: if it fails, the regular listing still
    lands and the connection stays healthy, instead of every sync failing
    while the pending row is around."""
    conn, account = await _setup(session, test_user.id)
    _add_tx(session, test_user.id, account, "old-pending", 30)
    conn_id = conn.id
    await session.commit()

    provider = _provider(listed=[_posted("fresh", 1)])
    provider.get_transactions_by_date = AsyncMock(side_effect=RuntimeError("Pluggy 500"))
    await _sync(session, conn, test_workspace.id, test_user.id, provider)

    assert await _by_external_id(session, "fresh") is not None
    assert (await _by_external_id(session, "old-pending")).status == "pending"
    connection = await session.get(BankConnection, conn_id)
    assert connection is not None
    assert connection is not None and connection.status == "active"


@pytest.mark.asyncio
async def test_promoted_row_survives_phantom_cleanup(
    session: AsyncSession, test_user, test_workspace,
):
    """A row the re-read still returns is not a phantom, even next to a paired
    look-alike that the regular listing returned."""
    conn, account = await _setup(session, test_user.id)
    _add_tx(session, test_user.id, account, "old-pending", 30, description="PAGAMENTO")
    _add_tx(
        session, test_user.id, account, "paired-twin", 30,
        description="PAGAMENTO", status="posted", transfer_pair_id=uuid.uuid4(),
    )
    await session.commit()

    provider = _provider(
        listed=[_posted("paired-twin", 30, description="PAGAMENTO")],
        reread=[_posted("old-pending", 30, description="PAGAMENTO")],
    )
    await _sync(session, conn, test_workspace.id, test_user.id, provider)

    row = await _by_external_id(session, "old-pending")
    assert row is not None
    assert row.status == "posted"


@pytest.mark.asyncio
async def test_rekeyed_promoted_row_survives_phantom_cleanup(
    session: AsyncSession, test_user, test_workspace,
):
    """The same when the re-read promoted the row under a new id: the
    cleanup exempts it by the id it carries after the promotion, which the
    regular listing never returned."""
    conn, account = await _setup(session, test_user.id)
    pending = _add_tx(session, test_user.id, account, "old-pending", 30, description="PAGAMENTO")
    _add_tx(
        session, test_user.id, account, "paired-twin", 30,
        description="PAGAMENTO", status="posted", transfer_pair_id=uuid.uuid4(),
    )
    pending_id = pending.id
    await session.commit()

    provider = _provider(
        listed=[_posted("paired-twin", 30, description="PAGAMENTO")],
        reread=[_posted("posted-id", 30, description="PAGAMENTO")],
    )
    await _sync(session, conn, test_workspace.id, test_user.id, provider)

    row = await session.get(Transaction, pending_id)
    assert row is not None
    assert row.external_id == "posted-id"
    assert row.status == "posted"


@pytest.mark.parametrize(
    "days_ago, listed",
    [
        (-20, False),  # a scheduled installment, pending by design
        (120, False),  # outside the re-read window
        (25, True),  # the regular listing just reported it as still pending
    ],
)
@pytest.mark.asyncio
async def test_rekeyed_match_only_promotes_the_rows_that_triggered_the_reread(
    session: AsyncSession, test_user, test_workspace, days_ago, listed,
):
    """The twin match behind a re-keyed row has no date bound, so it could
    reach pending rows the re-read was never issued for."""
    conn, account = await _setup(session, test_user.id)
    _add_tx(session, test_user.id, account, "old-pending", 30)
    other = _add_tx(
        session, test_user.id, account, "other-pending", days_ago,
        description="LOOK ALIKE",
    )
    await session.commit()

    provider = _provider(
        listed=[_posted("other-pending", days_ago, description="LOOK ALIKE", status="pending")]
        if listed else [],
        reread=[
            _posted("old-pending", 30),
            _posted("rekeyed", days_ago, description="LOOK ALIKE"),
        ],
    )
    await _sync(session, conn, test_workspace.id, test_user.id, provider)

    old = await _by_external_id(session, "old-pending")
    assert old is not None
    assert old.status == "posted"
    await session.refresh(other)
    assert other.status == "pending"
    assert other.external_id == "other-pending"


@pytest.mark.asyncio
async def test_rekeyed_twin_the_reread_also_returns_is_still_a_phantom(
    session: AsyncSession, test_user, test_workspace,
):
    """Pluggy can keep a stale pending record next to the posted one it
    re-keyed. The posted twin the regular listing brings in is a phantom of
    the paired row already here, even though the re-read returns it too: the
    re-read only vouches for the rows it promoted."""
    conn, account = await _setup(session, test_user.id)
    _add_tx(session, test_user.id, account, "old-pending", 30)
    _add_tx(
        session, test_user.id, account, "payment", 21,
        description="PAGAMENTO RECEBIDO", type="credit", amount=Decimal("7815.59"),
        status="posted", transfer_pair_id=uuid.uuid4(),
    )
    account_id = account.id
    await session.commit()

    rekeyed = _posted(
        "payment-rekeyed", 21, description="PAGAMENTO RECEBIDO", amount=Decimal("7815.59"),
    )
    rekeyed.type = "credit"
    stale = _posted(
        "payment", 21, description="PAGAMENTO RECEBIDO", amount=Decimal("7815.59"),
        status="pending",
    )
    stale.type = "credit"
    provider = _provider(
        listed=[rekeyed],
        reread=[_posted("old-pending", 30), stale, rekeyed],
    )
    await _sync(session, conn, test_workspace.id, test_user.id, provider)

    assert (await _by_external_id(session, "old-pending")).status == "posted"
    assert await _by_external_id(session, "payment-rekeyed") is None
    payments = (await session.execute(
        select(func.count()).select_from(Transaction).where(
            Transaction.account_id == account_id,
            Transaction.amount == Decimal("7815.59"),
        )
    )).scalar_one()
    assert payments == 1


def test_only_pluggy_rereads_by_date():
    assert PluggyProvider.rereads_by_date.fget(cast(PluggyProvider, None)) is True
    assert BankProvider.rereads_by_date.fget(cast(BankProvider, None)) is False


def _provider_without_reread():
    provider = _provider()
    provider.rereads_by_date = False
    return provider


@pytest.mark.asyncio
async def test_provider_without_date_reread_skips_the_pending_query(
    session: AsyncSession, test_user, test_workspace,
):
    conn, account = await _setup(session, test_user.id, settings={})
    _add_tx(session, test_user.id, account, "old-pending", 30)
    conn_id = conn.id
    await session.commit()

    provider = _provider_without_reread()
    with patch(
        "app.services.connection_service._unseen_pending_dates",
        new_callable=AsyncMock,
    ) as unseen:
        await _sync(session, conn, test_workspace.id, test_user.id, provider)

    unseen.assert_not_awaited()
    provider.get_transactions_by_date.assert_not_awaited()
    connection = await session.get(BankConnection, conn_id)
    assert connection is not None
    assert PENDING_CATCH_UP_KEY not in (connection.settings or {})


@pytest.mark.asyncio
async def test_catch_up_rereads_rows_older_than_the_window(
    session: AsyncSession, test_user, test_workspace,
):
    """A first sync that got the history as PENDING (issue #1180, MeuPluggy
    backfill) leaves rows past the window that the provider corrects later."""
    conn, account = await _setup(session, test_user.id, settings={})
    ancient = _add_tx(session, test_user.id, account, "ancient", 200)
    recent = _add_tx(session, test_user.id, account, "recent", 30)
    conn_id = conn.id
    await session.commit()

    provider = _provider(reread=[_posted("ancient", 200), _posted("recent", 30)])
    await _sync(session, conn, test_workspace.id, test_user.id, provider)

    # One listing covers both, from the oldest row.
    provider.get_transactions_by_date.assert_awaited_once()
    assert provider.get_transactions_by_date.await_args.args[2] == (
        app_today() - timedelta(days=200) - _PENDING_REREAD_LOOKBACK
    )
    await session.refresh(ancient)
    await session.refresh(recent)
    assert ancient.status == "posted"
    assert recent.status == "posted"
    connection = await session.get(BankConnection, conn_id)
    assert connection is not None
    stamped = datetime.fromisoformat((connection.settings or {})[PENDING_CATCH_UP_KEY])
    assert datetime.now(timezone.utc) - stamped < timedelta(minutes=5)


@pytest.mark.asyncio
@pytest.mark.parametrize(("stamp_days_ago", "rereads"), [(29, False), (31, True)])
async def test_catch_up_runs_once_per_interval(
    session: AsyncSession, test_user, test_workspace, stamp_days_ago, rereads,
):
    conn, account = await _setup(
        session, test_user.id, settings=_stamp(stamp_days_ago)
    )
    _add_tx(session, test_user.id, account, "ancient", 200)
    await session.commit()

    provider = _provider()
    await _sync(session, conn, test_workspace.id, test_user.id, provider)

    assert provider.get_transactions_by_date.await_count == (1 if rereads else 0)


@pytest.mark.asyncio
async def test_failed_catch_up_is_retried_on_the_next_sync(
    session: AsyncSession, test_user, test_workspace,
):
    old_stamp = _stamp(40)
    conn, account = await _setup(session, test_user.id, settings=dict(old_stamp))
    ancient = _add_tx(session, test_user.id, account, "ancient", 200)
    conn_id = conn.id
    await session.commit()

    provider = _provider()
    provider.get_transactions_by_date = AsyncMock(side_effect=RuntimeError("Pluggy 500"))
    await _sync(session, conn, test_workspace.id, test_user.id, provider)

    connection = await session.get(BankConnection, conn_id)
    assert connection is not None
    assert connection.status == "active"
    assert (connection.settings or {})[PENDING_CATCH_UP_KEY] == old_stamp[PENDING_CATCH_UP_KEY]

    provider.get_transactions_by_date = AsyncMock(return_value=[_posted("ancient", 200)])
    await _sync(session, conn, test_workspace.id, test_user.id, provider)

    await session.refresh(ancient)
    assert ancient.status == "posted"
    connection = await session.get(BankConnection, conn_id)
    assert connection is not None
    assert (connection.settings or {})[PENDING_CATCH_UP_KEY] != old_stamp[PENDING_CATCH_UP_KEY]


@pytest.mark.asyncio
async def test_catch_up_skips_future_and_ignored_rows(
    session: AsyncSession, test_user, test_workspace,
):
    """The catch-up only lifts the age limit: future installments and ignored
    rows still never trigger a re-read."""
    conn, account = await _setup(session, test_user.id, settings={})
    _add_tx(session, test_user.id, account, "future-installment", -200)
    _add_tx(session, test_user.id, account, "ignored", 200, is_ignored=True)
    conn_id = conn.id
    await session.commit()

    provider = _provider()
    await _sync(session, conn, test_workspace.id, test_user.id, provider)

    provider.get_transactions_by_date.assert_not_awaited()
    connection = await session.get(BankConnection, conn_id)
    assert connection is not None
    assert PENDING_CATCH_UP_KEY in (connection.settings or {})


@pytest.mark.asyncio
async def test_reread_does_not_rekey_a_pending_row_to_an_id_the_person_deleted(
    session: AsyncSession, test_user, test_workspace,
):
    """The person deleted the posted entry; its pending twin must not adopt
    the deleted id, or the next sync would match that entry again (#2277)."""
    from app.models.deleted_synced_transaction import DeletedSyncedTransaction

    conn, account = await _setup(session, test_user.id)
    pending = _add_tx(session, test_user.id, account, "pending-id", 30)
    session.add(DeletedSyncedTransaction(
        workspace_id=test_workspace.id, account_id=account.id, external_id="posted-id"
    ))
    await session.commit()

    provider = _provider(reread=[_posted("posted-id", 30, description="PURCHASE pending-id")])
    await _sync(session, conn, test_workspace.id, test_user.id, provider)

    await session.refresh(pending)
    assert pending.external_id == "pending-id"
    assert pending.status == "pending"
