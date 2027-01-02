"""Hand-recorded trades give a synced holding its cost, never its position.

The units stay the ones the bank connection reports (#1874); the buys and
sells typed by hand set the average price and the cost (#2683).
"""
import uuid
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import select, update

from app.models.asset import (
    PROVIDER_SELL_DATE_METADATA_KEY,
    UNCONFIRMED_WITHDRAWAL_METADATA_KEY,
    Asset,
)
from app.models.asset_transaction import AssetTransaction
from app.models.asset_value import AssetValue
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
        quantity=Decimal(quantity), fee=Decimal("0"),
        **{"price": Decimal("20"), "date": date(2026, 1, 1), "source": "manual", **fields},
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


async def _sync(session, connection, monkeypatch, **holding) -> None:
    """One sync in which the provider reports the `market` holding."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.providers.base import HoldingData
    from app.services import connection_service

    reported = replace(
        HoldingData(
            external_id="holding-1", name="Petrobras", currency="BRL",
            current_value=Decimal("3000"), quantity=Decimal("100"),
        ),
        **holding,
    )
    provider = SimpleNamespace(
        name="test", get_holdings=AsyncMock(return_value=[reported])
    )
    monkeypatch.setattr(connection_service, "get_provider", lambda name, **_: provider)
    connection.provider = "test"
    await connection_service._sync_holdings(session, connection.user_id, connection, {})
    provider.get_holdings.assert_awaited_once()
    await session.commit()


@pytest.mark.parametrize("path", ["add", "edit"])
async def test_a_hand_trade_never_reopens_a_holding_the_bank_closed(
    client, auth_headers, session, market, test_connection, monkeypatch, path
):
    """The closing day stays the one the sync recorded, also after the next one."""
    row = await _row(session, market) if path == "edit" else None
    closed_on = date(2026, 3, 1)
    market.sell_date = closed_on
    market.sell_price = Decimal("2900")
    market.external_metadata = {PROVIDER_SELL_DATE_METADATA_KEY: closed_on.isoformat()}
    await session.commit()

    if row is not None:
        resp = await client.patch(
            f"/api/assets/transactions/{row.id}", headers=auth_headers, json={"price": 30}
        )
    else:
        resp = await _post(client, auth_headers, market)
    assert resp.status_code in (200, 201), resp.text
    assert resp.json()["id"] == str(market.id)
    assert resp.json()["is_sold"] is True
    await session.refresh(market)
    assert (market.sell_date, market.sell_price) == (closed_on, Decimal("2900"))
    assert market.average_price == Decimal("30" if path == "edit" else "20")
    # No value is stored after the closing day.
    assert (await session.scalars(select(AssetValue))).all() == []

    await _sync(
        session, test_connection, monkeypatch,
        quantity=Decimal("0"), current_value=Decimal("0"), is_withdrawn=True,
    )
    await session.refresh(market)
    assert market.sell_date == closed_on
    assert (market.external_metadata or {})[PROVIDER_SELL_DATE_METADATA_KEY] == closed_on.isoformat()


async def _closed_by_the_bank(session, asset, closed_on=date(2026, 3, 1)) -> date:
    asset.sell_date = closed_on
    asset.external_metadata = {PROVIDER_SELL_DATE_METADATA_KEY: closed_on.isoformat()}
    await session.commit()
    return closed_on


async def _buy_by_ticker(client, auth_headers, group_id=None):
    return await client.post(
        "/api/assets/buy", headers=auth_headers,
        json={
            "ticker": "PETR4.SA", "quantity": 1, "price": 20, "date": "2026-04-01",
            "group_id": str(group_id) if group_id else None,
        },
    )


async def test_buying_a_ticker_again_after_the_bank_closed_it_opens_a_new_holding(
    client, auth_headers, session, market, test_connection, monkeypatch
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.schemas.asset import MarketSymbolQuote
    from app.services import asset_transaction_service

    closed_on = await _closed_by_the_bank(session, market)
    quote = MarketSymbolQuote(
        symbol="PETR4.SA", name="Petrobras", price=30.0, currency="BRL", quote_type="EQUITY",
    )
    monkeypatch.setattr(
        asset_transaction_service, "get_market_price_provider",
        lambda: SimpleNamespace(get_quote=AsyncMock(return_value=quote)),
    )

    resp = await _buy_by_ticker(client, auth_headers)
    assert resp.status_code == 201, resp.text
    opened = resp.json()
    assert opened["id"] != str(market.id)
    assert (opened["units"], opened["is_sold"], opened["connection_id"]) == (1, False, None)

    await _sync(
        session, test_connection, monkeypatch,
        quantity=Decimal("0"), current_value=Decimal("0"), is_withdrawn=True,
    )
    await session.refresh(market)
    assert (market.units, market.sell_date) == (100, closed_on)
    assert [str(row.asset_id) for row in await _ledger(session)] == [opened["id"]]
    listed = (await client.get("/api/assets", headers=auth_headers)).json()
    assert [a["units"] for a in listed if a["id"] == opened["id"]] == [1]


async def test_buy_by_ticker_picks_the_open_holding_next_to_a_closed_one(
    client, auth_headers, session, market, test_user, test_workspace, test_connection
):
    """One closed and one open synced holding are no longer two to choose from."""
    still_held = Asset(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Petrobras", type="stock", currency="BRL", units=Decimal("50"),
        valuation_method="market_price", ticker="PETR4.SA",
        last_price=Decimal("30"), connection_id=test_connection.id,
        source="test", external_id="holding-2",
    )
    session.add(still_held)
    await _closed_by_the_bank(session, market)
    resp = await _buy_by_ticker(client, auth_headers)
    assert resp.status_code == 201, resp.text
    assert (resp.json()["id"], resp.json()["units"]) == (str(still_held.id), 50)


BANK = {"purchase_price": Decimal("2500"), "purchase_date": date(2025, 6, 1)}


async def _cost(session, asset) -> tuple[Decimal | None, date | None]:
    await session.refresh(asset)
    return asset.purchase_price, asset.purchase_date


async def _bank_day_values(session) -> list[Decimal]:
    query = select(AssetValue.amount).where(AssetValue.date == BANK["purchase_date"])
    return list((await session.scalars(query)).all())


BANKS_COST = (Decimal("2500"), date(2025, 6, 1))
PARTIAL_LEDGERS_COST = (Decimal("100"), date(2026, 1, 1))
LEDGERS_COST = (Decimal("2000"), date(2026, 1, 1))


@pytest.mark.parametrize(
    "held, orders, expected",
    [
        ("100", [("buy", "100")], LEDGERS_COST),
        # Within the rounding the trades of a position are allowed.
        ("100", [("buy", "99.99995")], (Decimal("2000"), date(2026, 1, 1))),
        ("100", [("buy", "99.999")], BANKS_COST),
        ("100", [("buy", "5")], BANKS_COST),
        ("100", [("buy", "5"), ("sell", "5")], BANKS_COST),
        ("0", [("buy", "5"), ("sell", "5")], BANKS_COST),
        ("100", [("buy", "120")], BANKS_COST),
        # The allowance follows the largest lot, not the position.
        ("100", [("buy", "1000"), ("sell", "899.9995")], (Decimal("2000.01"), date(2026, 1, 1))),
    ],
    ids=[
        "whole", "rounding", "beyond-rounding", "partial", "cancelled-out",
        "cancelled-out-of-none", "more-than-held", "large-lot",
    ],
)
async def test_the_sync_takes_the_ledgers_cost_only_when_it_covers_the_position(
    session, market, test_connection, monkeypatch, held, orders, expected
):
    """Imported before the sync, over the cost an earlier one wrote."""
    for kind, quantity in orders:
        await _row(session, market, kind=kind, quantity=quantity, source="import")

    await _sync(session, test_connection, monkeypatch, quantity=Decimal(held), **BANK)

    assert await _cost(session, market) == expected
    assert market.units == Decimal(held)
    assert (market.average_price is None) == (expected == BANKS_COST)
    assert await _bank_day_values(session) == ([Decimal("2500")] if expected == BANKS_COST else [])


async def test_adding_editing_and_deleting_settle_the_cost_without_a_sync(
    client, auth_headers, session, market, test_connection, monkeypatch
):
    await _sync(session, test_connection, monkeypatch, **BANK)

    resp = await _post(client, auth_headers, market, quantity=5, price=20)
    assert resp.status_code == 201, resp.text
    assert await _cost(session, market) == BANKS_COST
    assert await _bank_day_values(session) == [Decimal("2500")]

    url = f"/api/assets/transactions/{(await _ledger(session))[0].id}"
    resp = await client.patch(url, headers=auth_headers, json={"quantity": 100})
    assert resp.status_code == 200, resp.text
    assert await _cost(session, market) == LEDGERS_COST
    assert await _bank_day_values(session) == []

    resp = await client.patch(url, headers=auth_headers, json={"quantity": 5})
    assert resp.status_code == 200, resp.text
    assert await _cost(session, market) == BANKS_COST
    assert await _bank_day_values(session) == [Decimal("2500")]

    await client.patch(url, headers=auth_headers, json={"quantity": 100})
    resp = await client.delete(url, headers=auth_headers)
    assert resp.status_code in (200, 204), resp.text
    assert await _cost(session, market) == BANKS_COST
    assert await _bank_day_values(session) == [Decimal("2500")]


async def test_importing_and_undoing_settle_the_cost_without_a_sync(
    session, market, test_connection, monkeypatch, test_user, test_workspace
):
    from app.schemas.asset_import import AssetOrderImport

    await _sync(session, test_connection, monkeypatch, **BANK)
    summary = await asset_import_service.import_orders(
        session, test_workspace.id, test_user.id,
        [AssetOrderImport(
            row=2, ticker="PETR4.SA", kind="buy", date=date(2026, 1, 1),
            quantity=Decimal("5"), price=Decimal("20"),
        )],
        group_id=market.group_id,
    )
    assert summary["imported"] == 1, summary
    assert await _cost(session, market) == BANKS_COST
    assert await _bank_day_values(session) == [Decimal("2500")]

    log = await session.get(ImportLog, uuid.UUID(summary["import_log_id"]))
    await asset_import_service.undo_import(session, test_workspace.id, log)
    assert await _cost(session, market) == BANKS_COST


async def test_a_position_that_stops_matching_goes_back_to_the_banks_cost(
    client, auth_headers, session, market, test_connection, monkeypatch
):
    resp = await _post(client, auth_headers, market, quantity=100, price=20)
    assert resp.status_code == 201, resp.text
    await _sync(session, test_connection, monkeypatch, **BANK)
    assert await _cost(session, market) == LEDGERS_COST

    await _sync(session, test_connection, monkeypatch, quantity=Decimal("120"), **BANK)
    assert await _cost(session, market) == BANKS_COST
    assert await _bank_day_values(session) == [Decimal("2500")]

    # A later payload without the cost does not lose the one reported.
    await _sync(session, test_connection, monkeypatch, quantity=Decimal("120"))
    assert await _cost(session, market) == BANKS_COST


async def test_the_bank_starting_to_report_a_cost_replaces_a_partial_ledgers(
    client, auth_headers, session, market, test_connection, monkeypatch
):
    await _sync(session, test_connection, monkeypatch)
    resp = await _post(client, auth_headers, market, quantity=5, price=20)
    assert resp.status_code == 201, resp.text
    assert await _cost(session, market) == PARTIAL_LEDGERS_COST

    await _sync(session, test_connection, monkeypatch, **BANK)
    assert await _cost(session, market) == BANKS_COST


async def test_a_closure_keeps_the_banks_cost_to_go_back_to(
    client, auth_headers, session, market, test_connection, monkeypatch
):
    await _sync(session, test_connection, monkeypatch, **BANK)
    resp = await _post(client, auth_headers, market, quantity=5, price=20)
    assert resp.status_code == 201, resp.text

    await _sync(
        session, test_connection, monkeypatch,
        quantity=Decimal("0"), current_value=Decimal("0"), is_withdrawn=True,
    )
    url = f"/api/assets/transactions/{(await _ledger(session))[0].id}"
    resp = await client.patch(url, headers=auth_headers, json={"price": 30})
    assert resp.status_code == 200, resp.text
    assert await _cost(session, market) == BANKS_COST


async def _left_by_an_earlier_sync(session, asset, price="2500") -> None:
    """The cost on the row and the value dated on its day, with no notes."""
    asset.purchase_price, asset.purchase_date = Decimal(price), date(2025, 6, 1)
    session.add(AssetValue(
        asset_id=asset.id, amount=Decimal("2500"), gross_amount=Decimal("2500"),
        date=date(2025, 6, 1), source="sync",
    ))
    await session.commit()


# The bank's cost moves after a partial redemption; the dated value does not.
@pytest.mark.parametrize("price", ["2500", "2400"], ids=["as-dated", "changed-since"])
async def test_a_holding_synced_before_the_cost_was_noted_keeps_it(
    client, auth_headers, session, market, price
):
    await _left_by_an_earlier_sync(session, market, price)

    resp = await _post(client, auth_headers, market, quantity=5, price=20)
    assert resp.status_code == 201, resp.text
    assert await _cost(session, market) == (Decimal(price), date(2025, 6, 1))
    assert await _bank_day_values(session) == [Decimal("2500")]


@pytest.mark.parametrize(
    "payload",
    [{}, {"is_withdrawn": True, "quantity": Decimal("0"), "current_value": Decimal("0")}],
    ids=["no-cost", "withdrawn"],
)
async def test_a_sync_without_a_cost_keeps_the_one_of_an_earlier_sync(
    session, market, test_connection, monkeypatch, payload
):
    await _left_by_an_earlier_sync(session, market)
    await _row(session, market, quantity="5", source="import")
    market.realized_gain = Decimal("0")
    await session.commit()

    await _sync(session, test_connection, monkeypatch, **payload)

    assert await _cost(session, market) == BANKS_COST


@pytest.mark.parametrize(
    "reported, expected",
    [("2400", Decimal("2400")), ("0", Decimal("2500"))],
    ids=["another-cost", "zero"],
)
async def test_a_closure_takes_the_cost_its_payload_reports(
    client, auth_headers, session, market, test_connection, monkeypatch, reported, expected
):
    await _sync(session, test_connection, monkeypatch, **BANK)
    resp = await _post(client, auth_headers, market, quantity=5, price=20)
    assert resp.status_code == 201, resp.text

    await _sync(
        session, test_connection, monkeypatch, quantity=Decimal("0"),
        current_value=Decimal("0"), is_withdrawn=True, purchase_price=Decimal(reported),
    )

    assert (await _cost(session, market))[0] == expected


async def test_a_zero_cost_from_the_provider_is_no_cost(
    client, auth_headers, session, market, test_connection, monkeypatch
):
    await _sync(
        session, test_connection, monkeypatch, **{**BANK, "purchase_price": Decimal("0")}
    )
    # A zero is no value to start the chart from either.
    assert await _bank_day_values(session) == []
    resp = await _post(client, auth_headers, market, quantity=5, price=20)
    assert resp.status_code == 201, resp.text
    assert await _cost(session, market) == PARTIAL_LEDGERS_COST


async def test_the_zero_value_an_earlier_sync_dated_goes_when_the_ledger_takes_over(
    client, auth_headers, session, market
):
    market.purchase_price, market.purchase_date = Decimal("0"), date(2025, 6, 1)
    session.add(AssetValue(
        asset_id=market.id, amount=Decimal("0"), gross_amount=Decimal("0"),
        date=date(2025, 6, 1), source="sync",
    ))
    await session.commit()
    resp = await _post(client, auth_headers, market, quantity=5, price=20)
    assert resp.status_code == 201, resp.text
    assert await _cost(session, market) == PARTIAL_LEDGERS_COST
    assert await _bank_day_values(session) == []


# Both rows carry a cost that is not the bank's on the day it dated a value.
@pytest.mark.parametrize(
    "price, gain",
    [(None, None), (Decimal("100"), Decimal("0"))],
    ids=["cost-cleared", "imported-that-day"],
)
async def test_a_ledgers_cost_on_the_banks_day_is_not_taken_for_the_banks(
    client, auth_headers, session, market, price, gain
):
    await _left_by_an_earlier_sync(session, market)
    market.purchase_price, market.realized_gain = price, gain
    await session.commit()
    if gain is not None:
        await _row(session, market, quantity="5", source="import", date=date(2025, 6, 1))

    for _ in range(2):
        resp = await _post(client, auth_headers, market, quantity=5, price=20, date="2025-06-01")
        assert resp.status_code == 201, resp.text

    expected = Decimal("300") if gain is not None else Decimal("200")
    assert (await _cost(session, market))[0] == expected


async def test_an_undated_cost_an_earlier_sync_left_is_kept(
    client, auth_headers, session, market
):
    market.purchase_price = Decimal("2500")
    await session.commit()
    for _ in range(2):
        resp = await _post(client, auth_headers, market, quantity=5, price=20)
        assert resp.status_code == 201, resp.text
        assert await _cost(session, market) == (Decimal("2500"), None)


async def test_a_cost_typed_where_the_bank_reports_none_gives_way_to_the_ledger(
    client, auth_headers, session, market, test_connection, monkeypatch
):
    await _sync(session, test_connection, monkeypatch)
    resp = await client.patch(
        f"/api/assets/{market.id}", headers=auth_headers, json={"purchase_price": 1800}
    )
    assert resp.status_code == 200, resp.text
    resp = await _post(client, auth_headers, market, quantity=5, price=20)
    assert resp.status_code == 201, resp.text
    assert await _cost(session, market) == PARTIAL_LEDGERS_COST


async def test_the_day_typed_next_to_an_undated_cost_comes_back(
    client, auth_headers, session, market, test_connection, monkeypatch
):
    """Also after a while in which the trades covered the position."""
    cost = {"purchase_price": Decimal("2500")}
    await _sync(session, test_connection, monkeypatch, **cost)
    resp = await client.patch(
        f"/api/assets/{market.id}", headers=auth_headers, json={"purchase_date": "2025-06-01"}
    )
    assert resp.status_code == 200, resp.text
    await _sync(session, test_connection, monkeypatch, **cost)

    resp = await _post(client, auth_headers, market, quantity=100, price=20)
    assert resp.status_code == 201, resp.text
    assert await _cost(session, market) == LEDGERS_COST
    url = f"/api/assets/transactions/{(await _ledger(session))[0].id}"
    resp = await client.patch(url, headers=auth_headers, json={"quantity": 5})
    assert resp.status_code == 200, resp.text

    assert await _cost(session, market) == BANKS_COST
    # The bank dated nothing, so no value is made up on the typed day.
    assert await _bank_day_values(session) == []


async def test_a_day_an_earlier_sync_left_outlives_an_undated_cost(
    client, auth_headers, session, market, test_connection, monkeypatch
):
    market.purchase_date = date(2025, 6, 1)
    await session.commit()
    await _sync(session, test_connection, monkeypatch, purchase_price=Decimal("2500"))

    resp = await _post(client, auth_headers, market, quantity=5, price=20)
    assert resp.status_code == 201, resp.text

    assert await _cost(session, market) == BANKS_COST


# A holding the user marked as sold takes the ledger's units when its bank reports none.
@pytest.mark.parametrize(
    "units, sold_on", [(None, None), (Decimal("0"), date(2026, 3, 1))], ids=["unreported", "zero-sold"]
)
async def test_imported_orders_do_not_cover_a_position_the_bank_gives_no_units(
    session, market, test_connection, monkeypatch, test_user, test_workspace, units, sold_on
):
    from app.schemas.asset_import import AssetOrderImport

    market.units, market.sell_date = units, sold_on
    await session.commit()
    await _sync(session, test_connection, monkeypatch, quantity=units, **BANK)
    summary = await asset_import_service.import_orders(
        session, test_workspace.id, test_user.id,
        [AssetOrderImport(
            row=2, ticker="PETR4.SA", kind="buy", date=date(2026, 1, 1),
            quantity=Decimal("5"), price=Decimal("20"),
        )],
        group_id=market.group_id,
    )
    assert summary["imported"] == 1, summary
    assert await _cost(session, market) == BANKS_COST

    await _sync(session, test_connection, monkeypatch, quantity=units, **BANK)
    assert await _cost(session, market) == BANKS_COST

    await _sync(session, test_connection, monkeypatch, quantity=Decimal("5"), **BANK)
    assert await _cost(session, market) == PARTIAL_LEDGERS_COST


# The row holds the ledger's cost by then: only the notes have the bank's.
@pytest.mark.parametrize(
    "dated, payload",
    [
        (True, {"quantity": Decimal("120")}),
        (False, {"quantity": Decimal("120")}),
        (True, {"quantity": Decimal("0"), "current_value": Decimal("0"), "is_withdrawn": True}),
    ],
    ids=["dated", "undated", "closure"],
)
async def test_a_payload_without_the_cost_keeps_it_while_the_ledger_covers(
    client, auth_headers, session, market, test_connection, monkeypatch, dated, payload
):
    if not dated:
        market.purchase_date = BANK["purchase_date"]
        await session.commit()
    cost = BANK if dated else {"purchase_price": BANK["purchase_price"]}
    await _sync(session, test_connection, monkeypatch, **cost)
    resp = await _post(client, auth_headers, market, quantity=100, price=20)
    assert resp.status_code == 201, resp.text
    assert await _cost(session, market) == LEDGERS_COST

    await _sync(session, test_connection, monkeypatch, **payload)
    url = f"/api/assets/transactions/{(await _ledger(session))[0].id}"
    resp = await client.patch(url, headers=auth_headers, json={"quantity": 5})
    assert resp.status_code == 200, resp.text
    assert await _cost(session, market) == BANKS_COST
    assert await _bank_day_values(session) == ([Decimal("2500")] if dated else [])


async def test_trades_covering_a_holding_synced_before_the_cost_was_noted(
    client, auth_headers, session, market
):
    await _left_by_an_earlier_sync(session, market)
    resp = await _post(client, auth_headers, market, quantity=100, price=20)
    assert resp.status_code == 201, resp.text
    assert await _cost(session, market) == LEDGERS_COST
    assert await _bank_day_values(session) == []


async def _valued(session, asset, day, amount, source="sync") -> None:
    session.add(AssetValue(
        asset_id=asset.id, amount=Decimal(amount), date=day, source=source,
        gross_amount=Decimal(amount) if source == "sync" else None,
    ))
    await session.commit()


async def test_a_valuation_of_one_unit_on_the_purchase_day_outlives_a_covering_ledger(
    client, auth_headers, session, market, test_connection, monkeypatch
):
    """A snapshot of a single unit carries no unit price, as the dated cost."""
    await _valued(session, market, BANK["purchase_date"], "3000")
    await _sync(session, test_connection, monkeypatch, quantity=Decimal("1"), **BANK)

    resp = await _post(client, auth_headers, market, quantity=1, price=20)
    assert resp.status_code == 201, resp.text

    assert await _cost(session, market) == (Decimal("20"), date(2026, 1, 1))
    assert await _bank_day_values(session) == [Decimal("3000")]


async def test_a_valuation_on_the_day_of_the_purchase_and_the_sync_is_kept(
    session, market, test_connection, monkeypatch
):
    """The day's valuation takes the place of the dated cost, and stays when
    the ledger takes over, even where it says the same amount."""
    from app.core.app_clock import app_today
    from app.services.connection_service import _drop_historical_seed

    market.valuation_method, market.ticker = "manual", None
    await session.commit()
    await _sync(
        session, test_connection, monkeypatch, quantity=Decimal("1"),
        purchase_price=Decimal("3000"), purchase_date=app_today(), gross_value=Decimal("3000"),
    )
    await session.refresh(market)

    await _drop_historical_seed(session, market, app_today())
    await session.commit()

    values = (await session.scalars(select(AssetValue.amount))).all()
    assert list(values) == [Decimal("3000")]


@pytest.mark.parametrize("noted", [True, False], ids=["noted", "earlier-sync"])
async def test_a_value_typed_before_the_purchase_day_does_not_keep_the_dated_cost(
    client, auth_headers, session, market, test_connection, monkeypatch, noted
):
    await _valued(session, market, date(2025, 5, 1), "2200", source="manual")
    if noted:
        await _sync(session, test_connection, monkeypatch, **BANK)
    else:
        await _left_by_an_earlier_sync(session, market)
    assert await _bank_day_values(session) == [Decimal("2500")]

    resp = await _post(client, auth_headers, market, quantity=100, price=20)
    assert resp.status_code == 201, resp.text

    assert await _cost(session, market) == LEDGERS_COST
    assert await _bank_day_values(session) == []
    typed = select(AssetValue.amount).where(AssetValue.source == "manual")
    assert list((await session.scalars(typed)).all()) == [Decimal("2200")]


async def test_the_dated_cost_goes_after_the_banks_cost_changed(
    client, auth_headers, session, market, test_connection, monkeypatch
):
    """The sync noted the day, so the amount need not match today's cost."""
    await _sync(session, test_connection, monkeypatch, **BANK)
    await _sync(
        session, test_connection, monkeypatch, **{**BANK, "purchase_price": Decimal("2400")}
    )
    assert await _bank_day_values(session) == [Decimal("2500")]

    resp = await _post(client, auth_headers, market, quantity=100, price=20)
    assert resp.status_code == 201, resp.text
    assert await _bank_day_values(session) == []


@pytest.mark.parametrize(
    "value",
    [{"price": Decimal("25")}, {"gross_amount": Decimal("2600")}],
    ids=["priced", "net-of-tax"],
)
async def test_a_real_valuation_on_the_purchase_day_does_not_make_the_cost_the_banks(
    client, auth_headers, session, market, value
):
    market.purchase_price, market.purchase_date = Decimal("1800"), date(2025, 6, 1)
    market.realized_gain = Decimal("0")
    session.add(AssetValue(
        asset_id=market.id, date=date(2025, 6, 1), source="sync",
        **{"amount": Decimal("2500"), "gross_amount": Decimal("2500"), **value},
    ))
    await session.commit()
    resp = await _post(client, auth_headers, market, quantity=5, price=20)
    assert resp.status_code == 201, resp.text
    assert await _cost(session, market) == PARTIAL_LEDGERS_COST


async def test_a_disconnected_holding_takes_its_ledgers_cost(
    client, auth_headers, session, market, test_connection, monkeypatch
):
    await _sync(session, test_connection, monkeypatch, **BANK)
    market.connection_id = None
    await session.commit()
    resp = await _post(client, auth_headers, market, quantity=5, price=20)
    assert resp.status_code == 201, resp.text
    assert await _cost(session, market) == PARTIAL_LEDGERS_COST


async def test_a_payload_cannot_set_the_reserved_cost_keys(
    client, auth_headers, session, market, test_connection, monkeypatch
):
    await _sync(session, test_connection, monkeypatch, metadata={
        "_securo_provider_cost": "1", "_securo_provider_cost_date": "2025-06-01",
        "_securo_provider_units": "7", "_securo_own_purchase_date": "2025-06-01",
        "_securo_cost_seed_date": "2025-06-01",
    })
    await session.refresh(market)
    assert "_securo_cost_seed_date" not in market.external_metadata
    resp = await _post(client, auth_headers, market, quantity=5, price=20)
    assert resp.status_code == 201, resp.text
    assert await _cost(session, market) == PARTIAL_LEDGERS_COST


async def test_the_day_the_ledger_wrote_is_not_the_holdings_own(
    client, auth_headers, session, market, test_connection, monkeypatch
):
    """An undated bank cost must not borrow the first trade's day."""
    resp = await _post(client, auth_headers, market, quantity=5, price=20)
    assert resp.status_code == 201, resp.text
    await _sync(session, test_connection, monkeypatch, purchase_price=Decimal("2500"))
    assert await _cost(session, market) == (Decimal("2500"), None)


async def test_restoring_the_cost_leaves_a_sale_the_user_recorded(
    session, market, test_connection, monkeypatch
):
    """The bank still lists it with no units; the ledger's 5 are not those."""
    await _row(session, market, quantity="5", source="import")
    market.purchase_price = Decimal("1500")
    market.sell_date, market.sell_price = date(2026, 3, 1), Decimal("2900")
    await session.commit()

    await _sync(
        session, test_connection, monkeypatch, quantity=Decimal("0"),
        current_value=Decimal("0"), purchase_price=Decimal("1500"),
    )
    await session.refresh(market)
    assert market.purchase_price == Decimal("1500")
    assert (market.units, market.sell_date, market.sell_price) == (
        0, date(2026, 3, 1), Decimal("2900")
    )


async def test_the_banks_cost_is_no_value_of_a_holding_with_hand_trades(
    client, auth_headers, session, market, test_connection, monkeypatch
):
    """The first sync dates the bank's cost on its purchase day, as a start for
    the chart. The ledger gives the holding another day, so it goes."""
    bank = {"purchase_price": Decimal("1500"), "purchase_date": date(2025, 6, 1)}
    values = select(AssetValue.date).order_by(AssetValue.date)
    await _sync(session, test_connection, monkeypatch, **bank)
    assert (await session.scalars(values)).first() == date(2025, 6, 1)

    resp = await _post(client, auth_headers, market, quantity=100, price=20)
    assert resp.status_code == 201, resp.text
    for _ in range(2):
        await _sync(session, test_connection, monkeypatch, **bank)
        assert date(2025, 6, 1) not in (await session.scalars(values)).all()
        assert len((await session.scalars(values)).all()) == 1


async def test_the_sync_sees_a_ticker_linked_after_it_read_the_holding(
    session, market, test_connection, monkeypatch
):
    """The holding it read is still valued by the bank; the stored one was
    linked and bought into since."""
    market.valuation_method = "manual"
    await session.commit()
    await session.refresh(market)
    await session.execute(
        update(Asset).values(valuation_method="market_price")
        .execution_options(synchronize_session=False)
    )
    session.add(AssetTransaction(
        asset_id=market.id, workspace_id=market.workspace_id, kind="buy",
        quantity=Decimal("100"), price=Decimal("20"), fee=Decimal("0"),
        date=date(2026, 1, 1), source="manual",
    ))
    await session.flush()
    assert market.valuation_method == "manual"

    await _sync(session, test_connection, monkeypatch, purchase_price=Decimal("1500"))
    await session.refresh(market)
    assert market.valuation_method == "market_price"
    assert market.purchase_price == Decimal("2000")


async def test_the_sync_sets_the_cost_of_a_holding_with_no_hand_trade(
    session, market, test_connection, monkeypatch
):
    await _sync(session, test_connection, monkeypatch, purchase_price=Decimal("1500"))
    await session.refresh(market)
    assert market.purchase_price == Decimal("1500")


async def test_only_the_note_of_a_split_can_be_edited_after_a_reconnect(
    client, auth_headers, session, market
):
    """The split was recorded while the holding had no connection."""
    await _row(session, market, quantity="10")
    split = await _row(
        session, market, kind="split", quantity="0", price=Decimal("0"),
        date=date(2026, 2, 1), old_units=1, new_units=2,
    )
    url = f"/api/assets/transactions/{split.id}"
    for change in ({"new_units": 4}, {"date": "2026-02-02"}):
        refused = await client.patch(url, headers=auth_headers, json=change)
        assert refused.status_code == 422, refused.text
        assert refused.json()["detail"].startswith("Splits can only be recorded")
    noted = await client.patch(url, headers=auth_headers, json={"notes": "2 for 1"})
    assert noted.status_code == 200, noted.text
    await session.refresh(split)
    assert (split.new_units, split.date, split.notes) == (2, date(2026, 2, 1), "2 for 1")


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


async def test_deleting_a_trade_keeps_a_holding_the_bank_closed_at_zero(
    client, auth_headers, session, market
):
    await _row(session, market, quantity="10")
    row = await _row(session, market, quantity="5")
    closed_on = date(2026, 3, 1)
    market.units, market.sell_date = Decimal("0"), closed_on
    market.external_metadata = {PROVIDER_SELL_DATE_METADATA_KEY: closed_on.isoformat()}
    await session.commit()
    resp = await client.delete(f"/api/assets/transactions/{row.id}", headers=auth_headers)
    assert resp.status_code in (200, 204), resp.text
    await session.refresh(market)
    assert (market.units, market.sell_date) == (0, closed_on)
    assert market.purchase_price == Decimal("200")


@pytest.mark.parametrize("action", ["note", "delete"])
async def test_a_note_or_a_delete_keeps_the_zero_units_of_an_open_holding(
    client, auth_headers, session, market, action
):
    await _row(session, market, quantity="10")
    row = await _row(session, market, quantity="5")
    market.units = Decimal("0")
    await session.commit()
    url = f"/api/assets/transactions/{row.id}"
    if action == "note":
        resp = await client.patch(url, headers=auth_headers, json={"notes": "old entry"})
    else:
        resp = await client.delete(url, headers=auth_headers)
    assert resp.status_code in (200, 204), resp.text
    await session.refresh(market)
    assert (market.units, market.sell_date) == (0, None)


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


async def _import(session, asset, *orders, dry_run=False):
    """Import (kind, quantity, price, day) rows of a file into the wallet of `asset`."""
    from app.schemas.asset_import import AssetOrderImport

    return await asset_import_service.import_orders(
        session, asset.workspace_id, asset.user_id,
        [
            AssetOrderImport(
                row=row, ticker="PETR4.SA", kind=kind, date=day,
                quantity=Decimal(quantity), price=Decimal(price),
            )
            for row, (kind, quantity, price, day) in enumerate(orders, start=2)
        ],
        group_id=asset.group_id, dry_run=dry_run,
    )


@pytest.mark.parametrize("units", [None, Decimal("0")], ids=["none", "zero"])
async def test_an_import_does_not_make_up_the_units_a_hand_trade_needs(
    client, auth_headers, session, market, test_connection, monkeypatch, units
):
    """The units an import left on the holding are the ledger's, not the bank's."""
    market.units = units
    await session.commit()
    await _sync(session, test_connection, monkeypatch, quantity=units)
    summary = await _import(session, market, ("buy", "5", "20", date(2026, 1, 1)))
    assert summary["imported"] == 1, summary

    for synced_again in (False, True):
        if synced_again:
            await _sync(session, test_connection, monkeypatch, quantity=units)
        [row] = await _ledger(session)
        for refused in (
            await _post(client, auth_headers, market),
            await client.patch(
                f"/api/assets/transactions/{row.id}", headers=auth_headers, json={"quantity": 6}
            ),
            await _buy_by_ticker(client, auth_headers, market.group_id),
        ):
            assert refused.status_code == 422, refused.text
            assert "reports no units" in refused.json()["detail"]
        shown = (await client.get(f"/api/assets/{market.id}", headers=auth_headers)).json()
        assert shown["has_provider_units"] is False

    # Once the bank reports a position there is one to keep.
    await _sync(session, test_connection, monkeypatch, quantity=Decimal("5"))
    resp = await _post(client, auth_headers, market)
    assert resp.status_code == 201, resp.text
    assert (resp.json()["units"], resp.json()["has_provider_units"]) == (5, True)


OLD_BUY = ("buy", "100", "20", date(2026, 1, 1))


async def _opened_after_the_closure(client, auth_headers, session, market, monkeypatch) -> Asset:
    """The holding a buy by ticker opens once the bank closed the synced one."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.schemas.asset import MarketSymbolQuote
    from app.services import asset_transaction_service

    await _closed_by_the_bank(session, market)
    quote = MarketSymbolQuote(
        symbol="PETR4.SA", name="Petrobras", price=30.0, currency="BRL", quote_type="EQUITY",
    )
    monkeypatch.setattr(
        asset_transaction_service, "get_market_price_provider",
        lambda: SimpleNamespace(get_quote=AsyncMock(return_value=quote)),
    )
    resp = await _buy_by_ticker(client, auth_headers)
    assert resp.status_code == 201, resp.text
    opened = await session.get(Asset, uuid.UUID(resp.json()["id"]))
    assert opened is not None and opened.id != market.id
    return opened


async def test_a_file_imported_before_the_closure_adds_nothing_to_the_new_holding(
    client, auth_headers, session, market, monkeypatch
):
    assert (await _import(session, market, OLD_BUY))["imported"] == 1
    opened = await _opened_after_the_closure(client, auth_headers, session, market, monkeypatch)

    for preview in (True, False):
        again = await _import(session, market, OLD_BUY, dry_run=preview)
        assert (again["imported"], again["skipped_rows"]) == (0, [2]), again
    await session.refresh(opened)
    assert opened.units == 1

    # The same file with a later order: only that one is new.
    longer = await _import(session, market, OLD_BUY, ("buy", "2", "25", date(2026, 5, 1)))
    assert (longer["imported"], longer["skipped_rows"]) == (1, [2]), longer
    await session.refresh(opened)
    await session.refresh(market)
    assert (opened.units, market.units) == (3, 100)


async def test_an_order_typed_on_the_closed_holding_is_not_imported_into_the_new_one(
    client, auth_headers, session, market, monkeypatch
):
    resp = await _post(client, auth_headers, market, quantity=100)
    assert resp.status_code == 201, resp.text
    opened = await _opened_after_the_closure(client, auth_headers, session, market, monkeypatch)
    again = await _import(session, market, OLD_BUY)
    assert (again["imported"], again["skipped"]) == (0, 1), again
    await session.refresh(opened)
    assert opened.units == 1


async def test_a_closure_does_not_take_the_ledgers_cost_away(
    client, auth_headers, session, market, test_connection, monkeypatch
):
    """The zero a closing payload brings is what is left, not what was held: the
    row keeps its 100 units, and the ledger still covers them."""
    resp = await _post(client, auth_headers, market, quantity=100)
    assert resp.status_code == 201, resp.text
    await _sync(session, test_connection, monkeypatch, **BANK)
    assert await _cost(session, market) == LEDGERS_COST

    await _sync(
        session, test_connection, monkeypatch, quantity=Decimal("0"),
        current_value=Decimal("0"), is_withdrawn=True, purchase_price=Decimal("2400"),
    )
    assert await _cost(session, market) == LEDGERS_COST
    assert (market.units, market.average_price) == (100, Decimal("20"))
    # A correction on the closed holding is still taken.
    [row] = await _ledger(session)
    resp = await client.patch(
        f"/api/assets/transactions/{row.id}", headers=auth_headers, json={"price": 21}
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["average_price"] == 21


async def test_an_order_typed_on_the_closed_holding_during_the_import_is_not_added_twice(
    client, auth_headers, session, market, monkeypatch
):
    opened = await _opened_after_the_closure(client, auth_headers, session, market, monkeypatch)
    recheck = asset_import_service._recheck_before_write

    async def typed_meanwhile(*args, **kwargs):
        await _row(session, market, quantity="100")
        return await recheck(*args, **kwargs)

    monkeypatch.setattr(asset_import_service, "_recheck_before_write", typed_meanwhile)
    summary = await _import(session, market, OLD_BUY)
    assert (summary["imported"], summary["skipped"]) == (0, 1), summary
    await session.refresh(opened)
    assert opened.units == 1


# What a broker exports after the closure: the order the closed holding has, two
# it lacks, the sell that closed it among them, and the buy that opened the next.
FULL_HISTORY = (
    OLD_BUY,
    ("buy", "20", "22", date(2026, 2, 1)),
    ("sell", "120", "30", date(2026, 2, 28)),
    ("buy", "1", "20", date(2026, 4, 1)),
)


async def _orders_on(session, asset) -> list[tuple]:
    return sorted(
        (row.date, row.kind, row.quantity) for row in await _ledger(session) if row.asset_id == asset.id
    )


async def test_a_full_history_leaves_the_closed_positions_orders_on_it(
    client, auth_headers, session, market, monkeypatch
):
    """The sell that closed the old holding is not one of the new holding."""
    assert (await _import(session, market, OLD_BUY))["imported"] == 1
    opened = await _opened_after_the_closure(client, auth_headers, session, market, monkeypatch)

    for preview in (True, False):
        summary = await _import(session, market, *FULL_HISTORY, dry_run=preview)
        assert summary["errors"] == []
        assert (summary["imported"], summary["skipped_rows"]) == (2, [2, 5]), summary
        assert (summary["holdings_created"], summary["holdings_matched"]) == (0, 1)
        assert [order.row for order in summary["orders"]] == [3, 4]

    await session.refresh(opened)
    assert (opened.units, opened.purchase_price, opened.realized_gain) == (1, 20, 0)
    assert await _orders_on(session, opened) == [(date(2026, 4, 1), "buy", 1)]
    await session.refresh(market)
    assert (market.units, market.sell_date) == (100, date(2026, 3, 1))
    assert market.realized_gain == Decimal("1160")

    again = await _import(session, market, *FULL_HISTORY)
    assert (again["imported"], again["skipped"]) == (0, 4), again

    # Undoing it takes the two orders off the closed holding alone.
    log = await session.get(ImportLog, uuid.UUID(summary["import_log_id"]))
    assert await asset_import_service.undo_import(session, market.workspace_id, log) == 2
    await session.refresh(opened)
    await session.refresh(market)
    assert (opened.units, market.units, market.sell_date) == (1, 100, date(2026, 3, 1))
    assert await _orders_on(session, market) == [(date(2026, 1, 1), "buy", 100)]


async def _kept_by_hand(session, asset, quantity="300", **fields) -> Asset:
    """A hand-kept holding of the same ticker, next to the synced one."""
    from app.services import asset_transaction_service

    twin = Asset(
        id=uuid.uuid4(), user_id=asset.user_id, workspace_id=asset.workspace_id,
        name="Petrobras", type="stock", valuation_method="market_price", ticker="PETR4.SA",
        last_price=Decimal("30"), **{"currency": "BRL", **fields},
    )
    session.add(twin)
    await session.flush()
    await _row(session, twin, quantity=quantity, date=date(2025, 1, 1))
    await asset_transaction_service.recompute_and_cache(session, twin)
    await session.commit()
    return twin


async def test_the_sell_of_a_closed_position_leaves_the_hand_kept_holding_alone(
    session, market
):
    await _row(session, market, quantity="100")
    await _closed_by_the_bank(session, market)
    by_hand = await _kept_by_hand(session, market)

    closing = ("sell", "100", "30", date(2026, 2, 28))
    for preview in (True, False):
        summary = await _import(session, market, OLD_BUY, closing, dry_run=preview)
        assert (summary["imported"], summary["skipped_rows"], summary["errors"]) == (1, [2], [])
    await session.refresh(by_hand)
    await session.refresh(market)
    assert (by_hand.units, by_hand.realized_gain) == (300, 0)
    assert (market.units, market.realized_gain) == (100, Decimal("1000"))


async def test_only_orders_after_the_closing_day_go_to_the_new_holding(session, market):
    await _row(session, market, quantity="100")
    closed_on = await _closed_by_the_bank(session, market)
    by_hand = await _kept_by_hand(session, market)
    on_the_day = ("buy", "2", "25", closed_on)
    after = ("buy", "3", "25", date(2026, 3, 2))
    summary = await _import(session, market, OLD_BUY, on_the_day, after)
    assert (summary["imported"], summary["holdings_matched"]) == (2, 2), summary
    assert (closed_on, "buy", 2) in await _orders_on(session, market)
    await session.refresh(by_hand)
    assert by_hand.units == 303


async def test_a_file_with_none_of_the_closed_holdings_orders_goes_to_the_other_one(session, market):
    await _row(session, market, quantity="100")
    await _closed_by_the_bank(session, market)
    by_hand = await _kept_by_hand(session, market)
    summary = await _import(session, market, ("sell", "50", "30", date(2026, 2, 1)))
    assert summary["imported"] == 1, summary
    await session.refresh(by_hand)
    assert by_hand.units == 250
    assert len(await _orders_on(session, market)) == 1


async def test_each_closed_position_takes_the_orders_of_its_own_time(
    session, market, test_connection
):
    await _row(session, market, quantity="100")
    await _closed_by_the_bank(session, market)
    second = Asset(
        id=uuid.uuid4(), user_id=market.user_id, workspace_id=market.workspace_id,
        name="Petrobras", type="stock", currency="BRL", units=Decimal("10"),
        valuation_method="market_price", ticker="PETR4.SA", last_price=Decimal("30"),
        connection_id=test_connection.id, source="test", external_id="holding-2",
    )
    session.add(second)
    await session.flush()
    await _row(session, second, quantity="10", date=date(2026, 4, 1))
    await _closed_by_the_bank(session, second, date(2026, 6, 1))
    by_hand = await _kept_by_hand(session, market)

    summary = await _import(
        session, market, OLD_BUY, ("sell", "100", "30", date(2026, 2, 28)),
        ("buy", "10", "20", date(2026, 4, 1)), ("sell", "10", "30", date(2026, 5, 31)),
    )
    assert (summary["imported"], summary["skipped"], summary["errors"]) == (2, 2, []), summary
    assert [o[1:] for o in await _orders_on(session, market)] == [("buy", 100), ("sell", 100)]
    assert [o[1:] for o in await _orders_on(session, second)] == [("buy", 10), ("sell", 10)]
    await session.refresh(by_hand)
    assert by_hand.units == 300


async def test_the_closed_holdings_orders_are_read_in_its_own_currency(session, market):
    """The other holding is priced in dollars; the closed one's rows are not converted."""
    await _row(session, market, quantity="100")
    await _closed_by_the_bank(session, market)
    by_hand = await _kept_by_hand(session, market, currency="USD")

    from app.schemas.asset_import import AssetOrderImport

    orders = [
        AssetOrderImport(
            row=row, ticker="PETR4.SA", kind=kind, date=day, currency="BRL",
            quantity=Decimal(100), price=Decimal(price),
        )
        for row, kind, price, day in (
            (2, "buy", "20", date(2026, 1, 1)), (3, "sell", "30", date(2026, 2, 28)),
        )
    ]
    summary = await asset_import_service.import_orders(
        session, market.workspace_id, market.user_id, orders,
    )
    assert (summary["imported"], summary["skipped_rows"], summary["errors"]) == (1, [2], []), summary
    [sold] = [row for row in await _ledger(session) if row.kind == "sell"]
    assert (sold.asset_id, sold.price, sold.source_currency) == (market.id, 30, None)
    await session.refresh(by_hand)
    assert by_hand.units == 300


async def test_a_holding_the_bank_reopens_during_the_import_takes_none_of_its_rows(
    session, market, monkeypatch
):
    await _row(session, market, quantity="100")
    await _closed_by_the_bank(session, market)
    by_hand = await _kept_by_hand(session, market)
    recheck = asset_import_service._recheck_before_write

    async def reopened_meanwhile(*args, **kwargs):
        await session.execute(
            update(Asset).where(Asset.id == market.id).values(sell_date=None)
            .execution_options(synchronize_session=False)
        )
        return await recheck(*args, **kwargs)

    monkeypatch.setattr(asset_import_service, "_recheck_before_write", reopened_meanwhile)
    summary = await _import(session, market, OLD_BUY, ("sell", "100", "30", date(2026, 2, 28)))
    assert summary["imported"] == 0
    assert [(e.row, e.reason) for e in summary["errors"]] == [(3, "holding_moved")]
    await session.refresh(by_hand)
    assert by_hand.units == 300


async def _import_as_the_page_does(client, auth_headers, *orders) -> tuple[dict, dict]:
    """Preview a CSV and confirm it with the rows the preview returned, which
    leave out the ones already recorded."""
    lines = ["ticker,date,quantity,price,kind"]
    lines += [f"PETR4.SA,{day},{quantity},{price},{kind}" for kind, quantity, price, day in orders]
    preview = await client.post(
        "/api/assets/import/preview", headers=auth_headers,
        files={"file": ("orders.csv", "\n".join(lines).encode(), "text/csv")},
    )
    assert preview.status_code == 200, preview.text
    done = await client.post(
        "/api/assets/import", headers=auth_headers, json={"orders": preview.json()["orders"]},
    )
    assert done.status_code == 200, done.text
    return preview.json(), done.json()


CLOSING_SELL = ("sell", "100", "30", date(2026, 2, 28))


async def test_the_page_puts_the_closing_sell_on_the_closed_holding(
    client, auth_headers, session, market
):
    await _row(session, market, quantity="100")
    await _closed_by_the_bank(session, market)
    by_hand = await _kept_by_hand(session, market)

    preview, done = await _import_as_the_page_does(client, auth_headers, OLD_BUY, CLOSING_SELL)
    assert ([o["row"] for o in preview["orders"]], preview["skipped"]) == ([3], 1), preview
    assert (done["imported"], done["errors"]) == (1, []), done
    await session.refresh(by_hand)
    await session.refresh(market)
    assert (by_hand.units, by_hand.realized_gain) == (300, 0)
    assert (market.units, market.realized_gain) == (100, Decimal("1000"))

    preview, done = await _import_as_the_page_does(client, auth_headers, OLD_BUY, CLOSING_SELL)
    assert (preview["orders"], preview["skipped"], done["imported"]) == ([], 2, 0)


async def test_the_page_splits_a_full_history_between_the_two_holdings(
    client, auth_headers, session, market, monkeypatch
):
    assert (await _import(session, market, OLD_BUY))["imported"] == 1
    opened = await _opened_after_the_closure(client, auth_headers, session, market, monkeypatch)

    preview, done = await _import_as_the_page_does(client, auth_headers, *FULL_HISTORY)
    assert ([o["row"] for o in preview["orders"]], preview["errors"]) == ([3, 4], [])
    assert (done["imported"], done["errors"]) == (2, []), done
    await session.refresh(opened)
    assert (opened.units, opened.purchase_price, opened.realized_gain) == (1, 20, 0)

    preview, done = await _import_as_the_page_does(client, auth_headers, *FULL_HISTORY)
    assert (preview["skipped"], done["imported"]) == (4, 0)


async def test_a_rebuy_before_the_sync_saw_the_closure_goes_to_the_new_holding(
    client, auth_headers, session, market
):
    await _row(session, market, quantity="100")
    await _closed_by_the_bank(session, market, date(2026, 3, 10))
    by_hand = await _kept_by_hand(session, market, quantity="5")
    rebuy = ("buy", "5", "25", date(2026, 3, 4))

    _, done = await _import_as_the_page_does(client, auth_headers, OLD_BUY, CLOSING_SELL, rebuy)
    assert (done["imported"], done["errors"]) == (2, []), done
    await session.refresh(by_hand)
    assert by_hand.units == 10
    assert [o[1:] for o in await _orders_on(session, market)] == [("buy", 100), ("sell", 100)]

    # Again, with a second rebuy: the sell is recorded by now.
    later = ("buy", "2", "25", date(2026, 3, 5))
    _, done = await _import_as_the_page_does(client, auth_headers, OLD_BUY, CLOSING_SELL, rebuy, later)
    assert (done["imported"], done["skipped"]) == (1, 0), done
    await session.refresh(by_hand)
    assert by_hand.units == 12


async def test_a_rebuy_on_the_day_of_the_sell_goes_to_the_new_holding(session, market):
    """The file's order within a day tells the sell's own buys from the rebuy."""
    await _row(session, market, quantity="100")
    sold_on = CLOSING_SELL[3]
    await _row(session, market, kind="sell", quantity="120", price=Decimal("30"), date=sold_on)
    await _closed_by_the_bank(session, market)
    by_hand = await _kept_by_hand(session, market)

    summary = await _import(
        session, market, OLD_BUY, ("buy", "20", "22", sold_on),
        ("sell", "120", "30", sold_on), ("buy", "7", "25", sold_on),
    )
    await session.refresh(by_hand)
    assert by_hand.units == 307, summary


async def test_an_earlier_sell_out_does_not_end_a_position_bought_again(session, market):
    """The closed holding has orders after it was once sold out: it went on."""
    await _row(session, market, quantity="50", date=date(2025, 6, 1))
    await _row(session, market, kind="sell", quantity="50", date=date(2025, 7, 1))
    await _row(session, market, quantity="100")
    await _closed_by_the_bank(session, market)
    by_hand = await _kept_by_hand(session, market)

    summary = await _import(session, market, OLD_BUY, ("sell", "40", "30", date(2026, 2, 1)))
    assert (summary["imported"], summary["errors"]) == (1, []), summary
    await session.refresh(by_hand)
    assert by_hand.units == 300


async def test_a_rebuy_sold_again_before_the_sync_saw_the_closure_goes_to_the_new_holding(
    client, auth_headers, session, market
):
    """The bank last reported 100 units: the sale of those is the one it saw."""
    await _row(session, market, quantity="100")
    await _closed_by_the_bank(session, market, date(2026, 3, 10))
    by_hand = await _kept_by_hand(session, market)
    again = (("buy", "5", "25", date(2026, 3, 4)), ("sell", "5", "26", date(2026, 3, 5)))

    _, done = await _import_as_the_page_does(client, auth_headers, OLD_BUY, CLOSING_SELL, *again)
    assert (done["imported"], done["errors"]) == (3, []), done
    assert [o[1:] for o in await _orders_on(session, market)] == [("buy", 100), ("sell", 100)]
    assert [o[1:] for o in await _orders_on(session, by_hand)] == [
        ("buy", 300), ("buy", 5), ("sell", 5),
    ]
    await session.refresh(market)
    await session.refresh(by_hand)
    assert (market.units, market.realized_gain) == (100, Decimal("1000"))
    assert by_hand.units == 300


async def test_a_sale_of_more_than_the_orders_bought_still_ends_the_closed_position(
    session, market
):
    """The file misses a buy of 40; the sell says the 100 were held."""
    await _row(session, market, quantity="60")
    await _closed_by_the_bank(session, market, date(2026, 3, 10))
    by_hand = await _kept_by_hand(session, market)
    summary = await _import(
        session, market, ("buy", "60", "20", date(2026, 1, 1)), CLOSING_SELL,
        ("buy", "5", "25", date(2026, 3, 4)), ("sell", "5", "26", date(2026, 3, 5)),
    )
    assert summary["imported"] == 2, summary
    assert len(await _orders_on(session, market)) == 1
    assert [o[1:] for o in await _orders_on(session, by_hand)] == [
        ("buy", 300), ("buy", 5), ("sell", 5),
    ]


async def test_a_position_sold_out_and_bought_again_long_before_the_closure_stays_whole(
    client, auth_headers, session, market
):
    """Only its first buy is recorded. The bank's 100 units are the second round's."""
    await _row(session, market, quantity="50", date=date(2025, 1, 10))
    await _closed_by_the_bank(session, market)
    by_hand = await _kept_by_hand(session, market)

    _, done = await _import_as_the_page_does(
        client, auth_headers, ("buy", "50", "20", date(2025, 1, 10)),
        ("sell", "50", "22", date(2025, 6, 1)), OLD_BUY, CLOSING_SELL,
    )
    assert (done["imported"], done["errors"]) == (3, []), done
    assert [o[1:] for o in await _orders_on(session, market)] == [
        ("buy", 50), ("sell", 50), ("buy", 100), ("sell", 100),
    ]
    await session.refresh(by_hand)
    assert by_hand.units == 300


async def test_a_refused_split_still_says_when_the_closed_position_ended(session, market):
    """The split is refused, but it happened: 10 units after it are the whole
    position, and leaving it out would keep the later buy on the closed holding."""
    from app.schemas.asset_import import AssetOrderImport

    market.units = Decimal("10")
    await _row(session, market, quantity="100")
    await _closed_by_the_bank(session, market, date(2026, 3, 10))
    by_hand = await _kept_by_hand(session, market)

    def order(row, kind, quantity, price, day, **split):
        return AssetOrderImport(
            row=row, ticker="PETR4.SA", kind=kind, date=day,
            quantity=Decimal(quantity), price=Decimal(price), **split,
        )

    summary = await asset_import_service.import_orders(
        session, market.workspace_id, market.user_id,
        [
            order(2, *OLD_BUY),
            order(3, "split", 0, 0, date(2026, 2, 1), old_units=10, new_units=1),
            order(4, "sell", 10, 300, date(2026, 2, 28)),
            order(5, "buy", 5, 250, date(2026, 3, 4)),
        ],
    )
    assert [(e.row, e.reason) for e in summary["errors"]] == [(3, "split_not_allowed")]
    assert summary["imported"] == 2, summary
    assert [o[1:] for o in await _orders_on(session, market)] == [("buy", 100), ("sell", 10)]
    await session.refresh(by_hand)
    assert by_hand.units == 305


@pytest.mark.parametrize("typed_on", ["open", "closed"])
async def test_an_order_typed_during_the_import_is_compared_in_its_holdings_currency(
    session, market, monkeypatch, typed_on
):
    """The file sells at 30 BRL. A sell at 30 typed meanwhile is that order on
    the holding in reais, and only may be on the one in dollars."""
    from app.schemas.asset_import import AssetOrderImport

    if typed_on == "open":
        await _row(session, market, quantity="100")
    await _closed_by_the_bank(session, market)
    by_hand = await _kept_by_hand(session, market, currency="USD")
    recheck = asset_import_service._recheck_before_write
    sold_on = CLOSING_SELL[3]

    async def typed_meanwhile(*args, **kwargs):
        await _row(
            session, by_hand if typed_on == "open" else market,
            kind="sell", quantity="100", price=Decimal("30"), date=sold_on,
        )
        return await recheck(*args, **kwargs)

    async def rate(self, source, target, on):
        return Decimal("0.2")

    monkeypatch.setattr(asset_import_service, "_recheck_before_write", typed_meanwhile)
    monkeypatch.setattr(asset_import_service._OrderRates, "rate", rate)
    summary = await asset_import_service.import_orders(
        session, market.workspace_id, market.user_id,
        [
            AssetOrderImport(
                row=row, ticker="PETR4.SA", kind=kind, date=day, currency="BRL",
                quantity=Decimal(quantity), price=Decimal(price),
            )
            for row, (kind, quantity, price, day) in enumerate((OLD_BUY, CLOSING_SELL), start=2)
            if typed_on == "open" or kind == "sell"
        ],
    )
    named = [(e.row, e.reason, e.detail) for e in summary["errors"]]
    assert summary["imported"] == 0, summary
    if typed_on == "open":
        assert (summary["skipped_rows"], named) == ([2], [(3, "possible_duplicate", "30 USD")])
    else:
        assert (summary["skipped_rows"], named) == ([3], [])


@pytest.mark.parametrize("gone", ["archived", "reopened"])
async def test_a_confirmed_row_whose_closed_holding_is_gone_is_refused(
    client, auth_headers, session, market, test_connection, gone
):
    """Reopened, the one with the lower id takes the ticker's rows again, and
    the row was still previewed as a closed position's."""
    await _row(session, market, quantity="100")
    await _closed_by_the_bank(session, market)
    if gone == "archived":
        other = await _kept_by_hand(session, market)
    else:
        other = Asset(
            id=uuid.UUID(int=2**128 - 1), user_id=market.user_id,
            workspace_id=market.workspace_id, name="Petrobras", type="stock", currency="BRL",
            units=Decimal("300"), valuation_method="market_price", ticker="PETR4.SA",
            last_price=Decimal("30"), connection_id=test_connection.id,
            source="test", external_id="holding-2",
        )
        session.add(other)
        await session.commit()
    preview = await _import(session, market, OLD_BUY, CLOSING_SELL, dry_run=True)
    [order] = preview["orders"]
    assert order.holding_id == market.id

    if gone == "archived":
        market.is_archived = True
    else:
        market.sell_date = None
    await session.commit()
    done = await client.post(
        "/api/assets/import", headers=auth_headers,
        json={"orders": [order.model_dump(mode="json")]},
    )
    assert done.json()["imported"] == 0
    assert [(e["row"], e["reason"]) for e in done.json()["errors"]] == [(3, "holding_moved")]
    assert len(await _orders_on(session, market)) == 1
    await session.refresh(other)
    assert other.units == 300


async def _withdrawn_without_proof(session, asset) -> None:
    """What a sync leaves on a holding the bank reports withdrawn (ADR 0106)."""
    await session.refresh(asset)
    asset.external_metadata = {
        **(asset.external_metadata or {}), UNCONFIRMED_WITHDRAWAL_METADATA_KEY: True,
    }
    await session.commit()


async def test_a_hand_trade_does_not_value_an_unconfirmed_withdrawal(
    client, auth_headers, session, market
):
    """It keeps its last value until the sale is settled (ADR 0106)."""
    await _withdrawn_without_proof(session, market)
    resp = await _post(client, auth_headers, market, quantity=100)
    assert resp.status_code == 201, resp.text
    assert resp.json()["average_price"] == 20
    assert (await session.scalars(select(AssetValue))).all() == []


async def test_a_confirmed_sale_counts_the_banks_cost_over_partial_orders(
    client, auth_headers, session, market, test_connection, monkeypatch
):
    await _sync(session, test_connection, monkeypatch, **BANK)
    assert (await _post(client, auth_headers, market, quantity=10)).status_code == 201
    await _withdrawn_without_proof(session, market)

    resp = await client.patch(
        f"/api/assets/{market.id}", headers=auth_headers,
        json={"sell_date": "2026-03-01", "sell_price": 3000},
    )
    assert resp.status_code == 200, resp.text
    read = resp.json()
    assert (read["sold_cost"], read["sale_proceeds"], read["realized_gain"]) == (2500, 3000, 500)


ROUND_TRIP = [("buy", "100", "25", date(2026, 1, 1)), ("sell", "100", "30", date(2026, 2, 1))]


@pytest.mark.parametrize("imported", ["before", "after"])
@pytest.mark.parametrize(
    "orders, expected",
    [
        (ROUND_TRIP, (2500, 3000, 500)),
        (
            [
                ROUND_TRIP[0],
                ("sell", "40", "30", date(2026, 2, 1)),
                ("sell", "60", "30", date(2026, 2, 2)),
            ],
            (2500, 3000, 500),
        ),
        (
            [
                ("buy", "100", "25", date(2024, 1, 1)),
                ("sell", "100", "30", date(2024, 2, 1)),
                *ROUND_TRIP,
            ],
            (5000, 6000, 1000),
        ),
    ],
    ids=["one-sale", "sold-in-parts", "after-an-earlier-round-trip"],
)
async def test_a_confirmed_sale_the_orders_record_is_counted_once(
    client, auth_headers, session, market, test_connection, monkeypatch, orders, expected, imported
):
    await _sync(session, test_connection, monkeypatch, **BANK)

    async def confirm():
        await _withdrawn_without_proof(session, market)
        resp = await client.patch(
            f"/api/assets/{market.id}", headers=auth_headers,
            json={"sell_date": "2026-03-01", "sell_price": 3000},
        )
        assert resp.status_code == 200, resp.text

    async def import_orders():
        summary = await _import(session, market, *orders)
        assert summary["imported"] == len(orders), summary

    for step in (import_orders, confirm) if imported == "before" else (confirm, import_orders):
        await step()

    read = (await client.get(f"/api/assets/{market.id}", headers=auth_headers)).json()
    assert (read["sold_cost"], read["sale_proceeds"], read["realized_gain"]) == expected


async def test_a_confirmed_sale_can_be_undone_when_the_hand_orders_cancel_out(
    client, auth_headers, session, market
):
    """With no cost from the bank, such a ledger leaves the holding without one."""
    await _row(session, market, quantity="10")
    resp = await _post(client, auth_headers, market, kind="sell", quantity=10, date="2026-02-01")
    assert resp.status_code == 201, resp.text
    await _withdrawn_without_proof(session, market)

    resp = await client.patch(
        f"/api/assets/{market.id}", headers=auth_headers, json={"sell_date": "2026-03-01"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["sale_can_be_undone"] is True


async def test_a_late_close_keeps_the_banks_units_on_the_days_before_the_first_typed_buy(
    client, auth_headers, session, market, monkeypatch
):
    """A typed date is no record of what the bank held on the days before it."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.core.app_clock import app_today
    from app.schemas.asset import MarketSymbolQuote
    from app.services import asset_service

    yesterday = app_today() - timedelta(days=1)
    session.add(AssetValue(
        asset_id=market.id, amount=Decimal("2900"), price=Decimal("29"),
        date=yesterday, source="sync",
    ))
    await session.commit()
    resp = await _post(client, auth_headers, market, quantity=100, date=app_today().isoformat())
    assert resp.status_code == 201, resp.text

    quote = MarketSymbolQuote(
        symbol="PETR4.SA", name="Petrobras", price=31.0, currency="BRL",
        quote_type="EQUITY", price_on=yesterday,
    )
    monkeypatch.setattr(
        asset_service, "get_market_price_provider",
        lambda: SimpleNamespace(get_quote=AsyncMock(return_value=quote)),
    )
    await session.refresh(market)
    assert await asset_service.refresh_market_price_asset(session, market)
    await session.commit()
    stored = await session.scalar(select(AssetValue.amount).where(AssetValue.date == yesterday))
    assert stored == Decimal("3100")


@pytest.mark.parametrize("open_id", [1, 2**128 - 1], ids=["before", "after"])
async def test_an_import_takes_the_open_synced_holding_whichever_id_is_lower(
    session, market, test_connection, open_id
):
    """The closed one is only for the orders of its own time."""
    still_held = Asset(
        id=uuid.UUID(int=open_id), user_id=market.user_id, workspace_id=market.workspace_id,
        name="Petrobras", type="stock", currency="BRL", units=Decimal("50"),
        valuation_method="market_price", ticker="PETR4.SA", last_price=Decimal("30"),
        connection_id=test_connection.id, source="test", external_id="holding-2",
    )
    session.add(still_held)
    await _closed_by_the_bank(session, market)

    summary = await _import(session, market, ("buy", "2", "25", date(2026, 5, 1)))
    assert summary["imported"] == 1, summary
    assert await _orders_on(session, still_held) == [(date(2026, 5, 1), "buy", 2)]


async def test_a_possible_match_on_a_closed_holding_yields_to_an_exact_one_elsewhere(
    session, market, monkeypatch
):
    """The closed one is in dollars: the file's buy in reais is the hand-kept
    holding's, and so is the sale that follows it."""
    from app.schemas.asset_import import AssetOrderImport

    market.currency = "USD"
    await _row(session, market, quantity="100", date=date(2025, 1, 1))
    await _closed_by_the_bank(session, market)
    by_hand = await _kept_by_hand(session, market, quantity="100")

    async def rate(self, source, target, on):
        return Decimal("0.2")

    monkeypatch.setattr(asset_import_service._OrderRates, "rate", rate)
    summary = await asset_import_service.import_orders(
        session, market.workspace_id, market.user_id,
        [
            AssetOrderImport(
                row=row, ticker="PETR4.SA", kind=kind, date=day, currency="BRL",
                quantity=Decimal(quantity), price=Decimal(price),
            )
            for row, kind, quantity, price, day in (
                (2, "buy", "100", "20", date(2025, 1, 1)),
                (3, "sell", "50", "30", date(2025, 2, 1)),
            )
        ],
    )
    assert (summary["imported"], summary["skipped_rows"]) == (1, [2]), summary
    await session.refresh(by_hand)
    assert by_hand.units == 50
    assert len(await _orders_on(session, market)) == 1


@pytest.mark.parametrize(
    "splits, reasons",
    [
        ([(1, 10**30)], ["invalid_split"]),
        ([(1, 1_000_000)] * 3, ["split_not_allowed"] * 3),
    ],
    ids=["ratio_out_of_range", "ratios_that_compound"],
)
async def test_a_split_too_large_to_count_is_a_row_error_next_to_a_closed_holding(
    session, market, splits, reasons
):
    """Telling which rows are the closed position's replays its splits."""
    from app.schemas.asset_import import AssetOrderImport

    await _row(session, market, quantity="100")
    await _closed_by_the_bank(session, market)
    await _kept_by_hand(session, market)

    orders = [
        AssetOrderImport(
            row=2, ticker="PETR4.SA", kind="buy", date=date(2026, 1, 1),
            quantity=Decimal("100"), price=Decimal("20"),
        ),
        *(
            AssetOrderImport(
                row=row, ticker="PETR4.SA", kind="split", date=date(2026, 2, 1),
                quantity=Decimal(0), price=Decimal(0), old_units=old, new_units=new,
            )
            for row, (old, new) in enumerate(splits, start=3)
        ),
    ]
    summary = await asset_import_service.import_orders(
        session, market.workspace_id, market.user_id, orders,
    )
    assert [e.reason for e in summary["errors"]] == reasons
    assert (summary["imported"], summary["skipped_rows"]) == (0, [2])


async def test_deleting_a_buy_keeps_a_confirmed_sale_where_the_bank_reports_zero_units(
    client, auth_headers, session, market, test_connection, monkeypatch
):
    """Nothing but the person's word dates this sale: no sync marker, no units."""
    await _sync(session, test_connection, monkeypatch)
    await _row(session, market, quantity="10")
    row = await _row(session, market, quantity="5")
    await _sync(session, test_connection, monkeypatch, quantity=Decimal("0"))
    await _sync(
        session, test_connection, monkeypatch, quantity=Decimal("0"),
        current_value=Decimal("0"), is_withdrawn=True, withdrawal_needs_proof=True,
    )
    sale = await client.patch(
        f"/api/assets/{market.id}", headers=auth_headers,
        json={"sell_date": "2026-03-01", "sell_price": 300},
    )
    assert sale.status_code == 200, sale.text

    resp = await client.delete(f"/api/assets/transactions/{row.id}", headers=auth_headers)
    assert resp.status_code in (200, 204), resp.text
    await session.refresh(market)
    assert (market.units, market.sell_date, market.sell_price) == (0, date(2026, 3, 1), 300)
