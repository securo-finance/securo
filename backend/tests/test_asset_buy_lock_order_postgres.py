"""The order a buy by ticker locks its matching holdings in, against real PostgreSQL.

A wallet can hold one ticker twice (one kept by hand next to one a bank
connection syncs), and the buy locks every match. Two buys landing together
that lock those rows in different orders each hold one row and wait for the
other: PostgreSQL aborts one of them and the API answers 500. Locking by id,
like the order import does, makes every writer take them in the same order.
"""
import asyncio
import uuid
from datetime import date
from decimal import Decimal

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from app.models.asset import Asset
from app.schemas.asset import AssetBuyCreate
from app.services import asset_transaction_service


@pytest_asyncio.fixture
async def session(postgres_sessions):
    async with postgres_sessions() as session:
        yield session
        await session.rollback()


@pytest.fixture
def clean_db(postgres_sessions):
    """Each test starts in a fresh per-test PostgreSQL schema."""


def _holding(test_user, test_workspace, asset_id: uuid.UUID) -> Asset:
    return Asset(
        id=asset_id, user_id=test_user.id, workspace_id=test_workspace.id,
        name="Petrobras", type="stock", currency="BRL",
        valuation_method="market_price", ticker="PETR4.SA",
        last_price=Decimal("30.00"),
    )


@pytest.mark.asyncio
async def test_a_buy_locks_the_ticker_holdings_by_id(
    session, postgres_sessions, test_user, test_workspace,
):
    """The buy takes the lower id first, whatever order the rows are stored in.

    The higher id is stored first, so a scan without ORDER BY reaches it
    first. Another session holds that row: a buy locking by id already holds
    the lower one while it waits, and a third session cannot take it. Without
    the order the buy waits holding nothing and the third session gets the
    row, which is the half of the deadlock this test catches.
    """
    low = uuid.UUID("00000000-0000-4000-8000-000000000001")
    high = uuid.UUID("ffffffff-ffff-4fff-bfff-ffffffffffff")
    session.add(_holding(test_user, test_workspace, high))
    await session.commit()
    session.add(_holding(test_user, test_workspace, low))
    await session.commit()

    async with postgres_sessions() as holder:
        await holder.execute(select(Asset.id).where(Asset.id == high).with_for_update())

        buy = asyncio.create_task(asset_transaction_service.buy_into_holding(
            session, test_workspace.id, test_user.id,
            AssetBuyCreate(
                ticker="PETR4.SA", quantity=Decimal("1"), price=Decimal("30"),
                date=date(2026, 1, 15),
            ),
        ))
        try:
            # Bounded and shielded: the buy has to still be waiting on `high`.
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.shield(buy), timeout=2)

            async with postgres_sessions() as third:
                await third.execute(text("SET LOCAL lock_timeout = '250ms'"))
                with pytest.raises(DBAPIError) as exc:
                    await third.execute(
                        select(Asset.id).where(Asset.id == low).with_for_update()
                    )
            assert "lock timeout" in str(exc.value).lower()
        finally:
            # Released whatever happened, so the buy cannot hang the suite.
            await holder.rollback()

    # Two hand-kept holdings of one ticker: the buy refuses once it has them.
    with pytest.raises(HTTPException) as refused:
        await asyncio.wait_for(buy, timeout=30)
    assert refused.value.status_code == 409
