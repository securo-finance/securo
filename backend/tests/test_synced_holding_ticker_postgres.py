"""A ticker picked by hand while a sync looks up its own, with real row locks."""

import uuid
from decimal import Decimal
from typing import Optional

import pytest
from sqlalchemy import select, text

from app.models.asset import Asset
from app.models.asset_value import AssetValue
from app.models.bank_connection import BankConnection
from app.models.user import User
from app.providers.market_price import set_market_price_provider
from app.schemas.asset import MarketSymbolQuote
from app.services import asset_service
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
