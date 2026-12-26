"""The order a rule's links lock their holdings in, against real PostgreSQL.

A sync or a re-apply links many credits in one transaction. Locking each
holding as its credit comes up, in the credits' order, it can hold one that a
price refresh or a reorder (which lock by id) needs, and wait for one they
hold: PostgreSQL aborts one of them, whole batch included.
"""
import asyncio
import uuid
from datetime import date
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import select, text

from app.models.account import Account
from app.models.asset import Asset
from app.models.asset_income import AssetIncome
from app.models.rule import Rule
from app.models.transaction import Transaction
from app.services import rule_service


@pytest_asyncio.fixture
async def session(postgres_sessions):
    async with postgres_sessions() as session:
        yield session
        await session.rollback()


@pytest.fixture
def clean_db(postgres_sessions):
    """Each test starts in a fresh per-test PostgreSQL schema."""


async def test_a_batch_waits_for_a_holding_holding_none_with_a_higher_id(
    session, postgres_sessions, test_user, test_workspace,
):
    low = uuid.UUID("00000000-0000-4000-8000-000000000001")
    high = uuid.UUID("ffffffff-ffff-4fff-bfff-ffffffffffff")
    ids = {"user_id": test_user.id, "workspace_id": test_workspace.id}
    workspace_id = test_workspace.id
    account = Account(id=uuid.uuid4(), name="Broker", type="checking", currency="BRL", **ids)
    session.add(account)
    for asset_id, ticker in ((low, "LOWW3.SA"), (high, "HIGH3.SA")):
        session.add(Asset(
            id=asset_id, name=ticker, type="stock", currency="BRL",
            valuation_method="market_price", ticker=ticker, **ids,
        ))
    await session.flush()
    # The credit of the higher id is stored first, so it is reached first.
    for ticker in ("HIGH3", "LOWW3"):
        session.add(Transaction(
            id=uuid.uuid4(), account_id=account.id, description=f"JCP - {ticker}",
            amount=Decimal("10"), currency="BRL", date=date(2026, 10, 10), type="credit",
            source="manual", status="posted", **ids,
        ))
        await session.flush()
    for ticker, asset_id in (("HIGH3", high), ("LOWW3", low)):
        session.add(Rule(
            id=uuid.uuid4(), name=ticker, conditions_op="and",
            conditions=[{"field": "description", "op": "contains", "value": ticker}],
            actions=[{"op": "link_to_asset", "value": {
                "asset_id": str(asset_id), "income_type": "interest_on_equity",
            }}],
            **ids,
        ))
    await session.commit()

    async with postgres_sessions() as refresh:
        await refresh.execute(select(Asset.id).where(Asset.id == low).with_for_update())
        batch = asyncio.create_task(rule_service.apply_all_rules(session, workspace_id))
        try:
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.shield(batch), timeout=2)
            # The refresh goes on to the higher id: free, so no deadlock.
            await refresh.execute(text("SET LOCAL lock_timeout = '500ms'"))
            await refresh.execute(select(Asset.id).where(Asset.id == high).with_for_update())
        finally:
            await refresh.rollback()
        await asyncio.wait_for(batch, timeout=30)

    linked = (await session.scalars(select(AssetIncome.asset_id))).all()
    assert set(linked) == {low, high}
