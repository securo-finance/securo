"""The `assets` and `asset_transactions` inputs of code reports and widgets (issue #2453, ADR 0028).

A plugin that asks for `assets` gets every holding of the workspace, archived
and sold ones too; one that asks for `asset_transactions` gets every buy, sell
and split: an average cost needs every trade since the first buy, so the
report's period does not apply.
"""
from __future__ import annotations

import uuid
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.models.asset import Asset
from app.models.asset_group import AssetGroup
from app.models.asset_transaction import AssetTransaction
from app.models.asset_value import AssetValue
from app.models.fx_rate import FxRate
from app.models.workspace import Workspace
from app.services.plugin_report_service import _asset_transactions_input, _assets_input


async def _ledgers(session: AsyncSession, workspace_id: uuid.UUID) -> dict[str, list[dict]]:
    by_asset: dict[str, list[dict]] = defaultdict(list)
    for trade in await _asset_transactions_input(session, workspace_id):
        by_asset[trade["asset_id"]].append(trade)
    return by_asset


def _trade(asset: Asset, kind: str, day: date, quantity: str = "0", price: str = "0", fee: str = "0", **extra):
    extra.setdefault("id", uuid.uuid4())
    return AssetTransaction(
        asset_id=asset.id, workspace_id=asset.workspace_id, kind=kind, date=day,
        quantity=Decimal(quantity), price=Decimal(price), fee=Decimal(fee), source="manual",
        created_at=datetime.now(timezone.utc), **extra,
    )


@pytest.mark.asyncio
async def test_holdings_come_with_their_whole_ledger_exact(session: AsyncSession, test_user, test_workspace):
    today = app_today()
    wallet = AssetGroup(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="B3")
    session.add(wallet)
    await session.flush()
    stock = Asset(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Petrobras PN",
        type="investment", currency="BRL", valuation_method="market_price", ticker="PETR4",
        ticker_exchange="SA", isin="BRPETRACNPR6", units=Decimal("150.12345678"),
        average_price=Decimal("20.123456"), purchase_price=Decimal("3020.98"),
        realized_gain=Decimal("12.50"), group_id=wallet.id, source="manual", position=0,
    )
    closed = Asset(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Apple",
        type="investment", currency="USD", valuation_method="market_price", ticker="AAPL",
        units=Decimal("0"), average_price=Decimal("0"), purchase_price=Decimal("0"),
        realized_gain=Decimal("40.00"), is_archived=True, source="manual", position=1,
    )
    session.add_all([stock, closed])
    await session.flush()
    session.add_all([
        # Added out of order: the input replays them by date.
        _trade(stock, "sell", date(2025, 3, 10), "50", "25.5", "1.20"),
        _trade(stock, "buy", date(2024, 1, 5), "100.12345678", "18.123456789012", "4.90"),
        _trade(stock, "split", date(2024, 6, 1), old_units=1, new_units=2),
        _trade(closed, "buy", date(2023, 2, 1), "2", "150"),
        _trade(closed, "sell", date(2024, 2, 1), "2", "170"),
        AssetValue(id=uuid.uuid4(), asset_id=stock.id, workspace_id=test_workspace.id,
                   amount=Decimal("3300.00"), date=today, source="manual"),
        AssetValue(id=uuid.uuid4(), asset_id=closed.id, workspace_id=test_workspace.id,
                   amount=Decimal("100.00"), date=today, source="manual"),
        FxRate(base_currency="USD", quote_currency="BRL", date=today, rate=Decimal("5.0"), source="test"),
    ])
    await session.commit()

    holdings = {h["name"]: h for h in await _assets_input(session, test_workspace.id, "BRL")}

    petr = holdings["Petrobras PN"]
    assert {k: petr[k] for k in (
        "ticker", "ticker_exchange", "isin", "currency", "units", "average_price", "cost_basis",
        "purchase_price", "realized_gain", "current_value", "current_value_primary", "group_id",
        "group_name", "is_archived", "is_sold",
    )} == {
        "ticker": "PETR4", "ticker_exchange": "SA", "isin": "BRPETRACNPR6", "currency": "BRL",
        "units": "150.12345678", "average_price": "20.123456", "cost_basis": "3020.98",
        "purchase_price": None, "realized_gain": "12.50", "current_value": "3300.00",
        "current_value_primary": "3300.00", "group_id": str(wallet.id), "group_name": "B3",
        "is_archived": False, "is_sold": False,
    }
    assert set(petr) == {  # every field, so one dropped from AssetRead shows here
        "id", "name", "type", "ticker", "ticker_exchange", "isin", "currency", "units", "average_price",
        "cost_basis", "realized_gain", "purchase_date", "purchase_price", "sell_date", "sell_price",
        "maturity_date", "current_value", "current_value_primary", "last_price", "last_price_at", "source",
        "group_id", "group_name", "is_archived", "is_sold",
    }  # the trades are their own input, `asset_transactions`
    ledgers = await _ledgers(session, test_workspace.id)
    assert [
        (t["kind"], t["date"], t["quantity"], t["price"], t["fee"], t["old_units"], t["new_units"])
        for t in ledgers[petr["id"]]
    ] == [
        ("buy", "2024-01-05", "100.12345678", "18.123456789012", "4.90", None, None),
        ("split", "2024-06-01", "0", "0", "0.00", 1, 2),
        ("sell", "2025-03-10", "50", "25.5", "1.20", None, None),
    ]

    apple = holdings["Apple"]
    assert apple["is_archived"] is True and apple["currency"] == "USD"
    assert apple["current_value"] == "100.00" and apple["current_value_primary"] == "500.00"
    assert [t["kind"] for t in ledgers[apple["id"]]] == ["buy", "sell"]


@pytest.mark.asyncio
async def test_a_split_comes_before_that_days_trades_as_securo_replays_it(
    session: AsyncSession, test_user, test_workspace
):
    stock = Asset(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Weg",
        type="investment", currency="BRL", valuation_method="market_price", ticker="WEGE3",
        units=Decimal("100"), average_price=Decimal("40"), purchase_price=Decimal("4000"),
        source="manual", position=0,
    )
    session.add(stock)
    await session.flush()
    day = date(2024, 4, 2)
    buy = _trade(stock, "buy", day, "100", "40")
    split = _trade(stock, "split", day, old_units=1, new_units=2, legacy_quantity_precision=True)
    split.created_at = buy.created_at + timedelta(minutes=5)  # entered after the buy
    session.add_all([buy, split])
    await session.commit()

    trades = await _asset_transactions_input(session, test_workspace.id)
    assert [(t["kind"], t["legacy_quantity_precision"], t["asset_id"]) for t in trades] == [
        ("split", True, str(stock.id)), ("buy", False, str(stock.id)),
    ]


@pytest.mark.asyncio
async def test_a_buy_and_sell_entered_together_list_the_buy_first(
    session: AsyncSession, test_user, test_workspace
):
    stock = Asset(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Vale",
        type="investment", currency="BRL", valuation_method="market_price", ticker="VALE3",
        units=Decimal("0"), average_price=Decimal("0"), purchase_price=Decimal("0"),
        realized_gain=Decimal("50.00"), source="manual", position=0,
    )
    session.add(stock)
    await session.flush()
    day, entered = date(2023, 8, 1), datetime(2024, 1, 1, tzinfo=timezone.utc)
    # One transaction, one timestamp; the sell's id sorts first.
    sell = _trade(stock, "sell", day, "10", "65", id=uuid.UUID(int=1))
    buy = _trade(stock, "buy", day, "10", "60", id=uuid.UUID(int=2))
    sell.created_at = buy.created_at = entered
    session.add_all([sell, buy])
    await session.commit()

    trades = await _asset_transactions_input(session, test_workspace.id)
    assert [t["kind"] for t in trades] == ["buy", "sell"]


@pytest.mark.asyncio
async def test_a_holding_sold_by_hand_says_so(session: AsyncSession, test_user, test_workspace):
    car = Asset(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Car",
        type="vehicle", currency="BRL", valuation_method="manual",
        purchase_date=date(2019, 1, 10), purchase_price=Decimal("80000.00"),
        sell_date=app_today() - timedelta(days=30), sell_price=Decimal("55000.50"),
        source="manual", position=0,
    )
    session.add(car)
    await session.commit()

    [holding] = await _assets_input(session, test_workspace.id, "BRL")
    assert holding["is_sold"] is True
    assert holding["sell_date"] == (app_today() - timedelta(days=30)).isoformat()
    assert holding["sell_price"] == "55000.50" and holding["purchase_price"] == "80000.00"


@pytest.mark.asyncio
async def test_a_renamed_holding_goes_by_the_name_its_owner_gave(session: AsyncSession, test_user, test_workspace):
    renamed, untouched = (
        Asset(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="CDB BANCO X",
            display_name=display_name, type="investment", currency="BRL", valuation_method="manual",
            source="pluggy", position=0,
        )
        for display_name in ("Reserve 2028", None)
    )
    session.add_all([renamed, untouched])
    await session.commit()

    holdings = await _assets_input(session, test_workspace.id, "BRL")
    assert {h["id"]: h["name"] for h in holdings} == {
        str(renamed.id): "Reserve 2028", str(untouched.id): "CDB BANCO X",
    }


@pytest.mark.asyncio
async def test_a_holding_valued_by_hand_has_no_ledger(session: AsyncSession, test_user, test_workspace):
    house = Asset(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="House",
        type="real_estate", currency="BRL", valuation_method="manual",
        purchase_date=date(2020, 5, 1), purchase_price=Decimal("400000.00"), source="manual", position=0,
    )
    session.add(house)
    await session.commit()

    [holding] = await _assets_input(session, test_workspace.id, "BRL")
    assert holding["purchase_price"] == "400000.00" and holding["purchase_date"] == "2020-05-01"
    assert holding["cost_basis"] is None and holding["average_price"] is None
    assert holding["units"] is None and holding["current_value"] == "400000.00"
    assert holding["group_id"] is None
    assert await _asset_transactions_input(session, test_workspace.id) == []


@pytest.mark.asyncio
async def test_another_workspaces_holdings_stay_out(session: AsyncSession, test_user, test_workspace):
    other = Workspace(
        id=uuid.uuid4(), name="Other", kind="personal", created_by_user_id=test_user.id,
        default_currency="BRL", locale="pt-BR",
    )
    session.add(other)
    await session.flush()
    theirs = Asset(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=other.id, name="Theirs",
        type="investment", currency="BRL", valuation_method="market_price", ticker="VALE3",
        units=Decimal("10"), average_price=Decimal("60"), purchase_price=Decimal("600"),
        source="manual", position=0,
    )
    session.add(theirs)
    await session.flush()
    session.add(_trade(theirs, "buy", date(2024, 1, 2), "10", "60"))
    await session.commit()

    assert await _assets_input(session, test_workspace.id, "BRL") == []
    assert await _asset_transactions_input(session, test_workspace.id) == []
