"""The FX backfill rounds a half cent the way every other stamp does.

Creation, edit, sync and the primary restamp round a conversion half away from
zero (`quantize_bounded_conversion`, since #1995). The backfill job still used
`Decimal.quantize`'s default, half to even, so US$ 10.00 at 5.4325 was stored
as 54.33 by a new transaction and as 54.32 by the backfill.
"""
import uuid
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.fx_rate import FxRate
from app.models.recurring_transaction import RecurringTransaction
from app.models.transaction import Transaction
from app.models.user import User
from app.models.workspace import Workspace
from app.services.connection_service import _stamp_synced_primary_amount
from app.services.fx_rate_service import stamp_primary_amount
from app.services.primary_restamp_service import restamp_user_primary_amounts
from app.tasks import fx_backfill_tasks

ON = date(2026, 6, 15)
RATE = Decimal("5.4325")
# 10.00 × 5.4325 = 54.325: a tie, where half up and half even disagree.
EXPECTED = Decimal("54.33")


@pytest.fixture
async def usd_account(session: AsyncSession, test_user: User, test_workspace: Workspace):
    test_user.preferences = {**(test_user.preferences or {}), "currency_display": "BRL"}
    session.add(FxRate(base_currency="USD", quote_currency="BRL", date=ON, rate=RATE, source="test"))
    account = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="USD Checking",
        type="checking",
        currency="USD",
        balance=Decimal("0.00"),
    )
    session.add(account)
    await session.flush()
    assert test_user.primary_currency == "BRL"
    return account


def _tx(test_user: User, test_workspace: Workspace, account: Account, **extra) -> Transaction:
    return Transaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=account.id,
        description="Half-cent tie",
        amount=Decimal("10.00"),
        currency="USD",
        type="debit",
        date=ON,
        status="posted",
        **{"source": "manual", **extra},
    )


def _maker_for(session: AsyncSession):
    """A session maker handing the backfill the test's own session."""
    @asynccontextmanager
    async def maker():
        yield session
    return maker


async def _run_backfill(session: AsyncSession) -> dict:
    return await fx_backfill_tasks._backfill_in(_maker_for(session))


@pytest.mark.asyncio
async def test_creation_backfill_restamp_and_sync_store_the_same_cent_on_a_tie(
    session: AsyncSession, test_user: User, test_workspace: Workspace, usd_account: Account
):
    created = _tx(test_user, test_workspace, usd_account)
    unstamped = _tx(test_user, test_workspace, usd_account)
    synced_with_our_rate = _tx(test_user, test_workspace, usd_account, source="sync")
    synced_with_bank_value = _tx(test_user, test_workspace, usd_account, source="sync")
    session.add_all([created, unstamped, synced_with_our_rate, synced_with_bank_value])
    await session.flush()

    await stamp_primary_amount(session, test_user.id, created, allow_fetch=False)
    await _stamp_synced_primary_amount(session, test_user.id, synced_with_our_rate, None)
    await _stamp_synced_primary_amount(
        session, test_user.id, synced_with_bank_value, Decimal("10.00") * RATE
    )
    await session.commit()
    assert unstamped.amount_primary is None

    stats = await _run_backfill(session)
    await session.refresh(unstamped)
    assert stats["transactions"] == 1
    assert unstamped.amount_primary == EXPECTED

    for tx in (created, synced_with_our_rate, synced_with_bank_value):
        await session.refresh(tx)
        assert tx.amount_primary == EXPECTED

    # The restamp agrees with all of them, so it has nothing to rewrite.
    restamp = await restamp_user_primary_amounts(session, test_user.id)
    await session.commit()
    assert restamp["transactions"] == 0
    for tx in (created, unstamped, synced_with_our_rate, synced_with_bank_value):
        await session.refresh(tx)
        assert tx.amount_primary == EXPECTED


@pytest.mark.asyncio
async def test_the_backfill_rounds_a_recurring_tie_half_up(
    session: AsyncSession, test_user: User, test_workspace: Workspace, usd_account: Account
):
    rec = RecurringTransaction(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=usd_account.id,
        description="Half-cent tie",
        amount=Decimal("10.00"),
        currency="USD",
        type="debit",
        frequency="monthly",
        start_date=ON,
        next_occurrence=ON,
    )
    session.add(rec)
    await session.commit()

    stats = await _run_backfill(session)
    await session.refresh(rec)
    assert stats["recurring"] == 1
    assert rec.amount_primary == EXPECTED


@pytest.mark.asyncio
async def test_the_backfill_leaves_rows_already_stamped_with_a_real_rate(
    session: AsyncSession, test_user: User, test_workspace: Workspace, usd_account: Account
):
    """Only never-stamped or 1:1 rows are healed: a half-even cent stored
    before this fix stays as it is until the user acts on the row."""
    stored = _tx(
        test_user, test_workspace, usd_account,
        amount_primary=Decimal("54.32"), fx_rate_used=RATE,
    )
    session.add(stored)
    await session.commit()

    stats = await _run_backfill(session)
    await session.refresh(stored)
    assert stats["transactions"] == 0
    assert stored.amount_primary == Decimal("54.32")
