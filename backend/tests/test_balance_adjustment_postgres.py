"""Two balance adjustments of one account at once, against real PostgreSQL.

SQLite runs one write at a time, so only Postgres shows that the account row
lock makes the second request read a balance that already includes the first.
"""
import asyncio
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import func, select

from app.models.account import Account
from app.models.transaction import Transaction
from app.schemas.account import AccountBalanceUpdate
from app.services import account_service


@pytest_asyncio.fixture
async def session(postgres_sessions):
    async with postgres_sessions() as session:
        yield session
        await session.rollback()


@pytest.fixture
def clean_db(postgres_sessions):
    """Each test starts in a fresh per-test PostgreSQL schema."""


@pytest.mark.asyncio
async def test_two_adjustments_at_once_record_one(
    postgres_sessions, session, test_user, test_workspace, monkeypatch,
):
    account = Account(
        user_id=test_user.id, workspace_id=test_workspace.id,
        name="Cash", type="wallet", currency="BRL",
    )
    session.add(account)
    await session.commit()

    # Hold each request after it read the balance until the other has read it
    # too. With the lock the other never gets that far, so the wait times out.
    both_read = asyncio.Event()
    reads = 0
    real_read = account_service.get_account_closing_balance

    async def read_then_wait(*args, **kwargs):
        nonlocal reads
        result = await real_read(*args, **kwargs)
        reads += 1
        if reads == 2:
            both_read.set()
        try:
            await asyncio.wait_for(both_read.wait(), timeout=2)
        except TimeoutError:
            pass
        return result

    monkeypatch.setattr(account_service, "get_account_closing_balance", read_then_wait)

    async def adjust():
        async with postgres_sessions() as own:
            return await account_service.adjust_account_balance(
                own, account.id, test_workspace.id, test_user.id,
                AccountBalanceUpdate(balance=Decimal("230"), description="Balance adjustment"),
            )

    results = await asyncio.wait_for(asyncio.gather(adjust(), adjust()), timeout=60)

    assert sorted(r["adjustment"] for r in results) == [0, 230]
    assert [r["current_balance"] for r in results] == [230, 230]
    async with postgres_sessions() as fresh:
        rows = await fresh.scalar(
            select(func.count()).select_from(Transaction).where(Transaction.account_id == account.id)
        )
    assert rows == 1
