"""The invested-capital line: money put into the charted assets, by date.

Each scenario is worked out by hand from the ledger (buy = quantity x price
+ fee, sell = -(quantity x price - fee)) and compared with the cumulative
points the service returns.
"""

from __future__ import annotations

import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.asset import Asset
from app.models.asset_group import AssetGroup
from app.models.asset_transaction import AssetTransaction
from app.models.asset_value import AssetValue
from app.models.fx_rate import FxRate
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from app.core.app_clock import app_today
from app.services.portfolio_invested_service import get_invested_capital

D1 = date(2026, 3, 2)


def day(offset: int) -> date:
    return D1 + timedelta(days=offset)


async def use_currency(session: AsyncSession, user: User, currency: str = "EUR") -> None:
    user.preferences = {**(user.preferences or {}), "currency_display": currency}
    session.add(user)
    await session.commit()


async def holding(
    session: AsyncSession,
    user: User,
    workspace,
    name: str,
    *,
    currency: str = "EUR",
    group: AssetGroup | None = None,
    **fields,
) -> Asset:
    asset = Asset(
        id=uuid.uuid4(),
        user_id=user.id,
        workspace_id=workspace.id,
        name=name,
        type="stock",
        currency=currency,
        valuation_method=fields.pop("valuation_method", "market_price"),
        ticker=name,
        group_id=group.id if group else None,
        **fields,
    )
    session.add(asset)
    await session.flush()
    return asset


def trade(asset: Asset, kind: str, when: date, quantity: str, price: str, fee: str = "0"):
    return AssetTransaction(
        asset_id=asset.id,
        workspace_id=asset.workspace_id,
        kind=kind,
        quantity=Decimal(quantity),
        price=Decimal(price),
        fee=Decimal(fee),
        date=when,
    )


def close(asset: Asset, when: date, price: str, quantity: str = "10"):
    return AssetValue(
        asset_id=asset.id,
        workspace_id=asset.workspace_id,
        amount=Decimal(price) * Decimal(quantity),
        price=Decimal(price),
        date=when,
        source="market",
    )


def manual_value(asset: Asset, when: date, amount: str):
    return AssetValue(
        asset_id=asset.id,
        workspace_id=asset.workspace_id,
        amount=Decimal(amount),
        date=when,
        source="manual",
    )


def as_pairs(points: list[dict]) -> list[tuple[date, float]]:
    return [(point["date"], point["amount"]) for point in points]


@pytest.mark.asyncio
async def test_buys_and_sales_with_fees(session: AsyncSession, test_user: User, test_workspace):
    await use_currency(session, test_user)
    asset = await holding(session, test_user, test_workspace, "ABC")
    session.add_all(
        [
            trade(asset, "buy", day(0), "10", "100", "1"),
            trade(asset, "buy", day(1), "5", "110", "1"),
            trade(asset, "sell", day(2), "8", "120", "2"),
            close(asset, day(0), "100"),
            close(asset, day(1), "110"),
            close(asset, day(2), "120"),
        ]
    )
    await session.commit()

    points = await get_invested_capital(session, test_workspace.id, test_user.id, end_date=day(5))

    # 1000 + 1; + 550 + 1; - (960 - 2).
    assert as_pairs(points) == [(day(0), 1001.0), (day(1), 1552.0), (day(2), 594.0)]


@pytest.mark.asyncio
async def test_each_trade_uses_its_own_days_exchange_rate(
    session: AsyncSession, test_user: User, test_workspace
):
    await use_currency(session, test_user)
    asset = await holding(session, test_user, test_workspace, "USDX", currency="USD")
    session.add_all(
        [
            FxRate(
                base_currency="USD",
                quote_currency="EUR",
                date=day(0),
                rate=Decimal("0.90"),
                source="test",
            ),
            FxRate(
                base_currency="USD",
                quote_currency="EUR",
                date=day(1),
                rate=Decimal("0.95"),
                source="test",
            ),
            trade(asset, "buy", day(0), "10", "100"),
            trade(asset, "sell", day(1), "5", "120"),
            close(asset, day(0), "100"),
            close(asset, day(1), "120", "5"),
        ]
    )
    await session.commit()

    points = await get_invested_capital(session, test_workspace.id, test_user.id, end_date=day(5))

    # 1000 USD x 0.90 = 900; then 600 USD x 0.95 = 570 comes back.
    assert as_pairs(points) == [(day(0), 900.0), (day(1), 330.0)]


@pytest.mark.asyncio
async def test_split_moves_no_money(session: AsyncSession, test_user: User, test_workspace):
    await use_currency(session, test_user)
    asset = await holding(session, test_user, test_workspace, "SPLT")
    session.add_all(
        [
            trade(asset, "buy", day(0), "10", "100"),
            AssetTransaction(
                asset_id=asset.id,
                workspace_id=asset.workspace_id,
                kind="split",
                quantity=Decimal("0"),
                price=Decimal("0"),
                fee=Decimal("0"),
                old_units=1,
                new_units=2,
                date=day(1),
            ),
            trade(asset, "sell", day(2), "20", "60"),
            close(asset, day(0), "100"),
            close(asset, day(1), "50", "20"),
            close(asset, day(2), "60", "20"),
        ]
    )
    await session.commit()

    points = await get_invested_capital(session, test_workspace.id, test_user.id, end_date=day(5))

    assert as_pairs(points) == [(day(0), 1000.0), (day(2), -200.0)]


@pytest.mark.asyncio
async def test_manual_asset_with_cost_and_sale(
    session: AsyncSession, test_user: User, test_workspace
):
    await use_currency(session, test_user)
    asset = await holding(
        session,
        test_user,
        test_workspace,
        "House",
        valuation_method="manual",
        purchase_date=day(0),
        purchase_price=Decimal("5000"),
        sell_date=day(5),
        sell_price=Decimal("6500"),
    )
    session.add_all([manual_value(asset, day(0), "5000"), manual_value(asset, day(4), "6000")])
    await session.commit()

    points = await get_invested_capital(session, test_workspace.id, test_user.id, end_date=day(10))

    assert as_pairs(points) == [(day(0), 5000.0), (day(5), -1500.0)]


@pytest.mark.asyncio
async def test_sale_leaves_the_invested_line_on_the_chart_s_last_point(
    session: AsyncSession, test_user: User, test_workspace, monkeypatch
):
    """A holding valued at 100 and sold yesterday for 100: the chart drops it
    on the sale day, and the invested line has to drop the same day, or the
    gain reads -100 until another valuation adds a later point."""
    from app.services import asset_service

    today = day(6)
    sold_on = today - timedelta(days=1)
    monkeypatch.setattr(asset_service, "app_today", lambda: today)
    await use_currency(session, test_user)
    asset = await holding(
        session,
        test_user,
        test_workspace,
        "Art",
        valuation_method="manual",
        sell_date=sold_on,
        sell_price=Decimal("100"),
    )
    session.add(manual_value(asset, day(0), "100"))
    await session.commit()

    trend = await asset_service.get_portfolio_trend(
        session, test_workspace.id, test_user.id, primary_currency="EUR"
    )
    points = await get_invested_capital(session, test_workspace.id, test_user.id, end_date=today)

    last = trend["trend"][-1]
    assert last["date"] == sold_on.isoformat()
    assert last["_total"] == 0.0
    assert as_pairs(points) == [(day(0), 100.0), (sold_on, 0.0)]


@pytest.mark.asyncio
async def test_manual_asset_without_cost_counts_its_first_value(
    session: AsyncSession, test_user: User, test_workspace
):
    await use_currency(session, test_user)
    asset = await holding(session, test_user, test_workspace, "Fund", valuation_method="manual")
    session.add_all([manual_value(asset, day(0), "2000"), manual_value(asset, day(3), "2500")])
    await session.commit()

    points = await get_invested_capital(session, test_workspace.id, test_user.id, end_date=day(10))

    assert as_pairs(points) == [(day(0), 2000.0)]


async def two_wallets(session: AsyncSession, user: User, workspace):
    groups = []
    for name, price in (("W1", "100"), ("W2", "30")):
        group = AssetGroup(id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, name=name)
        session.add(group)
        await session.flush()
        asset = await holding(session, user, workspace, name, group=group)
        session.add_all([trade(asset, "buy", day(0), "10", price), close(asset, day(0), price)])
        groups.append(group)
    await session.commit()
    return groups


@pytest.mark.asyncio
async def test_collection_filter_limits_the_assets(
    session: AsyncSession, test_user: User, test_workspace
):
    await use_currency(session, test_user)
    w1, _ = await two_wallets(session, test_user, test_workspace)

    only_w1 = await get_invested_capital(
        session, test_workspace.id, test_user.id, [w1.id], end_date=day(5)
    )
    everything = await get_invested_capital(
        session, test_workspace.id, test_user.id, end_date=day(5)
    )

    assert as_pairs(only_w1) == [(day(0), 1000.0)]
    assert as_pairs(everything) == [(day(0), 1300.0)]


@pytest.mark.asyncio
async def test_archived_asset_is_left_out(session: AsyncSession, test_user: User, test_workspace):
    await use_currency(session, test_user)
    asset = await holding(session, test_user, test_workspace, "OLD", is_archived=True)
    session.add_all([trade(asset, "buy", day(0), "10", "100"), close(asset, day(0), "100")])
    await session.commit()

    assert (
        await get_invested_capital(session, test_workspace.id, test_user.id, end_date=day(5)) == []
    )


@pytest.mark.asyncio
async def test_empty_workspace_has_no_points(
    session: AsyncSession, test_user: User, test_workspace
):
    assert await get_invested_capital(session, test_workspace.id, test_user.id) == []


@pytest.mark.asyncio
async def test_group_of_another_workspace_filters_out_everything(
    session: AsyncSession, test_user: User, test_workspace
):
    await use_currency(session, test_user)
    await two_wallets(session, test_user, test_workspace)
    other = Workspace(
        id=uuid.uuid4(),
        name="Other",
        kind="personal",
        created_by_user_id=test_user.id,
        default_currency="EUR",
    )
    session.add(other)
    await session.flush()
    session.add(
        WorkspaceMember(id=uuid.uuid4(), workspace_id=other.id, user_id=test_user.id, role="owner")
    )
    foreign_group = AssetGroup(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=other.id, name="X"
    )
    session.add(foreign_group)
    await session.flush()
    foreign = await holding(session, test_user, other, "FOREIGN", group=foreign_group)
    session.add_all([trade(foreign, "buy", day(0), "10", "100"), close(foreign, day(0), "100")])
    await session.commit()

    points = await get_invested_capital(
        session, test_workspace.id, test_user.id, [foreign_group.id], end_date=day(5)
    )
    own = await get_invested_capital(
        session, other.id, test_user.id, [foreign_group.id], end_date=day(5)
    )

    assert points == []
    # The same wallet does have points in its own workspace.
    assert as_pairs(own) == [(day(0), 1000.0)]


@pytest.mark.asyncio
async def test_trade_dated_after_today_is_counted_without_an_end_date(
    session: AsyncSession, test_user: User, test_workspace
):
    await use_currency(session, test_user)
    today = app_today()
    asset = await holding(session, test_user, test_workspace, "FUT")
    session.add_all(
        [
            trade(asset, "buy", today - timedelta(days=3), "10", "100"),
            trade(asset, "buy", today + timedelta(days=2), "5", "100"),
            close(asset, today - timedelta(days=3), "100"),
        ]
    )
    await session.commit()

    points = await get_invested_capital(session, test_workspace.id, test_user.id)

    assert as_pairs(points) == [
        (today - timedelta(days=3), 1000.0),
        (today + timedelta(days=2), 1500.0),
    ]


@pytest.mark.asyncio
async def test_cents_do_not_drift_when_only_the_total_is_rounded(
    session: AsyncSession, test_user: User, test_workspace
):
    await use_currency(session, test_user)
    asset = await holding(session, test_user, test_workspace, "CENT")
    for offset in range(3):
        session.add_all(
            [trade(asset, "buy", day(offset), "0.335", "3"), close(asset, day(offset), "3")]
        )
    await session.commit()

    points = await get_invested_capital(session, test_workspace.id, test_user.id, end_date=day(5))

    # 1.005, 2.010 and 3.015 exactly, rounded half to even only at the total.
    assert as_pairs(points) == [(day(0), 1.0), (day(1), 2.01), (day(2), 3.02)]


async def synced(
    session: AsyncSession,
    user: User,
    workspace,
    name: str,
    metadata: dict,
    snapshots: list[tuple],
) -> Asset:
    """A provider-synced holding with no ledger: (day, amount, unit price[, gross]) snapshots."""
    asset = await holding(
        session,
        user,
        workspace,
        name,
        valuation_method="manual",
        source="pluggy",
        external_metadata=metadata,
    )
    session.add_all(
        AssetValue(
            asset_id=asset.id,
            workspace_id=workspace.id,
            amount=Decimal(snapshot[1]),
            price=Decimal(snapshot[2]) if snapshot[2] else None,
            gross_amount=Decimal(snapshot[3]) if len(snapshot) > 3 else None,
            date=day(snapshot[0]),
            source="sync",
        )
        for snapshot in snapshots
    )
    await session.commit()
    return asset


@pytest.mark.asyncio
async def test_synced_position_counts_the_change_in_shares(
    session: AsyncSession, test_user: User, test_workspace
):
    await use_currency(session, test_user)
    # 10 shares at 100; 15 at 110 (+5 x 110); 10 at 120 (-5 x 120).
    await synced(
        session,
        test_user,
        test_workspace,
        "POS",
        {"type": "EQUITY"},
        [(0, "1000", "100"), (1, "1650", "110"), (2, "1200", "120")],
    )

    points = await get_invested_capital(session, test_workspace.id, test_user.id, end_date=day(5))

    assert as_pairs(points) == [(day(0), 1000.0), (day(1), 1550.0), (day(2), 950.0)]


@pytest.mark.asyncio
async def test_synced_fixed_income_without_shares_reads_a_drop_as_a_redemption(
    session: AsyncSession, test_user: User, test_workspace
):
    await use_currency(session, test_user)
    await synced(
        session,
        test_user,
        test_workspace,
        "CDB",
        {"type": "FIXED_INCOME", "status": "ACTIVE"},
        # Pre-tax values differ, so reading them instead would redeem 507, not 510.
        [
            (0, "1000", None, "1000"),
            (1, "1010", None, "1012"),
            (2, "500", None, "505"),
            (3, "505", None, "510"),
        ],
    )

    points = await get_invested_capital(session, test_workspace.id, test_user.id, end_date=day(5))

    # 1000 in; the rise is yield; the 510 drop of the withdrawable value, as the
    # chart draws it, is a redemption; the rest is yield.
    assert as_pairs(points) == [(day(0), 1000.0), (day(2), 490.0)]


@pytest.mark.asyncio
async def test_manual_asset_sold_without_a_price_returns_its_last_value(
    session: AsyncSession, test_user: User, test_workspace
):
    await use_currency(session, test_user)
    asset = await holding(
        session, test_user, test_workspace, "Fund", valuation_method="manual", sell_date=day(5)
    )
    session.add_all([manual_value(asset, day(0), "2000"), manual_value(asset, day(3), "2500")])
    await session.commit()

    points = await get_invested_capital(session, test_workspace.id, test_user.id, end_date=day(10))

    assert as_pairs(points) == [(day(0), 2000.0), (day(5), -500.0)]


@pytest.mark.asyncio
async def test_sale_today_without_a_price_leaves_at_today_s_rate(
    session: AsyncSession, test_user: User, test_workspace, monkeypatch
):
    """USD 100 valued at a rate of 5 and sold today, with no price, at a rate
    of 6: the proceeds leave today at 600, not at yesterday's 500."""
    from app.services import asset_service

    today = day(4)
    monkeypatch.setattr(asset_service, "app_today", lambda: today)
    await use_currency(session, test_user)
    asset = await holding(
        session,
        test_user,
        test_workspace,
        "Fund",
        currency="USD",
        valuation_method="manual",
        sell_date=today,
    )
    session.add_all(
        [
            FxRate(
                base_currency="USD",
                quote_currency="EUR",
                date=day(0),
                rate=Decimal("5"),
                source="test",
            ),
            FxRate(
                base_currency="USD",
                quote_currency="EUR",
                date=today,
                rate=Decimal("6"),
                source="test",
            ),
            manual_value(asset, day(0), "100"),
        ]
    )
    await session.commit()

    points = await get_invested_capital(session, test_workspace.id, test_user.id, end_date=today)

    assert as_pairs(points) == [(day(0), 500.0), (today, -100.0)]


@pytest.mark.asyncio
async def test_route_returns_points_for_owner_and_viewer(
    client: AsyncClient,
    session: AsyncSession,
    test_user: User,
    test_workspace,
    auth_headers: dict,
    viewer_auth_headers: dict,
):
    await use_currency(session, test_user)
    w1, _ = await two_wallets(session, test_user, test_workspace)

    # The viewer reads in their own currency (the app default, USD): at
    # 0.5 EUR per USD the same 1300 EUR invested is 2600 USD.
    session.add(
        FxRate(
            base_currency="USD",
            quote_currency="EUR",
            date=day(0),
            rate=Decimal("0.5"),
            source="test",
        )
    )
    await session.commit()

    for headers, amount in ((auth_headers, 1300.0), (viewer_auth_headers, 2600.0)):
        response = await client.get("/api/assets/portfolio-invested", headers=headers)
        assert response.status_code == 200
        assert response.json() == [{"date": day(0).isoformat(), "amount": pytest.approx(amount)}]

    filtered = await client.get(
        "/api/assets/portfolio-invested",
        params={"asset_group_ids": [str(w1.id)]},
        headers=auth_headers,
    )
    assert filtered.status_code == 200
    assert filtered.json() == [{"date": day(0).isoformat(), "amount": 1000.0}]


@pytest.mark.asyncio
async def test_a_connected_holding_gone_after_a_partial_sale_takes_out_what_it_still_held(
    session: AsyncSession, test_user: User, test_workspace, test_connection
):
    """The connection's trades sold half, then it reported the rest gone with
    no sale: the other half comes out at its last price, once."""
    await use_currency(session, test_user)
    asset = await holding(
        session, test_user, test_workspace, "ABCD3",
        valuation_method="manual",
        source="pluggy",
        connection_id=test_connection.id,
        external_metadata={"type": "EQUITY", "status": "TOTAL_WITHDRAWAL"},
        units=Decimal("5"),
        sell_date=day(8),
    )
    buy = trade(asset, "buy", day(0), "10", "20")
    sale = trade(asset, "sell", day(8), "5", "22")
    buy.source = sale.source = "pluggy"
    session.add_all([buy, sale, close(asset, day(3), "22")])
    await session.commit()

    points = await get_invested_capital(session, test_workspace.id, test_user.id, end_date=day(12))

    # 200 in; the sale's 110 back; the other 5 shares' 110 back.
    assert as_pairs(points)[-1][1] == pytest.approx(-20.0)


@pytest.mark.asyncio
async def test_a_write_off_after_a_partial_sale_takes_nothing_more_out(
    session: AsyncSession, test_user: User, test_workspace, test_connection
):
    """Half sold at 22, the rest written off with a sale price of 0: only
    the sale's 110 comes back."""
    await use_currency(session, test_user)
    asset = await holding(
        session, test_user, test_workspace, "ABCD3",
        valuation_method="manual",
        source="pluggy",
        connection_id=test_connection.id,
        external_metadata={"type": "EQUITY"},
        units=Decimal("5"),
        sell_date=day(8),
        sell_price=Decimal("0"),
    )
    buy = trade(asset, "buy", day(0), "10", "20")
    sale = trade(asset, "sell", day(3), "5", "22")
    buy.source = sale.source = "pluggy"
    session.add_all([buy, sale, close(asset, day(1), "20"), close(asset, day(5), "22", "5")])
    await session.commit()

    points = await get_invested_capital(session, test_workspace.id, test_user.id, end_date=day(12))

    assert as_pairs(points)[-1][1] == pytest.approx(90.0)


@pytest.mark.asyncio
async def test_a_buy_no_valuation_showed_counts_when_the_holding_is_sold(
    session: AsyncSession, test_user: User, test_workspace
):
    """The connection's valuations never showed a second buy of 5, then the
    whole holding was sold for 330: both buys went in, the 330 came out."""
    await use_currency(session, test_user)
    asset = await holding(
        session, test_user, test_workspace, "ABCD3",
        valuation_method="manual",
        source="pluggy",
        external_metadata={"type": "EQUITY"},
        sell_date=day(8),
        sell_price=Decimal("330"),
    )
    first = trade(asset, "buy", day(0), "10", "20")
    second = trade(asset, "buy", day(4), "5", "22")
    first.source = second.source = "pluggy"
    session.add_all([first, second, close(asset, day(1), "20"), close(asset, day(5), "22")])
    await session.commit()

    points = await get_invested_capital(session, test_workspace.id, test_user.id, end_date=day(12))

    # 200 + 110 in, 330 out.
    assert as_pairs(points)[-1][1] == pytest.approx(-20.0)


@pytest.mark.asyncio
async def test_a_buy_no_valuation_showed_counts_on_the_sale_day(
    session: AsyncSession, test_user: User, test_workspace
):
    """The chart ends on sell_date: the buy no valuation showed is in, like
    the sale's 330 that left that day."""
    await use_currency(session, test_user)
    asset = await holding(
        session, test_user, test_workspace, "ABCD3",
        valuation_method="manual",
        source="pluggy",
        external_metadata={"type": "EQUITY"},
        sell_date=day(8),
        sell_price=Decimal("330"),
    )
    first = trade(asset, "buy", day(0), "10", "20")
    second = trade(asset, "buy", day(4), "5", "22")
    first.source = second.source = "pluggy"
    session.add_all([first, second, close(asset, day(1), "20"), close(asset, day(5), "22")])
    await session.commit()

    points = await get_invested_capital(session, test_workspace.id, test_user.id, end_date=day(8))

    assert as_pairs(points)[-1] == (day(8), pytest.approx(-20.0))


@pytest.mark.asyncio
async def test_a_pending_buys_fee_does_not_leave_with_the_holding(
    session: AsyncSession, test_user: User, test_workspace
):
    """A second buy of 5 at 22 with a fee of 10 that no valuation showed (no
    unit prices), then the holding gone: it leaves at 220 plus the 110 of
    shares, and the fee stays spent."""
    await use_currency(session, test_user)
    asset = await holding(
        session, test_user, test_workspace, "ABCD3",
        valuation_method="manual",
        source="pluggy",
        external_metadata={"type": "EQUITY"},
        sell_date=day(8),
    )
    first = trade(asset, "buy", day(0), "10", "20")
    second = trade(asset, "buy", day(4), "5", "22", fee="10")
    first.source = second.source = "pluggy"
    session.add_all(
        [first, second, manual_value(asset, day(1), "200"), manual_value(asset, day(5), "220")]
    )
    await session.commit()

    points = await get_invested_capital(session, test_workspace.id, test_user.id, end_date=day(12))

    # 200 + 120 in, 330 out.
    assert as_pairs(points)[-1][1] == pytest.approx(-10.0)


@pytest.mark.asyncio
async def test_what_a_pending_sale_leaves_exits_at_the_valuation_not_the_stored_sale_price(
    session: AsyncSession, test_user: User, test_workspace
):
    """Half sold at 22 after the last valuation, which counts 10 shares at
    24, and the holding keeps a sale price of 220: the other 5 shares leave
    at that valuation's 120."""
    await use_currency(session, test_user)
    asset = await holding(
        session, test_user, test_workspace, "ABCD3",
        valuation_method="manual",
        source="pluggy",
        external_metadata={"type": "EQUITY"},
        sell_date=day(8),
        sell_price=Decimal("220"),
    )
    buy = trade(asset, "buy", day(0), "10", "20")
    sale = trade(asset, "sell", day(7), "5", "22")
    buy.source = sale.source = "pluggy"
    session.add_all([buy, sale, close(asset, day(1), "20"), close(asset, day(6), "24")])
    await session.commit()

    points = await get_invested_capital(session, test_workspace.id, test_user.id, end_date=day(12))

    # 200 in; the sale's 110 and the other 5 shares' 120 back.
    assert as_pairs(points)[-1][1] == pytest.approx(-30.0)


@pytest.mark.asyncio
async def test_a_connected_holding_whose_sale_day_valuation_misses_the_sale_takes_out_only_the_rest(
    session: AsyncSession, test_user: User, test_workspace, test_connection
):
    """The connection's trades add up, but its sale-day valuation still
    counts all 10 shares: the chart keeps that figure, so only the 5 left
    come out on top of the sale."""
    await use_currency(session, test_user)
    asset = await holding(
        session, test_user, test_workspace, "ABCD3",
        valuation_method="manual",
        source="pluggy",
        connection_id=test_connection.id,
        external_metadata={"type": "EQUITY", "status": "TOTAL_WITHDRAWAL"},
        units=Decimal("5"),
        sell_date=day(8),
    )
    buy = trade(asset, "buy", day(0), "10", "20")
    sale = trade(asset, "sell", day(8), "5", "22")
    buy.source = sale.source = "pluggy"
    session.add_all([buy, sale, close(asset, day(1), "20"), close(asset, day(8), "22")])
    await session.commit()

    points = await get_invested_capital(session, test_workspace.id, test_user.id, end_date=day(12))

    # 200 in; the sale's 110 and the other 5 shares' 110 back.
    assert as_pairs(points)[-1][1] == pytest.approx(-20.0)
