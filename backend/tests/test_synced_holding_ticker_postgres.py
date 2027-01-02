"""A ticker picked by hand while a sync looks up its own, with real row locks."""

import asyncio
import uuid
from dataclasses import replace
from datetime import date
from decimal import Decimal
from typing import Optional

import pytest
from sqlalchemy import select, text

from app.models.asset import Asset
from app.models.asset_transaction import AssetTransaction
from app.models.asset_value import AssetValue
from app.models.bank_connection import BankConnection
from app.models.user import User
from app.providers.market_price import set_market_price_provider
from app.schemas.asset import MarketSymbolQuote
from app.services import asset_service, asset_transaction_service
from tests.test_account_balances_scope_postgres import _user_and_workspace
from tests.test_sync_holdings import (  # noqa: F401 - autouse fixture
    _MockProvider,
    _register_mock_provider,
)
from tests.test_synced_holding_ticker import _b3_holding, _FakeMarket, _quote, _sync


@pytest.mark.asyncio
async def test_sync_keeps_a_ticker_linked_by_another_request_during_its_lookup(postgres_sessions):
    async with postgres_sessions() as session:
        user, workspace = await _user_and_workspace(session, "home")
        connection = BankConnection(
            id=uuid.uuid4(),
            user_id=user.id,
            workspace_id=workspace.id,
            provider="mock",
            external_id="item-b3",
            institution_name="Mock Broker",
            credentials={"item_id": "item-b3"},
            status="active",
        )
        session.add(connection)
        await session.commit()
        user_id, connection_id = user.id, connection.id

    async def sync() -> None:
        async with postgres_sessions() as session:
            sync_user = await session.get(User, user_id)
            sync_connection = await session.get(BankConnection, connection_id)
            assert sync_user is not None and sync_connection is not None
            await _sync(session, sync_user, sync_connection)

    class _PickedMeanwhile(_FakeMarket):
        async def get_quote(self, symbol: str) -> Optional[MarketSymbolQuote]:
            async with postgres_sessions() as other:
                # Fail instead of hanging if the sync ever holds the row here.
                await other.execute(text("SET LOCAL lock_timeout = '5s'"))
                asset = (await other.execute(select(Asset))).scalar_one()
                picked = _FakeMarket({"PETR4.SA": _quote("PETR4.SA", 30.0)})
                await asset_service.link_market_ticker(other, asset, "PETR4.SA", market_provider=picked)
                await other.commit()
            return await super().get_quote(symbol)

    _MockProvider._holdings = [_b3_holding()]
    try:
        set_market_price_provider(_FakeMarket({}))
        await sync()
        # Nothing else changed at the bank, so the sync holds no lock on the
        # holding while it waits and the other request commits first.
        set_market_price_provider(_PickedMeanwhile({"PSSA3.SA": _quote("PSSA3.SA", 44.0)}))
        await sync()
    finally:
        set_market_price_provider(None)

    async with postgres_sessions() as session:
        asset = (await session.execute(select(Asset))).scalar_one()
        assert (asset.ticker, asset.last_price) == ("PETR4.SA", Decimal("30"))
        amounts = (await session.execute(select(AssetValue.amount))).scalars().all()
        assert amounts == [Decimal("210")]


@pytest.mark.asyncio
async def test_sync_keeps_the_cost_of_a_trade_typed_while_it_waits(postgres_sessions):
    """The trade commits while the sync waits for the holding (#2683)."""
    async with postgres_sessions() as session:
        user, workspace = await _user_and_workspace(session, "home")
        connection = BankConnection(
            id=uuid.uuid4(),
            user_id=user.id,
            workspace_id=workspace.id,
            provider="mock",
            external_id="item-b3",
            institution_name="Mock Broker",
            credentials={"item_id": "item-b3"},
            status="active",
        )
        session.add(connection)
        await session.commit()
        user_id, connection_id = user.id, connection.id

    holding = _b3_holding()
    async with postgres_sessions() as session:
        session.add(Asset(
            user_id=user_id, workspace_id=workspace.id, connection_id=connection_id,
            source="mock", external_id=holding.external_id, name=holding.name,
            type="stock", currency="BRL", units=Decimal("7"),
            valuation_method="market_price", ticker="PSSA3.SA", last_price=Decimal("44"),
        ))
        await session.commit()

    async def sync() -> None:
        async with postgres_sessions() as session:
            sync_user = await session.get(User, user_id)
            sync_connection = await session.get(BankConnection, connection_id)
            assert sync_user is not None and sync_connection is not None
            await _sync(session, sync_user, sync_connection)

    _MockProvider._holdings = [replace(holding, purchase_price=Decimal("1500"))]
    async with postgres_sessions() as typing:
        asset = (await typing.execute(select(Asset).with_for_update())).scalar_one()
        typing.add(AssetTransaction(
            asset_id=asset.id, workspace_id=asset.workspace_id, kind="buy",
            quantity=Decimal("7"), price=Decimal("20"), fee=Decimal("0"),
            date=date(2026, 1, 1), source="manual",
        ))
        await typing.flush()
        await asset_transaction_service.recompute_and_cache(typing, asset)
        await typing.flush()
        pid = await typing.scalar(text("SELECT pg_backend_pid()"))
        syncing = asyncio.create_task(sync())
        try:
            async with asyncio.timeout(10):
                while not await _blocks_someone(postgres_sessions, pid):
                    assert not syncing.done(), "the sync never waited for the holding"
                    await asyncio.sleep(0.05)
        finally:
            await typing.commit()
            await syncing

    async with postgres_sessions() as session:
        asset = (await session.execute(select(Asset))).scalar_one()
        assert asset.purchase_price == Decimal("140")


async def _blocks_someone(sessions, pid: int) -> bool:
    async with sessions() as session:
        return bool(await session.scalar(
            text("SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE :pid = ANY(pg_blocking_pids(pid)))"),
            {"pid": pid},
        ))
