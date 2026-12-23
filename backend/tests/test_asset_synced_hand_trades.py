"""Hand-recorded trades give a synced holding its cost, never its position.

The units stay the ones the bank connection reports (#1874); the buys and
sells typed by hand set the average price and the cost (#2683).
"""
import uuid
from datetime import date
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.models.asset import Asset
from app.models.asset_transaction import AssetTransaction
from app.models.import_log import ImportLog
from app.services import asset_import_service

pytestmark = pytest.mark.asyncio

BUY = {"kind": "buy", "quantity": 1, "price": 20, "date": "2026-01-01"}


@pytest_asyncio.fixture(params=["market_price", "manual"])
async def synced(request, session, test_user, test_workspace, test_connection) -> Asset:
    asset = Asset(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Petrobras", type="stock", currency="BRL", units=Decimal("100"),
        valuation_method=request.param, ticker="PETR4.SA",
        last_price=Decimal("30"), connection_id=test_connection.id,
        source="test", external_id="holding-1",
    )
    session.add(asset)
    await session.commit()
    return asset

@pytest_asyncio.fixture
async def market(session, test_user, test_workspace, test_connection) -> Asset:
    """A synced holding priced from the market: the one that takes hand trades."""
    asset = Asset(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Petrobras", type="stock", currency="BRL", units=Decimal("100"),
        valuation_method="market_price", ticker="PETR4.SA",
        last_price=Decimal("30"), connection_id=test_connection.id,
        source="test", external_id="holding-1",
    )
    session.add(asset)
    await session.commit()
    return asset


async def _post(client, auth_headers, asset, **body):
    return await client.post(
        f"/api/assets/{asset.id}/transactions", headers=auth_headers, json={**BUY, **body}
    )


async def _ledger(session):
    return (await session.execute(select(AssetTransaction))).scalars().all()


async def _row(session, asset, kind="buy", quantity="1", **fields) -> AssetTransaction:
    row = AssetTransaction(
        asset_id=asset.id, workspace_id=asset.workspace_id, kind=kind,
        quantity=Decimal(quantity), price=Decimal("20"), fee=Decimal("0"),
        **{"date": date(2026, 1, 1), "source": "manual", **fields},
    )
    session.add(row)
    await session.commit()
    return row


async def test_a_buy_by_hand_sets_the_cost_and_keeps_the_units(
    client, auth_headers, session, market
):
    resp = await _post(client, auth_headers, market, quantity=100, price=20, fee=5)
    assert resp.status_code == 201, resp.text
    assert resp.json()["units"] == 100
    await session.refresh(market)
    assert market.units == 100
    assert market.average_price == Decimal("20.05")
    assert [row.source for row in await _ledger(session)] == ["manual"]


async def test_two_buys_by_hand_average_their_prices(client, auth_headers, session, market):
    for price, day in (("20", "2026-01-01"), ("30", "2026-02-01")):
        resp = await _post(client, auth_headers, market, quantity=50, price=price, date=day)
        assert resp.status_code == 201, resp.text
    await session.refresh(market)
    assert market.units == 100
    assert market.average_price == Decimal("25")


async def test_a_sell_by_hand_records_the_gain_and_keeps_the_units(
    client, auth_headers, session, market
):
    await _row(session, market, quantity="10")
    resp = await _post(client, auth_headers, market, kind="sell", quantity=4, price=25, date="2026-02-01")
    assert resp.status_code == 201, resp.text
    await session.refresh(market)
    assert market.units == 100
    assert market.realized_gain == Decimal("20")
    assert market.sell_date is None


async def test_selling_every_hand_bought_unit_keeps_the_holding_open(
    client, auth_headers, session, market
):
    """The hand ledger is flat, but the bank still holds 100: never sold."""
    await _row(session, market, quantity="10")
    resp = await _post(client, auth_headers, market, kind="sell", quantity=10, price=25, date="2026-02-01")
    assert resp.status_code == 201, resp.text
    await session.refresh(market)
    assert market.units == 100
    assert market.sell_date is None
    assert market.average_price is None
    assert market.realized_gain == Decimal("50")


async def test_a_sell_beyond_the_hand_buys_is_refused(client, auth_headers, session, market):
    """The ledger checks its own units, not the provider's."""
    resp = await _post(client, auth_headers, market, kind="sell")
    assert resp.status_code == 422, resp.text
    assert "only 0 held" in resp.json()["detail"]
    assert await _ledger(session) == []


async def test_a_split_is_still_refused(client, auth_headers, session, market):
    await _row(session, market)
    resp = await client.post(
        f"/api/assets/{market.id}/transactions", headers=auth_headers,
        json={"kind": "split", "old_units": 1, "new_units": 2, "date": "2026-02-01"},
    )
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"].startswith("Splits can only be recorded")
    await session.refresh(market)
    assert market.units == 100


async def test_buying_by_ticker_lands_on_it_and_keeps_the_units(
    client, auth_headers, session, market
):
    resp = await client.post(
        "/api/assets/buy", headers=auth_headers,
        json={"ticker": "PETR4.SA", "quantity": 1, "price": 20, "date": "2026-01-01"},
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["id"] == str(market.id)
    await session.refresh(market)
    assert market.units == 100
    assert market.average_price == Decimal("20")


async def test_buy_by_ticker_with_two_synced_holdings_asks_which(
    client, auth_headers, session, market, test_user, test_workspace, test_connection
):
    twin = Asset(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Petrobras", type="stock", currency="BRL", units=Decimal("50"),
        valuation_method="market_price", ticker="PETR4.SA",
        last_price=Decimal("30"), connection_id=test_connection.id,
        source="test", external_id="holding-2",
    )
    session.add(twin)
    await session.commit()
    resp = await client.post(
        "/api/assets/buy", headers=auth_headers,
        json={"ticker": "PETR4.SA", "quantity": 1, "price": 20, "date": "2026-01-01"},
    )
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == (
        "This wallet has 2 synced holdings of PETR4.SA. Record the buy on the holding itself."
    )
    assert await _ledger(session) == []


async def test_a_hand_trade_can_be_edited(client, auth_headers, session, market):
    row = await _row(session, market)
    url = f"/api/assets/transactions/{row.id}"
    resp = await client.patch(url, headers=auth_headers, json={"quantity": 5, "price": 30})
    assert resp.status_code == 200, resp.text
    assert resp.json()["units"] == 100
    await session.refresh(market)
    assert market.average_price == Decimal("30")


async def test_a_hand_buy_survives_the_next_sync(session, market, test_connection):
    """The provider's history is not mirrored on top of the typed buy."""
    from typing import cast

    from app.providers.base import BankProvider, HoldingData, HoldingTradeData
    from app.services import asset_transaction_service
    from app.services.connection_service import _import_holding_trades

    await _row(session, market, quantity="100")
    await asset_transaction_service.recompute_and_cache(session, market)
    test_connection.settings = {"holding_trades": {}}
    await session.commit()

    class _Provider:
        async def get_holding_trades(self, credentials, holdings):
            trade = HoldingTradeData(
                external_id="t1", kind="buy", date=date(2026, 1, 1),
                quantity=Decimal("100"), price=Decimal("25"),
            )
            return {holding.external_id: [trade] for holding in holdings}

    holding = HoldingData(
        external_id="holding-1", name="Petrobras", currency="BRL",
        current_value=Decimal("3000"), quantity=Decimal("100"),
    )
    await _import_holding_trades(
        session, test_connection, cast(BankProvider, _Provider()), {}, [holding],
        {"holding-1": market},
    )
    await session.commit()
    await session.refresh(market)
    assert market.units == 100
    assert market.average_price == Decimal("20")
    assert market.purchase_price == Decimal("2000.00")
    assert [row.source for row in await _ledger(session)] == ["manual"]


async def test_a_holding_the_connection_values_takes_no_hand_trade(
    client, auth_headers, session, market
):
    """Its provider's trades keep landing on every sync: typed ones would add to them."""
    market.valuation_method = "manual"
    await session.commit()
    resp = await _post(client, auth_headers, market)
    assert resp.status_code == 422, resp.text
    assert "that values it" in resp.json()["detail"]
    assert await _ledger(session) == []


async def test_no_hand_trade_next_to_the_providers_trades(client, auth_headers, session, market):
    """Typed trades would count the same purchase twice and stop the mirroring."""
    await _row(session, market, quantity="100", source="test", external_id="t1")
    resp = await _post(client, auth_headers, market)
    assert resp.status_code == 422, resp.text
    assert "reports its trades" in resp.json()["detail"]
    by_ticker = await client.post(
        "/api/assets/buy", headers=auth_headers,
        json={"ticker": "PETR4.SA", "quantity": 1, "price": 20, "date": "2026-01-01"},
    )
    assert by_ticker.status_code == 422, by_ticker.text
    assert [row.source for row in await _ledger(session)] == ["test"]


async def test_the_holding_says_whether_the_provider_reported_trades(
    client, auth_headers, session, market
):
    url = f"/api/assets/{market.id}"
    assert (await client.get(url, headers=auth_headers)).json()["has_provider_trades"] is False
    await _row(session, market)
    assert (await client.get(url, headers=auth_headers)).json()["has_provider_trades"] is False
    await _row(session, market, source="test", external_id="t1")
    assert (await client.get(url, headers=auth_headers)).json()["has_provider_trades"] is True
    listed = (await client.get("/api/assets", headers=auth_headers)).json()
    assert [a["has_provider_trades"] for a in listed if a["id"] == str(market.id)] == [True]


@pytest.mark.parametrize("units", [None, "0"])
async def test_a_trade_is_refused_while_the_provider_reports_no_units(
    client, auth_headers, session, market, units
):
    """Nothing to keep: the typed buy would make up units the bank does not hold."""
    market.units = None if units is None else Decimal(units)
    await session.commit()
    resp = await _post(client, auth_headers, market)
    assert resp.status_code == 422, resp.text
    assert "reports no units" in resp.json()["detail"]
    by_ticker = await client.post(
        "/api/assets/buy", headers=auth_headers,
        json={"ticker": "PETR4.SA", "quantity": 1, "price": 20, "date": "2026-01-01"},
    )
    assert by_ticker.status_code == 422, by_ticker.text
    assert "reports no units" in by_ticker.json()["detail"]
    await session.refresh(market)
    assert market.units == (None if units is None else Decimal(units))
    assert await _ledger(session) == []


@pytest.mark.parametrize("units", [None, "0"])
async def test_only_the_note_is_edited_while_the_provider_reports_no_units(
    client, auth_headers, session, market, units
):
    row = await _row(session, market)
    market.units = None if units is None else Decimal(units)
    await session.commit()
    url = f"/api/assets/transactions/{row.id}"
    refused = await client.patch(url, headers=auth_headers, json={"quantity": 5})
    assert refused.status_code == 422, refused.text
    assert "reports no units" in refused.json()["detail"]
    noted = await client.patch(url, headers=auth_headers, json={"notes": "old entry"})
    assert noted.status_code == 200, noted.text
    await session.refresh(row)
    assert (row.quantity, row.notes) == (Decimal("1"), "old entry")


async def test_a_provider_trade_stays_read_only(client, auth_headers, session, synced):
    row = await _row(session, synced, source="test")
    url = f"/api/assets/transactions/{row.id}"
    edited = await client.patch(url, headers=auth_headers, json={"quantity": 5})
    assert edited.status_code == 409, edited.text
    deleted = await client.delete(url, headers=auth_headers)
    assert deleted.status_code == 409, deleted.text


async def test_deleting_an_existing_trade_keeps_the_units(client, auth_headers, session, synced):
    row = await _row(session, synced)
    resp = await client.delete(f"/api/assets/transactions/{row.id}", headers=auth_headers)
    assert resp.status_code in (200, 204), resp.text
    await session.refresh(synced)
    assert synced.units == 100
    assert synced.sell_date is None


async def test_deleting_a_buy_does_not_mark_the_holding_sold(
    client, auth_headers, session, synced
):
    """The sell left behind replays to zero units, but the bank still holds 100."""
    row = await _row(session, synced)
    await _row(session, synced, kind="sell", date=date(2026, 2, 1))
    resp = await client.delete(f"/api/assets/transactions/{row.id}", headers=auth_headers)
    # Accepted, or refused because the sell depends on it: never a closed holding.
    assert resp.status_code in (200, 422), resp.text
    await session.refresh(synced)
    assert synced.units == 100
    assert synced.sell_date is None


async def test_deleting_the_sell_that_closed_it_reopens_it(
    client, auth_headers, session, synced
):
    await _row(session, synced, quantity="10")
    sell = await _row(session, synced, kind="sell", quantity="10", date=date(2026, 2, 1))
    synced.units, synced.sell_date = Decimal("0"), date(2026, 2, 1)
    await session.commit()
    resp = await client.delete(f"/api/assets/transactions/{sell.id}", headers=auth_headers)
    assert resp.status_code in (200, 204), resp.text
    await session.refresh(synced)
    assert synced.units == 10
    assert synced.sell_date is None


async def test_undoing_an_import_keeps_the_holding(
    session, test_user, test_workspace, synced
):
    log = ImportLog(
        user_id=test_user.id, workspace_id=test_workspace.id, entity="asset_orders",
        filename="orders.csv", format="csv", transaction_count=1,
    )
    session.add(log)
    await session.flush()
    await _row(session, synced, source="import", import_id=log.id)
    assert await asset_import_service.undo_import(session, test_workspace.id, log) == 1
    kept = await session.get(Asset, synced.id)
    assert kept is not None
    assert kept.units == 100
