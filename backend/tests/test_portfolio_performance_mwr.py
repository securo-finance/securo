from __future__ import annotations

import math
import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.asset import Asset
from app.models.asset_transaction import AssetTransaction
from app.models.asset_value import AssetValue
from app.models.user import User
from app.providers.benchmark import BenchmarkHistoryPoint
from app.services.money_weighted_return import (
    money_weighted_return,
    money_weighted_returns,
    range_return,
)
from app.services.portfolio_performance_service import (
    _benchmark_shadow_portfolio,
    get_portfolio_performance_multi,
    time_weighted_returns,
)

D0 = date(2025, 1, 1)


def day(offset: int) -> date:
    return D0 + timedelta(days=offset)


class MultiHistoryProvider:
    def __init__(self, points: dict[str, list[BenchmarkHistoryPoint]]) -> None:
        self.points = points

    async def history(self, provider_name, symbol, start_date, end_date):
        return self.points[symbol]


def test_money_weighted_return_without_flows_is_the_plain_change():
    assert money_weighted_return(day(0), 1000, [], day(365), 1100) == pytest.approx(10.0)
    assert money_weighted_return(day(0), 1000, [], day(30), 900) == pytest.approx(-10.0)


def test_money_weighted_return_rewards_buying_before_a_rise():
    """Halve, double the stake at the bottom, recover: flat time-weighted,
    a gain money-weighted, since most of the money caught the recovery."""
    values = [(day(0), 100.0), (day(15), 50.0 + 100.0), (day(30), 300.0)]
    assert time_weighted_returns(values, {day(15): 100.0})[-1][1] == pytest.approx(0.0)
    # -100 - 100 g^-0.5 + 300 g^-1 = 0  =>  g^-0.5 = (1 + sqrt(13)) / 6
    expected = (36 / (1 + math.sqrt(13)) ** 2 - 1) * 100
    assert money_weighted_returns(values, {day(15): (100.0, 0.0)})[-1][1] == pytest.approx(expected)


def test_money_weighted_return_ignores_the_days_before_the_first_buy():
    late = money_weighted_return(day(0), 0, [(day(181), 1000)], day(365), 1100)
    assert late == pytest.approx(10.0)


def test_money_weighted_return_of_a_same_day_round_trip_is_the_ratio():
    result = money_weighted_return(day(0), 0, [(day(1), 1000), (day(1), -990)], day(5), 0)
    assert result == pytest.approx(-1.0)


def test_money_weighted_series_keeps_a_same_day_buy_and_sale_apart():
    # Bought for 1000 and sold for 990 on one day: 1% lost on the trade,
    # not all of the 10 it cost on net.
    values = [(day(0), 0.0), (day(1), 0.0), (day(5), 0.0)]
    series = money_weighted_returns(values, {day(1): (1000.0, 990.0)})
    assert series[-1][1] == pytest.approx(-1.0)


def test_money_weighted_line_and_range_pick_the_same_of_two_rates():
    # 100 in, 230 out halfway, 132 back in at the end: both +21% and +44%
    # balance this cash. A warm start near one of them must not pick it.
    dates = [day(0), day(10), day(20)]
    values = [100.0, 0.0, 0.0]
    flows = [(0.0, 0.0), (0.0, 230.0), (132.0, 0.0)]
    line = money_weighted_returns(list(zip(dates, values)), dict(zip(dates, flows)))
    assert line[-1][1] == pytest.approx(range_return(dates, values, flows, 0, 2))
    cash = [(day(10), -230.0), (day(20), 132.0)]
    for guess in (0.0, 21.0, 44.0, 130.0):
        assert money_weighted_return(day(0), 100.0, cash, day(20), 0.0, guess=guess) == (
            pytest.approx(range_return(dates, values, flows, 0, 2))
        )


def test_money_weighted_return_edges():
    assert money_weighted_return(day(0), 0, [], day(10), 0) == 0.0
    # Everything bought is gone.
    assert money_weighted_return(day(0), 0, [(day(1), 500)], day(10), 0) == -100.0
    # Money taken out that was never put in balances at no rate.
    assert money_weighted_return(day(0), 0, [(day(1), -500)], day(10), 0) is None


def test_money_weighted_return_finds_a_rate_the_search_ends_do_not_separate():
    # 100 in, 240 out, 120 back in: from 0% the slope is flat and both ends
    # of the search are negative, yet -49.6% and +185% both balance the cash.
    # The one nearer 0% is taken, by the line and by a range alike.
    expected = (1 / (1 + math.sqrt(1 / 6)) ** 2 - 1) * 100
    cash = [(day(10), -240.0), (day(20), 120.0)]
    assert money_weighted_return(day(0), 100.0, cash, day(20), 0.0) == pytest.approx(expected)
    dates = [day(0), day(10), day(20)]
    values = [100.0, 0.0, 0.0]
    flows = [(0.0, 0.0), (0.0, 240.0), (120.0, 0.0)]
    line = money_weighted_returns(list(zip(dates, values)), dict(zip(dates, flows)))
    assert line[-1][1] == pytest.approx(expected)
    assert range_return(dates, values, flows, 0, 2) == pytest.approx(expected)


def test_money_weighted_series_stays_flat_after_selling_everything():
    values = [(day(0), 100.0), (day(10), 110.0), (day(20), 0.0), (day(40), 0.0)]
    series = money_weighted_returns(values, {day(20): (0.0, 110.0)})
    assert series[0] == (day(0), 0.0)
    assert series[-1][1] == pytest.approx(10.0)
    assert series[-1][1] == pytest.approx(series[-2][1])


def test_shadow_benchmark_gets_the_portfolios_money_on_the_same_days():
    history = [(day(0), 100.0), (day(15), 50.0), (day(30), 100.0)]
    values, moved = _benchmark_shadow_portfolio(
        history, day(0), day(30), 100.0, {day(15): (100.0, 0.0)}, set()
    )
    assert values == [(day(0), 100.0), (day(15), 150.0), (day(30), 300.0)]
    assert moved == {day(15): (100.0, 0.0)}


def test_shadow_benchmark_only_pays_out_what_it_holds():
    history = [(day(0), 100.0), (day(10), 50.0), (day(20), 50.0)]
    values, moved = _benchmark_shadow_portfolio(
        history, day(0), day(20), 100.0, {day(10): (0.0, 80.0)}, set()
    )
    assert moved == {day(10): (0.0, 50.0)}
    assert values[-1] == (day(20), 0.0)


def test_shadow_benchmark_sells_everything_when_the_portfolio_does():
    # The portfolio sold out for 110; the index did better (120), so a sale
    # of the same amount would leave 10 in the shadow compounding to the end.
    history = [(day(0), 100.0), (day(365), 120.0), (day(730), 144.0)]
    values, moved = _benchmark_shadow_portfolio(
        history, day(0), day(730), 100.0, {day(365): (0.0, 110.0)}, set(), exits={day(365)}
    )
    assert moved == {day(365): (0.0, pytest.approx(120.0))}
    assert values[-1] == (day(730), 0.0)
    returns = money_weighted_returns(values, moved)
    # +20% over the time the money was in, not +44% stretched to day 730.
    assert returns[-1][1] == pytest.approx(20.0)


def test_shadow_benchmark_buys_money_bought_at_open_at_the_earlier_price():
    # 1000 bought on day 1, first reported on day 31 already worth 1100:
    # the shadow buys at the index's price as of the earlier valuation too.
    history = [(day(0), 100.0), (day(31), 110.0)]
    values, moved = _benchmark_shadow_portfolio(
        history,
        day(0),
        day(31),
        0.0,
        {day(31): (1000.0, 0.0)},
        {day(0), day(31)},
        opening={day(31): 1000.0},
    )
    assert moved == {day(31): (1000.0, 0.0)}
    assert values[-1] == (day(31), pytest.approx(1100.0))


def test_shadow_benchmark_keeps_an_opening_purchase_beside_a_same_day_sale():
    # 100 bought at the earlier price and 100 sold that day: the purchase
    # still happens, at 100, and the sale at 150 takes out a third of it.
    history = [(day(0), 100.0), (day(10), 150.0), (day(20), 200.0)]
    values, moved = _benchmark_shadow_portfolio(
        history,
        day(0),
        day(20),
        100.0,
        {day(10): (100.0, 100.0)},
        {day(0), day(10), day(20)},
        opening={day(10): 100.0},
    )
    assert moved == {day(10): (100.0, 100.0)}
    # 2 units bought by day 10, 2/3 of one sold: 4/3 units at 200.
    assert values[-1] == (day(20), pytest.approx(200.0 * 4 / 3))


def test_shadow_benchmark_sells_out_on_an_exit_with_nothing_taken_out():
    # The portfolio's only holding was written off (sold for nothing).
    history = [(day(0), 100.0), (day(10), 110.0), (day(20), 150.0)]
    values, moved = _benchmark_shadow_portfolio(
        history, day(0), day(20), 100.0, {}, {day(0), day(10), day(20)}, exits={day(10)}
    )
    assert moved == {day(10): (0.0, pytest.approx(110.0))}
    assert values[-1] == (day(20), 0.0)


async def _dip_and_top_up(session: AsyncSession, user: User, workspace) -> tuple[date, date, date]:
    """A fund that halves and recovers, plus a second one bought at the dip."""
    end = date.today()
    start = end - timedelta(days=30)
    mid = start + timedelta(days=15)
    first, second = (
        Asset(
            id=uuid.uuid4(),
            user_id=user.id,
            workspace_id=workspace.id,
            name=name,
            type="fund",
            currency="BRL",
            valuation_method="manual",
            purchase_date=bought,
            purchase_price=Decimal("100"),
        )
        for name, bought in (("First", start), ("Second", mid))
    )
    session.add_all([first, second])
    await session.flush()
    session.add_all(
        AssetValue(
            asset_id=asset.id,
            workspace_id=workspace.id,
            amount=Decimal(amount),
            date=when,
            source="manual",
        )
        for asset, when, amount in (
            (first, start, "100"),
            (first, mid, "50"),
            (first, end, "100"),
            (second, mid, "100"),
            (second, end, "200"),
        )
    )
    await session.commit()
    return start, mid, end


@pytest.mark.asyncio
async def test_money_weighted_performance_compares_shadow_benchmarks(
    session: AsyncSession, test_user: User, test_workspace
):
    start, mid, end = await _dip_and_top_up(session, test_user, test_workspace)
    provider = MultiHistoryProvider(
        {
            # Moves exactly like the portfolio: same money, same result.
            "^SAME": [
                BenchmarkHistoryPoint(start, 100.0),
                BenchmarkHistoryPoint(mid, 50.0),
                BenchmarkHistoryPoint(end, 100.0),
            ],
            "^FLAT": [BenchmarkHistoryPoint(start, 100.0), BenchmarkHistoryPoint(end, 100.0)],
        }
    )
    expected = (36 / (1 + math.sqrt(13)) ** 2 - 1) * 100

    twr = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        [("yahoo", "^SAME"), ("yahoo", "^FLAT")],
        "3m",
        end_date=end,
        provider=provider,  # type: ignore[arg-type]
    )
    assert twr.method == "twr"
    assert twr.portfolio_return == pytest.approx(0.0)
    assert twr.money_weighted is None
    assert twr.risk is not None

    mwr = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        [("yahoo", "^SAME"), ("yahoo", "^FLAT")],
        "3m",
        end_date=end,
        provider=provider,  # type: ignore[arg-type]
        method="mwr",
    )
    assert mwr.method == "mwr"
    assert mwr.portfolio_return == pytest.approx(expected, abs=1e-5)
    assert mwr.risk is None
    same, flat = mwr.benchmarks
    assert same.risk is None
    assert flat.risk is None
    assert same.benchmark_return == pytest.approx(expected, abs=1e-5)
    assert same.excess_return == pytest.approx(0.0, abs=1e-5)
    assert flat.benchmark_return == pytest.approx(0.0, abs=1e-5)

    series = mwr.money_weighted
    assert series is not None
    dates = [point.date for point in mwr.points]
    assert len(series.values) == len(series.flows) == len(dates)
    assert series.values[0] == 100.0 and series.values[-1] == 300.0
    assert series.flows[dates.index(mid)] == (100.0, 0.0)
    assert sum(put_in for put_in, _ in series.flows) == 100.0
    assert series.benchmark_values["yahoo:^FLAT"][-1] == 200.0
    assert series.benchmark_flows["yahoo:^SAME"] == series.flows


@pytest.mark.asyncio
async def test_money_weighted_counts_market_trades_as_money_moved(
    session: AsyncSession, test_user: User, test_workspace
):
    """The dip case again, as ledger trades in a market-priced holding: a share
    bought at 100, two more at the dip at 50, all worth 100 at the end."""
    end = date.today()
    start = end - timedelta(days=30)
    mid = start + timedelta(days=15)
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Stock",
        type="stock",
        currency="BRL",
        valuation_method="market_price",
    )
    session.add(asset)
    await session.flush()
    session.add_all(
        AssetTransaction(
            asset_id=asset.id,
            workspace_id=test_workspace.id,
            kind="buy",
            quantity=Decimal(quantity),
            price=Decimal(price),
            fee=Decimal(fee),
            date=when,
        )
        for when, quantity, price, fee in ((start, "1", "100", "0"), (mid, "2", "50", "2"))
    )
    session.add_all(
        AssetValue(
            asset_id=asset.id,
            workspace_id=test_workspace.id,
            amount=Decimal(amount),
            price=Decimal(price),
            date=when,
            source="market",
        )
        for when, amount, price in ((start, "100", "100"), (mid, "150", "50"), (end, "300", "100"))
    )
    await session.commit()
    provider = MultiHistoryProvider(
        {
            "^SAME": [
                BenchmarkHistoryPoint(start, 100.0),
                BenchmarkHistoryPoint(mid, 50.0),
                BenchmarkHistoryPoint(end, 100.0),
            ],
            "^FLAT": [BenchmarkHistoryPoint(start, 100.0), BenchmarkHistoryPoint(end, 100.0)],
        }
    )

    mwr = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        [("yahoo", "^SAME"), ("yahoo", "^FLAT")],
        "3m",
        end_date=end,
        provider=provider,  # type: ignore[arg-type]
        method="mwr",
    )

    # The 2 fee is paid on top of the 100 bought at the dip.
    paid_in = [(mid, 102.0)]
    assert mwr.portfolio_return == pytest.approx(
        money_weighted_return(start, 100.0, paid_in, end, 300.0), abs=1e-5
    )
    same, flat = mwr.benchmarks
    # The shadow buys the index with all 102: 100 + 102 / 50 x 100 at the end.
    assert same.benchmark_return == pytest.approx(
        money_weighted_return(start, 100.0, paid_in, end, 304.0), abs=1e-5
    )
    # The flat index is bought with the same money at the dip: no gain at all.
    assert flat.benchmark_return == pytest.approx(0.0, abs=1e-5)
    series = mwr.money_weighted
    assert series is not None
    dates = [point.date for point in mwr.points]
    assert series.flows[dates.index(mid)] == (102.0, 0.0)


@pytest.mark.asyncio
async def test_money_weighted_benchmark_starting_late_buys_in_on_its_start(
    session: AsyncSession, test_user: User, test_workspace
):
    start, mid, end = await _dip_and_top_up(session, test_user, test_workspace)
    # No close on or before the portfolio's start: compared from its own first.
    provider = MultiHistoryProvider(
        {"^LATE": [BenchmarkHistoryPoint(mid, 50.0), BenchmarkHistoryPoint(end, 100.0)]}
    )

    mwr = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        [("yahoo", "^LATE")],
        "3m",
        end_date=end,
        provider=provider,  # type: ignore[arg-type]
        method="mwr",
    )

    (late,) = mwr.benchmarks
    assert late.start_date == mid
    # It buys what the portfolio held on that day (50 + the 100 top-up) and
    # doubles; so does the portfolio from then on, with no money moved after.
    assert late.benchmark_return == pytest.approx(100.0, abs=1e-5)
    assert late.excess_return == pytest.approx(0.0, abs=1e-5)
    series = mwr.money_weighted
    assert series is not None
    dates = [point.date for point in mwr.points]
    values = series.benchmark_values["yahoo:^LATE"]
    flows = series.benchmark_flows["yahoo:^LATE"]
    assert values[dates.index(start)] == 0.0
    assert values[dates.index(mid)] == 150.0 and values[-1] == 300.0
    # Its first value counts as money in, so a range from before it re-solves
    # to the same return instead of growing from nothing.
    assert flows[dates.index(mid)] == (150.0, 0.0)
    assert sum(put_in for put_in, _ in flows) == 150.0


@pytest.mark.asyncio
async def test_money_weighted_line_matches_a_range_from_the_start(
    session: AsyncSession, test_user: User, test_workspace
):
    """Dragging from the chart's first date to any point reads the line there,
    also on dates only a benchmark close adds."""
    start, mid, end = await _dip_and_top_up(session, test_user, test_workspace)
    closes = [start, start + timedelta(days=5), mid, mid + timedelta(days=7), end]
    provider = MultiHistoryProvider(
        {"^IDX": [BenchmarkHistoryPoint(when, 100.0 + index) for index, when in enumerate(closes)]}
    )

    mwr = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        [("yahoo", "^IDX")],
        "3m",
        end_date=end,
        provider=provider,  # type: ignore[arg-type]
        method="mwr",
    )

    series = mwr.money_weighted
    assert series is not None
    dates = [point.date for point in mwr.points]
    assert start + timedelta(days=5) in dates
    benchmark_values = series.benchmark_values["yahoo:^IDX"]
    benchmark_flows = series.benchmark_flows["yahoo:^IDX"]
    for index, point in enumerate(mwr.points):
        assert point.portfolio == pytest.approx(
            range_return(dates, series.values, series.flows, 0, index), abs=1e-5
        )
        assert point.benchmarks["yahoo:^IDX"] == pytest.approx(
            range_return(dates, benchmark_values, benchmark_flows, 0, index), abs=1e-5
        )
    assert mwr.portfolio_return == pytest.approx(mwr.points[-1].portfolio, abs=1e-5)


async def _sell_everything_and_compare(
    session: AsyncSession, test_user: User, test_workspace, sale_price: str
):
    end = date.today()
    start = end - timedelta(days=60)
    sold_on = start + timedelta(days=30)
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Stock",
        type="stock",
        currency="BRL",
        valuation_method="market_price",
    )
    session.add(asset)
    await session.flush()
    session.add_all(
        AssetTransaction(
            asset_id=asset.id,
            workspace_id=test_workspace.id,
            kind=kind,
            quantity=Decimal("1"),
            price=Decimal(price),
            date=when,
        )
        for when, kind, price in ((start, "buy", "100"), (sold_on, "sell", sale_price))
    )
    session.add_all(
        AssetValue(
            asset_id=asset.id,
            workspace_id=test_workspace.id,
            amount=Decimal(amount),
            price=Decimal(price),
            date=when,
            source="market",
        )
        for when, amount, price in (
            (start, "100", "100"),
            (sold_on, "0", sale_price),
            (end, "0", "130"),
        )
    )
    await session.commit()
    provider = MultiHistoryProvider(
        {
            "^UP": [
                BenchmarkHistoryPoint(start, 100.0),
                BenchmarkHistoryPoint(sold_on, 120.0),
                BenchmarkHistoryPoint(end, 144.0),
            ]
        }
    )

    mwr = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        [("yahoo", "^UP")],
        "3m",
        end_date=end,
        provider=provider,  # type: ignore[arg-type]
        method="mwr",
    )

    return mwr


@pytest.mark.asyncio
async def test_money_weighted_full_sale_closes_the_shadow_too(
    session: AsyncSession, test_user: User, test_workspace
):
    mwr = await _sell_everything_and_compare(session, test_user, test_workspace, "110")
    assert mwr.portfolio_return == pytest.approx(10.0, abs=1e-5)
    (up,) = mwr.benchmarks
    # Both were invested from the start to the sale: +20% against +10%.
    assert up.benchmark_return == pytest.approx(20.0, abs=1e-5)
    assert up.excess_return == pytest.approx(-10.0, abs=1e-5)


@pytest.mark.asyncio
async def test_money_weighted_write_off_closes_the_shadow_too(
    session: AsyncSession, test_user: User, test_workspace
):
    # Sold for nothing: no money comes out, but the portfolio is closed.
    mwr = await _sell_everything_and_compare(session, test_user, test_workspace, "0")
    assert mwr.portfolio_return == pytest.approx(-100.0, abs=1e-5)
    (up,) = mwr.benchmarks
    assert up.benchmark_return == pytest.approx(20.0, abs=1e-5)


@pytest.mark.asyncio
async def test_money_weighted_round_trip_from_empty_closes_the_shadow(
    session: AsyncSession, test_user: User, test_workspace
):
    """Nothing held, bought for 1000 and sold for 900 on one day: the shadow
    must not keep the 100 the sale left it and grow it afterwards."""
    end = date.today()
    start = end - timedelta(days=60)
    traded_on = start + timedelta(days=20)
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Day trade",
        type="stock",
        currency="BRL",
        valuation_method="market_price",
    )
    session.add(asset)
    await session.flush()
    session.add_all(
        AssetTransaction(
            asset_id=asset.id,
            workspace_id=test_workspace.id,
            kind=kind,
            quantity=Decimal("10"),
            price=Decimal(price),
            date=traded_on,
        )
        for kind, price in (("buy", "100"), ("sell", "90"))
    )
    session.add_all(
        AssetValue(
            asset_id=asset.id,
            workspace_id=test_workspace.id,
            amount=Decimal("0"),
            price=Decimal("90"),
            date=when,
            source="market",
        )
        for when in (traded_on, end)
    )
    await session.commit()
    provider = MultiHistoryProvider(
        {
            "^UP": [
                BenchmarkHistoryPoint(start, 100.0),
                BenchmarkHistoryPoint(traded_on, 100.0),
                BenchmarkHistoryPoint(end, 200.0),
            ]
        }
    )

    mwr = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        [("yahoo", "^UP")],
        "3m",
        end_date=end,
        provider=provider,  # type: ignore[arg-type]
        method="mwr",
    )

    assert mwr.portfolio_return == pytest.approx(-10.0, abs=1e-5)
    (up,) = mwr.benchmarks
    # In and out the same day at one price: nothing gained, nothing left.
    assert up.benchmark_return == pytest.approx(0.0, abs=1e-5)


@pytest.mark.asyncio
async def test_performance_endpoint_switches_method(
    client: AsyncClient,
    auth_headers: dict,
    session: AsyncSession,
    test_user: User,
    test_workspace,
):
    await _dip_and_top_up(session, test_user, test_workspace)
    endpoint = "/api/assets/performance"

    default = (await client.get(endpoint, params={"period": "3m"}, headers=auth_headers)).json()
    assert default["method"] == "twr"
    assert default["money_weighted"] is None

    response = await client.get(
        endpoint, params={"period": "3m", "method": "mwr"}, headers=auth_headers
    )
    assert response.status_code == 200
    data = response.json()
    assert data["method"] == "mwr"
    assert data["portfolio_return"] > 60
    assert len(data["money_weighted"]["values"]) == len(data["points"])

    one_month = await client.get(endpoint, params={"period": "1m"}, headers=auth_headers)
    assert one_month.status_code == 200

    invalid = await client.get(endpoint, params={"method": "irr"}, headers=auth_headers)
    assert invalid.status_code == 422
