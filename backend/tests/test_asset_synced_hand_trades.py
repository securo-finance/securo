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
    client, auth_headers, session, synced
):
    resp = await client.post(
        f"/api/assets/{synced.id}/transactions", headers=auth_headers,
        json={"kind": "buy", "quantity": 100, "price": 20, "fee": 5, "date": "2026-01-01"},
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["units"] == 100
    await session.refresh(synced)
    assert synced.units == 100
    assert synced.average_price == Decimal("20.05")
    row = (await session.execute(select(AssetTransaction))).scalar_one()
    assert row.source == "manual"


async def test_two_buys_by_hand_average_their_prices(client, auth_headers, session, synced):
    for price, day in (("20", "2026-01-01"), ("30", "2026-02-01")):
        resp = await client.post(
            f"/api/assets/{synced.id}/transactions", headers=auth_headers,
            json={"kind": "buy", "quantity": 50, "price": price, "date": day},
        )
        assert resp.status_code == 201, resp.text
    await session.refresh(synced)
    assert synced.units == 100
    assert synced.average_price == Decimal("25")


async def test_a_sell_by_hand_records_the_gain_and_keeps_the_units(
    client, auth_headers, session, synced
):
    await _row(session, synced, quantity="10")
    resp = await client.post(
        f"/api/assets/{synced.id}/transactions", headers=auth_headers,
        json={"kind": "sell", "quantity": 4, "price": 25, "date": "2026-02-01"},
    )
    assert resp.status_code == 201, resp.text
    await session.refresh(synced)
    assert synced.units == 100
    assert synced.realized_gain == Decimal("20")
    assert synced.sell_date is None


async def test_a_sell_beyond_the_hand_buys_is_refused(client, auth_headers, session, synced):
    """The ledger checks its own units, not the provider's."""
    resp = await client.post(
        f"/api/assets/{synced.id}/transactions", headers=auth_headers, json={**BUY, "kind": "sell"}
    )
    assert resp.status_code == 422, resp.text
    assert (await session.execute(select(AssetTransaction))).first() is None


async def test_a_split_is_still_refused(client, auth_headers, session, synced):
    await _row(session, synced)
    resp = await client.post(
        f"/api/assets/{synced.id}/transactions", headers=auth_headers,
        json={"kind": "split", "old_units": 1, "new_units": 2, "date": "2026-02-01"},
    )
    assert resp.status_code == 422, resp.text
    await session.refresh(synced)
    assert synced.units == 100


async def test_buying_by_ticker_lands_on_it_and_keeps_the_units(
    client, auth_headers, session, synced
):
    synced.valuation_method = "market_price"  # the only kind a ticker matches
    await session.commit()
    resp = await client.post(
        "/api/assets/buy", headers=auth_headers,
        json={"ticker": "PETR4.SA", "quantity": 1, "price": 20, "date": "2026-01-01"},
    )
    assert resp.status_code in (200, 201), resp.text
    assert resp.json()["id"] == str(synced.id)
    await session.refresh(synced)
    assert synced.units == 100
    assert synced.average_price == Decimal("20")


async def test_a_hand_trade_can_be_edited(client, auth_headers, session, synced):
    row = await _row(session, synced)
    url = f"/api/assets/transactions/{row.id}"
    resp = await client.patch(url, headers=auth_headers, json={"quantity": 5, "price": 30})
    assert resp.status_code == 200, resp.text
    assert resp.json()["units"] == 100
    await session.refresh(synced)
    assert synced.average_price == Decimal("30")


@pytest.mark.parametrize("units", [None, "0"])
async def test_a_trade_is_refused_while_the_provider_reports_no_units(
    client, auth_headers, session, synced, units
):
    """Nothing to keep: the typed buy would make up units the bank does not hold."""
    synced.units = None if units is None else Decimal(units)
    await session.commit()
    resp = await client.post(
        f"/api/assets/{synced.id}/transactions", headers=auth_headers, json=BUY
    )
    assert resp.status_code == 422, resp.text
    assert "reports no units" in resp.json()["detail"]
    await session.refresh(synced)
    assert synced.units == (None if units is None else Decimal(units))
    assert (await session.execute(select(AssetTransaction))).first() is None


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
