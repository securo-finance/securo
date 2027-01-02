from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Optional

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.asset import Asset
from app.models.bank_connection import BankConnection
from app.models.asset_group import AssetGroup
from app.models.asset_transaction import AssetTransaction
from app.models.asset_value import AssetValue
from app.models.fx_rate import FxRate
from app.models.user import User
from app.models.workspace import Workspace
from app.core.app_clock import app_today
from app.providers.benchmark import (
    BenchmarkHistoryPoint,
    BenchmarkProviderError,
    BenchmarkRateLimitedError,
)
from app.schemas.asset import CustomBenchmarkCreate
from app.schemas.asset import AssetCreate
from app.services.custom_benchmark_service import create_custom_benchmark
from app.services.asset_service import create_asset
from app.providers.market_price import MarketPriceProvider, MarketSymbolMatch, MarketSymbolQuote
from app.services.portfolio_performance_service import (
    _benchmark_index_returns,
    _benchmark_lookback_start,
    _blended_benchmark_returns,
    _cash_flows,
    _fill_aligned_series,
    _holding_contribution,
    get_portfolio_performance,
    get_portfolio_performance_multi,
    period_start,
    _unit_price_falls,
    snapshot_balance_flows,
    snapshot_ledger_flows,
    snapshot_position_flows,
    time_weighted_returns,
)


def test_benchmark_lookback_never_underflows_date_min():
    assert _benchmark_lookback_start(date.min) == date.min
    assert _benchmark_lookback_start(date(2026, 1, 8)) == date(2026, 1, 1)


class FakeHistoryProvider:
    def __init__(self, points: list[BenchmarkHistoryPoint]) -> None:
        self.points = points
        self.calls = 0

    async def history(self, provider_name, symbol, start_date, end_date):
        self.calls += 1
        return self.points


class MultiHistoryProvider:
    def __init__(self, points: dict[str, list[BenchmarkHistoryPoint]]) -> None:
        self.points = points
        self.calls: list[str] = []

    async def history(self, provider_name, symbol, start_date, end_date):
        self.calls.append(symbol)
        return self.points[symbol]


def test_max_period_does_not_fabricate_a_fixed_start():
    with pytest.raises(KeyError):
        period_start("max", date(2026, 12, 13))


def test_total_loss_has_no_linked_contribution():
    start = date(2026, 1, 1)
    end = date(2026, 1, 2)
    assert (
        _holding_contribution(
            [(start, 100.0), (end, 0.0)],
            [(start, 0.0), (end, -100.0)],
            [(start, 100.0), (end, 0.0)],
            [(start, 0.0), (end, -100.0)],
            start,
            start,
            {},
            {},
        )
        is None
    )


def test_contribution_weights_opening_capital():
    start = date(2026, 1, 1)
    end = date(2026, 1, 2)
    contribution = _holding_contribution(
        [(start, 200.0), (end, 310.0)],
        [(start, 0.0), (end, 10 / 3)],
        [(start, 100.0), (end, 110.0)],
        [(start, 0.0), (end, 10.0)],
        start,
        start,
        {end: 100.0},
        {},
    )
    assert contribution == pytest.approx(10 / 3)


@pytest.mark.parametrize("fee", [0.0, 10.0])
@pytest.mark.parametrize("first_value", [1200.0, 900.0])
def test_first_day_gap_between_value_and_cost_is_contributed(first_value, fee):
    days = [date(2026, 1, 1), date(2026, 3, 1), date(2026, 4, 1)]
    bought = {days[1]: 1000.0 + fee}
    fees = {days[1]: fee}
    kept = [(day, 1000.0) for day in days]
    added = [(days[0], 0.0), (days[1], first_value), (days[2], first_value)]
    total = [(day, a + b) for (day, a), (_, b) in zip(kept, added)]
    returns = time_weighted_returns(total, bought, {}, fees=fees)

    def contribution(values, cash, holding_fees):
        return _holding_contribution(
            total,
            returns,
            values,
            time_weighted_returns(values, cash, {}, fees=holding_fees),
            days[0],
            days[0],
            {},
            {},
            portfolio_contributions=bought,
            portfolio_fees=fees,
            holding_contributions=cash,
            holding_fees=holding_fees,
        )

    assert contribution(kept, {}, {}) == pytest.approx(0.0)
    assert contribution(added, bought, fees) == pytest.approx(returns[-1][1])


def test_time_weighted_return_neutralizes_contributions_and_withdrawals():
    start = date(2026, 1, 1)
    values = [
        (start, 100.0),
        (start + timedelta(days=1), 150.0),
        (start + timedelta(days=2), 100.0),
        (start + timedelta(days=3), 110.0),
    ]
    flows = {
        start + timedelta(days=1): 50.0,
        start + timedelta(days=2): -50.0,
    }
    returns = time_weighted_returns(values, flows)
    assert [value for _, value in returns] == pytest.approx([0.0, 0.0, 0.0, 10.0])


def test_time_weighted_return_counts_fees_as_negative_performance():
    start = date(2026, 1, 1)
    returns = time_weighted_returns(
        [(start, 100.0), (start + timedelta(days=1), 200.0)],
        {start + timedelta(days=1): 101.0},
        fees={start + timedelta(days=1): 1.0},
    )
    assert returns[-1][1] == pytest.approx((200 / 201 - 1) * 100)


def test_time_weighted_return_ignores_when_money_was_added():
    """10% on a small stake, then 10% on a large one: 21% either way."""
    start = date(2026, 1, 1)
    returns = time_weighted_returns(
        [
            (start, 100.0),
            (start + timedelta(days=1), 110.0),
            (start + timedelta(days=2), 10_110.0),
            (start + timedelta(days=3), 11_121.0),
        ],
        {start + timedelta(days=2): 10_000.0},
    )
    assert [value for _, value in returns] == pytest.approx([0.0, 10.0, 10.0, 21.0])


def test_time_weighted_return_keeps_a_buy_at_the_days_price_out_of_that_days_move():
    """+10% on 100, a 1000 buy at the new price, then +10%: 21%, not 11%."""
    start = date(2026, 1, 1)
    shares = 100 + 1000 / 1.1
    returns = time_weighted_returns(
        [
            (start, 100.0),
            (start + timedelta(days=1), shares * 1.1),
            (start + timedelta(days=2), shares * 1.21),
        ],
        {start + timedelta(days=1): 1000.0},
    )
    assert [value for _, value in returns] == pytest.approx([0.0, 10.0, 21.0])


def test_time_weighted_return_exposes_money_bought_at_the_previous_price():
    """A purchase only the next snapshot shows was made before that move."""
    start = date(2026, 1, 1)
    returns = time_weighted_returns(
        [(start, 100.0), (start + timedelta(days=1), 1210.0)],
        {},
        opening={start + timedelta(days=1): 1000.0},
    )
    assert returns[-1][1] == pytest.approx(10.0)


def test_time_weighted_return_starts_from_zero_and_survives_full_liquidation():
    start = date(2026, 1, 1)
    values = [
        (start, 0.0),
        (start + timedelta(days=1), 100.0),
        (start + timedelta(days=2), 110.0),
        (start + timedelta(days=3), 0.0),
        (start + timedelta(days=4), 200.0),
        (start + timedelta(days=5), 220.0),
    ]
    flows = {
        start + timedelta(days=1): 100.0,
        start + timedelta(days=3): -110.0,
        start + timedelta(days=4): 200.0,
    }
    assert time_weighted_returns(values, flows)[-1][1] == pytest.approx(21.0)


def test_benchmark_is_the_index_change_since_the_start():
    start = date(2026, 1, 1)
    middle = start + timedelta(days=5)
    end = start + timedelta(days=10)
    returns = _benchmark_index_returns(
        [(start - timedelta(days=2), 90.0), (start, 100.0), (middle, 200.0), (end, 220.0)],
        start,
        end,
        {start + timedelta(days=3)},
    )
    assert [value for _, value in returns] == pytest.approx([0.0, 0.0, 100.0, 120.0])


def test_alignment_fills_forward_across_weekends():
    friday = date(2026, 1, 2)
    saturday = friday + timedelta(days=1)
    sunday = friday + timedelta(days=2)
    monday = friday + timedelta(days=3)
    points = _fill_aligned_series(
        [(friday, 0.0), (monday, 10.0)],
        [(friday, 0.0), (saturday, 1.0), (sunday, 2.0), (monday, 3.0)],
        friday,
        monday,
    )
    assert [(point.date, point.portfolio, point.benchmark) for point in points] == [
        (friday, 0.0, 0.0),
        (saturday, 0.0, 1.0),
        (sunday, 0.0, 2.0),
        (monday, 10.0, 3.0),
    ]


@pytest.mark.asyncio
async def test_transaction_cash_flows_include_fees_and_historical_fx(
    session: AsyncSession, test_user: User, test_workspace, monkeypatch
):
    start = date(2026, 1, 1)
    transaction_date = start + timedelta(days=1)
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Foreign holding",
        type="investment",
        currency="EUR",
        valuation_method="market_price",
    )
    session.add(asset)
    await session.flush()
    session.add(
        AssetTransaction(
            asset_id=asset.id,
            workspace_id=test_workspace.id,
            kind="buy",
            quantity=Decimal("10"),
            price=Decimal("10"),
            fee=Decimal("1"),
            date=transaction_date,
        )
    )
    await session.commit()

    async def fake_convert(session, amount, from_currency, to_currency, target_date, **kwargs):
        assert (from_currency, to_currency, target_date) == (
            "EUR",
            "USD",
            transaction_date,
        )
        return amount * Decimal("2"), Decimal("2")

    monkeypatch.setattr("app.services.portfolio_performance_service.convert", fake_convert)
    flows = await _cash_flows(
        session,
        [asset],
        [],
        "USD",
        start,
        start + timedelta(days=2),
    )
    # A market-priced buy is recorded at its own price, split from its fee.
    [trade] = flows.trades[transaction_date]
    assert trade.asset_key == str(asset.id)
    assert trade.mark == pytest.approx(0.0)
    assert trade.amount == pytest.approx(200.0)
    assert trade.fee == pytest.approx(2.0)
    assert flows.contributions == {}
    assert flows.fees == {}
    assert flows.withdrawals == {}
    assert flows.opening == {}
    assert flows.dates == {transaction_date}


@pytest.mark.asyncio
async def test_performance_compares_manual_asset_with_benchmark(
    session: AsyncSession, test_user: User, test_workspace
):
    end = date.today()
    start = end - timedelta(days=30)
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Manual fund",
        type="fund",
        currency="BRL",
        valuation_method="manual",
        purchase_date=start,
        purchase_price=Decimal("100"),
    )
    session.add(asset)
    await session.flush()
    session.add_all(
        [
            AssetValue(
                asset_id=asset.id,
                workspace_id=test_workspace.id,
                amount=Decimal("100"),
                date=start,
                source="manual",
            ),
            AssetValue(
                asset_id=asset.id,
                workspace_id=test_workspace.id,
                amount=Decimal("110"),
                date=end,
                source="manual",
            ),
        ]
    )
    await session.commit()

    provider = FakeHistoryProvider(
        [BenchmarkHistoryPoint(start, 200.0), BenchmarkHistoryPoint(end, 210.0)]
    )
    result = await get_portfolio_performance(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        "yahoo",
        "^TEST",
        "3m",
        end_date=end,
        provider=provider,  # type: ignore[arg-type]
    )
    assert result.portfolio_return == pytest.approx(10.0)
    assert result.benchmark_return == pytest.approx(5.0)
    assert result.excess_return == pytest.approx(5.0)
    assert result.points[0].portfolio == result.points[0].benchmark == 0.0


@pytest.mark.asyncio
async def test_a_split_is_not_a_loss_when_the_price_drops_with_it(
    session: AsyncSession, test_user: User, test_workspace
):
    """10 shares at 100 become 100 shares at 10: the holding is worth the same."""
    end = date.today()
    start = end - timedelta(days=30)
    split_on = start + timedelta(days=10)
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Split stock",
        type="stock",
        currency="BRL",
        valuation_method="market_price",
    )
    session.add(asset)
    await session.flush()
    session.add_all(
        [
            AssetTransaction(
                asset_id=asset.id,
                workspace_id=test_workspace.id,
                kind="buy",
                quantity=Decimal("10"),
                price=Decimal("100"),
                date=start,
            ),
            AssetTransaction(
                asset_id=asset.id,
                workspace_id=test_workspace.id,
                kind="split",
                quantity=Decimal("0"),
                price=Decimal("0"),
                old_units=1,
                new_units=10,
                date=split_on,
            ),
        ]
    )
    # Stored prices are never adjusted for a split: 100 before it, 10 after.
    for when, price in (
        (start, "100"),
        (split_on - timedelta(days=1), "100"),
        (split_on + timedelta(days=1), "10"),
        (end, "10"),
    ):
        session.add(
            AssetValue(
                asset_id=asset.id,
                workspace_id=test_workspace.id,
                amount=Decimal("1000"),
                price=Decimal(price),
                date=when,
                source="market",
            )
        )
    await session.commit()

    provider = FakeHistoryProvider(
        [BenchmarkHistoryPoint(start, 200.0), BenchmarkHistoryPoint(end, 200.0)]
    )
    result = await get_portfolio_performance(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        "yahoo",
        "^TEST",
        "3m",
        end_date=end,
        provider=provider,  # type: ignore[arg-type]
    )
    assert result.portfolio_return == pytest.approx(0.0, abs=1e-6)
    assert all(point.portfolio == pytest.approx(0.0, abs=1e-6) for point in result.points)


async def _flat_brl_fund(session: AsyncSession, user: User, workspace, start: date, end: date):
    asset = Asset(
        id=uuid.uuid4(),
        user_id=user.id,
        workspace_id=workspace.id,
        name="Manual fund",
        type="fund",
        currency="BRL",
        valuation_method="manual",
    )
    session.add(asset)
    await session.flush()
    session.add_all(
        AssetValue(
            asset_id=asset.id,
            workspace_id=workspace.id,
            amount=Decimal("100"),
            date=when,
            source="manual",
        )
        for when in (start, end)
    )


@pytest.mark.asyncio
async def test_benchmark_in_another_currency_is_converted_at_each_days_rate(
    session: AsyncSession, test_user: User, test_workspace
):
    """A USD index up 10% while the dollar rose 10% against the real: +21% in BRL."""
    end = date.today()
    start = end - timedelta(days=30)
    await _flat_brl_fund(session, test_user, test_workspace, start, end)
    session.add_all(
        FxRate(base_currency="USD", quote_currency="BRL", date=when, rate=rate, source="test")
        for when, rate in ((start - timedelta(days=3), Decimal("5")), (end, Decimal("5.5")))
    )
    await session.commit()

    provider = FakeHistoryProvider(
        [BenchmarkHistoryPoint(start, 200.0, "USD"), BenchmarkHistoryPoint(end, 220.0, "USD")]
    )
    result = await get_portfolio_performance(
        session, test_workspace.id, test_user.id, "BRL", "yahoo", "^GSPC", "3m",
        end_date=end, provider=provider,  # type: ignore[arg-type]
    )
    assert result.benchmark_return == pytest.approx(21.0)


@pytest.mark.asyncio
async def test_benchmark_converts_at_the_comparison_dates_rate_after_its_last_close(
    session: AsyncSession, test_user: User, test_workspace
):
    """A flat USD index whose last close is Friday, compared on Monday after the
    dollar rose 10%: the benchmark gains the 10% a USD holding would show."""
    end = date.today()
    start = end - timedelta(days=30)
    await _flat_brl_fund(session, test_user, test_workspace, start, end)
    session.add_all(
        FxRate(base_currency="USD", quote_currency="BRL", date=when, rate=rate, source="test")
        for when, rate in ((start - timedelta(days=3), Decimal("5")), (end, Decimal("5.5")))
    )
    await session.commit()

    provider = FakeHistoryProvider(
        [
            BenchmarkHistoryPoint(start, 200.0, "USD"),
            BenchmarkHistoryPoint(end - timedelta(days=3), 200.0, "USD"),
        ]
    )
    result = await get_portfolio_performance(
        session, test_workspace.id, test_user.id, "BRL", "yahoo", "^GSPC", "3m",
        end_date=end, provider=provider,  # type: ignore[arg-type]
    )
    assert result.benchmark_return == pytest.approx(10.0)


@pytest.mark.asyncio
async def test_benchmark_converts_on_dates_only_another_benchmark_adds(
    session: AsyncSession, test_user: User, test_workspace
):
    """A BRL portfolio valued on Monday and Friday, a flat USD index closing on
    those days and a BRL index closing daily. The dollar rises 10% on
    Wednesday: the USD index reads +10% from Wednesday on, not 0% until a
    later portfolio date picks up the move."""
    monday, wednesday, friday = date(2026, 6, 22), date(2026, 6, 24), date(2026, 6, 26)
    start = friday - timedelta(days=90)
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Manual fund",
        type="fund",
        currency="BRL",
        valuation_method="manual",
    )
    session.add(asset)
    await session.flush()
    session.add_all(
        AssetValue(
            asset_id=asset.id,
            workspace_id=test_workspace.id,
            amount=Decimal("100"),
            date=when,
            source="manual",
        )
        for when in (start, monday, friday)
    )
    session.add_all(
        FxRate(
            base_currency="USD",
            quote_currency="BRL",
            date=start + timedelta(days=offset),
            rate=Decimal("5.5") if start + timedelta(days=offset) >= wednesday else Decimal("5"),
            source="test",
        )
        for offset in range(-10, 91)
    )
    await session.commit()

    provider = MultiHistoryProvider(
        {
            "^USD": [
                BenchmarkHistoryPoint(when, 100.0, "USD") for when in (start, monday, friday)
            ],
            "^BRL": [
                BenchmarkHistoryPoint(start + timedelta(days=offset), 100.0, "BRL")
                for offset in range(91)
            ],
        }
    )
    result = await get_portfolio_performance_multi(
        session, test_workspace.id, test_user.id, "BRL",
        [("yahoo", "^USD"), ("yahoo", "^BRL")], "3m",
        end_date=friday, provider=provider,  # type: ignore[arg-type]
    )
    by_date = {point.date: point.benchmarks for point in result.points}
    assert by_date[monday]["yahoo:^USD"] == pytest.approx(0.0)
    assert by_date[wednesday]["yahoo:^USD"] == pytest.approx(10.0)
    assert by_date[friday]["yahoo:^USD"] == pytest.approx(10.0)
    assert result.benchmarks[0].benchmark_return == pytest.approx(10.0)
    assert result.portfolio_return == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_benchmark_without_a_stored_rate_reports_it_instead_of_mixing_currencies(
    session: AsyncSession, test_user: User, test_workspace
):
    end = date.today()
    start = end - timedelta(days=30)
    await _flat_brl_fund(session, test_user, test_workspace, start, end)
    await session.commit()

    provider = FakeHistoryProvider(
        [BenchmarkHistoryPoint(start, 200.0, "USD"), BenchmarkHistoryPoint(end, 220.0, "USD")]
    )
    result = await get_portfolio_performance(
        session, test_workspace.id, test_user.id, "BRL", "yahoo", "^GSPC", "3m",
        end_date=end, provider=provider,  # type: ignore[arg-type]
    )
    assert result.benchmark_return is None
    assert result.benchmarks[0].source_error == "no_fx_rate"
    assert result.portfolio_return == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_later_manual_asset_is_a_contribution_not_performance(
    session: AsyncSession, test_user: User, test_workspace
):
    end = date.today()
    start = end - timedelta(days=30)
    later = start + timedelta(days=10)
    first = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="First",
        type="fund",
        currency="BRL",
        valuation_method="manual",
        purchase_date=start,
        purchase_price=Decimal("100"),
    )
    second = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Second",
        type="fund",
        currency="BRL",
        valuation_method="manual",
        purchase_date=later,
        purchase_price=Decimal("50"),
    )
    session.add_all([first, second])
    await session.flush()
    session.add_all(
        [
            AssetValue(
                asset_id=first.id,
                workspace_id=test_workspace.id,
                amount=Decimal("100"),
                date=start,
                source="manual",
            ),
            AssetValue(
                asset_id=first.id,
                workspace_id=test_workspace.id,
                amount=Decimal("100"),
                date=end,
                source="manual",
            ),
            AssetValue(
                asset_id=second.id,
                workspace_id=test_workspace.id,
                amount=Decimal("50"),
                date=later,
                source="manual",
            ),
            AssetValue(
                asset_id=second.id,
                workspace_id=test_workspace.id,
                amount=Decimal("50"),
                date=end,
                source="manual",
            ),
        ]
    )
    await session.commit()
    provider = FakeHistoryProvider(
        [BenchmarkHistoryPoint(start, 100.0), BenchmarkHistoryPoint(end, 100.0)]
    )
    result = await get_portfolio_performance(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        "yahoo",
        "^FLAT",
        "3m",
        end_date=end,
        provider=provider,  # type: ignore[arg-type]
    )
    assert result.portfolio_return == pytest.approx(0.0)
    assert result.benchmark_return == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_risk_starts_when_the_scope_has_an_observed_valuation(
    session: AsyncSession, test_user: User, test_workspace
):
    end = date.today()
    start = end - timedelta(days=30)
    observed = end - timedelta(days=10)
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Pending valuation",
        type="fund",
        currency="BRL",
        valuation_method="manual",
        purchase_date=start,
        purchase_price=Decimal("100"),
    )
    session.add(asset)
    await session.flush()
    session.add_all(
        [
            AssetValue(
                asset_id=asset.id,
                workspace_id=test_workspace.id,
                amount=Decimal("100"),
                date=observed,
                source="manual",
            ),
            AssetValue(
                asset_id=asset.id,
                workspace_id=test_workspace.id,
                amount=Decimal("110"),
                date=end,
                source="manual",
            ),
        ]
    )
    await session.commit()

    result = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        [],
        "3m",
        end_date=end,
        include_holdings=True,
    )

    assert result.start_date == start
    assert result.valuation_start_date == observed
    assert result.holdings[0].start_date >= observed
    assert result.risk is not None
    assert result.risk.start_date == observed
    assert result.risk.observations == 1

    longer = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        [],
        "1y",
        end_date=end,
    )
    # The requested period cannot manufacture history the portfolio does not
    # have. Longer periods keep the same observable risk window.
    assert longer.risk is not None
    assert longer.risk.start_date == observed
    assert longer.risk.observations == 1


@pytest.mark.asyncio
async def test_risk_uses_the_same_full_window_for_portfolio_and_benchmark(
    session: AsyncSession, test_user: User, test_workspace
):
    end = date(2026, 6, 30)
    start = end - timedelta(days=90)
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Daily-priced fund",
        type="fund",
        currency="BRL",
        valuation_method="manual",
        purchase_date=start,
        purchase_price=Decimal("1000"),
    )
    session.add(asset)
    await session.flush()
    values = [
        Decimal("1000") + Decimal(min((start + timedelta(days=index)).weekday(), 4) % 3)
        for index in range(91)
    ]
    session.add_all(
        AssetValue(
            asset_id=asset.id,
            workspace_id=test_workspace.id,
            amount=value,
            date=start + timedelta(days=index),
            source="manual",
        )
        for index, value in enumerate(values)
    )
    await session.commit()
    benchmark = MultiHistoryProvider(
        {
            "^BENCH": [
                BenchmarkHistoryPoint(
                    start + timedelta(days=index),
                    100.0 + index * 0.1 + 2 * (index % 4),
                )
                for index in range(91)
            ]
        }
    )

    result = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        [("yahoo", "^BENCH")],
        "1y",
        end_date=end,
        provider=benchmark,
    )

    assert result.risk is not None
    assert result.risk.start_date == start
    assert result.risk.observations == 64
    assert result.risk.sharpe is not None
    assert result.risk.sortino is not None
    # Ninety days are not a year: no annualized return, so no Calmar either.
    assert result.risk.annualized_return is None
    assert result.risk.calmar is None
    metric = result.benchmarks[0]
    assert metric.risk is not None
    assert metric.risk.start_date == result.risk.start_date
    assert metric.risk.observations == result.risk.observations


@pytest.mark.asyncio
async def test_risk_uses_the_same_weekday_observations_for_a_sparse_benchmark(
    session: AsyncSession, test_user: User, test_workspace
):
    start = date(2026, 6, 1)  # Monday
    end = date(2026, 6, 8)  # Monday
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Daily-priced fund",
        type="fund",
        currency="BRL",
        valuation_method="manual",
        purchase_date=start,
        purchase_price=Decimal("1000"),
    )
    session.add(asset)
    await session.flush()
    session.add_all(
        AssetValue(
            asset_id=asset.id,
            workspace_id=test_workspace.id,
            amount=Decimal("1000")
            + Decimal(min((start + timedelta(days=index)).weekday(), 4) % 3),
            date=start + timedelta(days=index),
            source="manual",
        )
        for index in range(8)
    )
    await session.commit()
    benchmark = MultiHistoryProvider(
        {
            "^SPARSE": [
                BenchmarkHistoryPoint(start, 100.0),
                BenchmarkHistoryPoint(end, 110.0),
            ]
        }
    )

    result = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        [("yahoo", "^SPARSE")],
        "3m",
        end_date=end,
        provider=benchmark,
    )

    assert result.risk is not None
    assert result.risk.start_date == start
    # Monday through Friday, then the following Monday: five returns. The
    # Saturday and Sunday flat snapshots are not observations.
    assert result.risk.observations == 5
    metric = result.benchmarks[0]
    assert metric.risk is not None
    assert metric.risk.start_date == result.risk.start_date
    assert metric.risk.observations == result.risk.observations


@pytest.mark.asyncio
async def test_risk_keeps_a_changed_weekend_observation(
    session: AsyncSession, test_user: User, test_workspace
):
    start = date(2026, 6, 5)  # Friday
    end = date(2026, 6, 8)  # Monday
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Weekend-priced fund",
        type="crypto",
        currency="BRL",
        valuation_method="manual",
        purchase_date=start,
        purchase_price=Decimal("1000"),
    )
    session.add(asset)
    await session.flush()
    session.add_all(
        AssetValue(
            asset_id=asset.id,
            workspace_id=test_workspace.id,
            amount=amount,
            date=start + timedelta(days=index),
            source="manual",
        )
        for index, amount in enumerate(
            (Decimal("1000"), Decimal("1010"), Decimal("1005"), Decimal("1015"))
        )
    )
    await session.commit()
    benchmark = MultiHistoryProvider(
        {
            "^SPARSE": [
                BenchmarkHistoryPoint(start, 100.0),
                BenchmarkHistoryPoint(end, 110.0),
            ]
        }
    )

    result = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        [("yahoo", "^SPARSE")],
        "3m",
        end_date=end,
        provider=benchmark,
    )

    assert result.risk is not None
    assert result.risk.observations == 3
    metric = result.benchmarks[0]
    assert metric.risk is not None
    assert metric.risk.observations == result.risk.observations


@pytest.mark.asyncio
async def test_portfolio_risk_keeps_the_requested_window_end(
    session: AsyncSession, test_user: User, test_workspace
):
    start = date(2025, 6, 7)  # Saturday
    end = date(2026, 6, 7)  # Sunday
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Daily-priced fund",
        type="fund",
        currency="BRL",
        valuation_method="manual",
        purchase_date=start,
        purchase_price=Decimal("1000"),
    )
    session.add(asset)
    await session.flush()
    session.add_all(
        AssetValue(
            asset_id=asset.id,
            workspace_id=test_workspace.id,
            amount=Decimal("1000")
            + Decimal(
                sum(
                    1
                    for offset in range(index + 1)
                    if (start + timedelta(days=offset)).weekday() < 5
                )
            ),
            date=start + timedelta(days=index),
            source="manual",
        )
        for index in range((end - start).days + 1)
    )
    await session.commit()
    benchmark = MultiHistoryProvider(
        {
            "^BENCH": [
                BenchmarkHistoryPoint(start, 100.0),
                BenchmarkHistoryPoint(end, 110.0),
            ]
        }
    )

    result = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        [("yahoo", "^BENCH")],
        "1y",
        end_date=end,
        provider=benchmark,
    )

    assert result.risk is not None
    assert result.risk.start_date == start
    # The final Sunday is unchanged and not an observation. The requested
    # window still ends on Sunday, so the one-year boundary is reached.
    assert result.risk.annualized_return is not None
    assert result.benchmarks[0].risk is not None
    assert result.benchmarks[0].risk.annualized_return is not None


@pytest.mark.asyncio
async def test_sparse_benchmark_uses_the_portfolio_risk_calendar(
    session: AsyncSession, test_user: User, test_workspace
):
    end = date(2026, 6, 30)
    start = end - timedelta(days=90)
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Daily-priced fund",
        type="fund",
        currency="BRL",
        valuation_method="manual",
        purchase_date=start,
        purchase_price=Decimal("1000"),
    )
    session.add(asset)
    await session.flush()
    session.add_all(
        AssetValue(
            asset_id=asset.id,
            workspace_id=test_workspace.id,
            amount=Decimal("1000")
            + Decimal(min((start + timedelta(days=index)).weekday(), 4) % 4),
            date=start + timedelta(days=index),
            source="manual",
        )
        for index in range(91)
    )
    await session.commit()
    benchmark = MultiHistoryProvider(
        {
            "^SPARSE": [
                BenchmarkHistoryPoint(start, 100.0),
                BenchmarkHistoryPoint(start + timedelta(days=30), 110.0),
                BenchmarkHistoryPoint(end, 105.0),
            ]
        }
    )

    result = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        [("yahoo", "^SPARSE")],
        "1y",
        end_date=end,
        provider=benchmark,
    )

    assert result.risk is not None
    assert result.risk.observations == 64
    metric = result.benchmarks[0]
    assert metric.risk is not None
    assert metric.risk.start_date == start
    # The two intermediate closes are carried to the portfolio's observation
    # dates, so volatility and ratios describe the same intervals.
    assert metric.risk.observations == result.risk.observations
    assert metric.risk.annualized_volatility is not None


@pytest.mark.asyncio
async def test_a_benchmark_whose_last_close_is_yesterday_keeps_its_1y_annualized_return(
    session: AsyncSession, test_user: User, test_workspace
):
    # The portfolio is valued every day up to the window end; the index's last
    # close is the day before (a weekend, or today's session still open). Both
    # measure the same year, so both get an annualized return and a Calmar.
    end = date(2026, 12, 1)
    start = end - timedelta(days=365)
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Daily-priced fund",
        type="fund",
        currency="BRL",
        valuation_method="manual",
        purchase_date=start,
        purchase_price=Decimal("1000"),
    )
    session.add(asset)
    await session.flush()
    session.add_all(
        AssetValue(
            asset_id=asset.id,
            workspace_id=test_workspace.id,
            amount=Decimal("1000") + Decimal(index) / 4 - Decimal(index % 5),
            date=start + timedelta(days=index),
            source="manual",
        )
        for index in range(366)
    )
    await session.commit()
    benchmark = MultiHistoryProvider(
        {
            "^BVSP": [
                BenchmarkHistoryPoint(
                    start + timedelta(days=index),
                    100.0 + index * 0.025 - (index % 7) * 0.3,
                )
                for index in range(365)
            ]
        }
    )

    result = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        [("yahoo", "^BVSP")],
        "1y",
        end_date=end,
        provider=benchmark,
    )

    assert result.risk is not None
    assert result.risk.start_date == start
    assert result.risk.annualized_return is not None
    assert result.risk.calmar is not None
    metric = result.benchmarks[0]
    assert metric.risk is not None
    assert metric.risk.start_date == start
    assert metric.risk.annualized_return is not None
    assert metric.risk.calmar is not None


@pytest.mark.asyncio
async def test_sparse_synced_history_jumps_to_time_weighted_return(
    session: AsyncSession, test_user: User, test_workspace
):
    sync_date = date.today()
    start = sync_date - timedelta(days=30)
    later = sync_date - timedelta(days=15)
    metadata = {"type": "FIXED_INCOME", "status": "ACTIVE"}
    first = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="First synced deposit",
        type="investment",
        currency="BRL",
        valuation_method="manual",
        source="pluggy",
        external_metadata=metadata,
        purchase_date=start,
        purchase_price=Decimal("100"),
    )
    second = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Later synced deposit",
        type="investment",
        currency="BRL",
        valuation_method="manual",
        source="pluggy",
        external_metadata=metadata,
        purchase_date=later,
        purchase_price=Decimal("100"),
    )
    session.add_all([first, second])
    await session.flush()
    session.add_all(
        [
            AssetValue(
                asset_id=first.id,
                workspace_id=test_workspace.id,
                amount=Decimal("100"),
                gross_amount=Decimal("100"),
                date=start,
                source="sync",
            ),
            AssetValue(
                asset_id=second.id,
                workspace_id=test_workspace.id,
                amount=Decimal("100"),
                gross_amount=Decimal("100"),
                date=later,
                source="sync",
            ),
            AssetValue(
                asset_id=first.id,
                workspace_id=test_workspace.id,
                amount=Decimal("107.75"),
                gross_amount=Decimal("110"),
                date=sync_date,
                source="sync",
            ),
            AssetValue(
                asset_id=second.id,
                workspace_id=test_workspace.id,
                amount=Decimal("103.875"),
                gross_amount=Decimal("105"),
                date=sync_date,
                source="sync",
            ),
        ]
    )
    await session.commit()

    provider = FakeHistoryProvider(
        [
            BenchmarkHistoryPoint(start, 100.0),
            BenchmarkHistoryPoint(later, 105.0),
            BenchmarkHistoryPoint(sync_date, 110.0),
        ]
    )
    result = await get_portfolio_performance(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        "yahoo",
        "^TEST",
        "3m",
        end_date=sync_date,
        provider=provider,  # type: ignore[arg-type]
    )
    assert result.portfolio_return == pytest.approx(7.5)
    # The index itself: 100 -> 110.
    assert result.benchmark_return == pytest.approx(10.0)
    assert next(point for point in result.points if point.date == later).portfolio == 0.0
    assert result.points[-1].portfolio == pytest.approx(7.5)
    # A sparse sync has one real valuation after the historical seed. The
    # performance return can use that jump, but risk cannot invent a path from
    # the flat display points before it.
    assert result.risk is None
    assert result.benchmarks[0].risk is None


@pytest.mark.asyncio
async def test_synced_fixed_income_rebalance_is_not_performance(
    session: AsyncSession, test_user: User, test_workspace
):
    end = date.today()
    start = end - timedelta(days=30)
    rebalance = start + timedelta(days=10)
    metadata = {"type": "FIXED_INCOME", "status": "ACTIVE"}
    original = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Original fixed income",
        type="investment",
        currency="BRL",
        valuation_method="manual",
        source="pluggy",
        external_metadata=metadata,
        purchase_date=start,
        purchase_price=Decimal("7116.87"),
    )
    replacements = [
        Asset(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            name=f"Replacement {index}",
            type="investment",
            currency="BRL",
            valuation_method="manual",
            source="pluggy",
            external_metadata=metadata,
            purchase_date=rebalance,
            purchase_price=amount,
        )
        for index, amount in enumerate((Decimal("3009.32"), Decimal("540.92")), start=1)
    ]
    session.add_all([original, *replacements])
    await session.flush()
    session.add_all(
        [
            AssetValue(
                asset_id=original.id,
                workspace_id=test_workspace.id,
                amount=Decimal("7116.87"),
                date=start,
                source="pluggy",
            ),
            AssetValue(
                asset_id=original.id,
                workspace_id=test_workspace.id,
                amount=Decimal("2116.96"),
                date=rebalance,
                source="pluggy",
            ),
            AssetValue(
                asset_id=replacements[0].id,
                workspace_id=test_workspace.id,
                amount=Decimal("3009.32"),
                date=rebalance,
                source="pluggy",
            ),
            AssetValue(
                asset_id=replacements[1].id,
                workspace_id=test_workspace.id,
                amount=Decimal("540.92"),
                date=rebalance,
                source="pluggy",
            ),
        ]
    )
    await session.commit()

    provider = FakeHistoryProvider(
        [BenchmarkHistoryPoint(start, 100.0), BenchmarkHistoryPoint(end, 100.0)]
    )
    result = await get_portfolio_performance(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        "yahoo",
        "^FLAT",
        "3m",
        end_date=end,
        provider=provider,  # type: ignore[arg-type]
    )
    assert result.portfolio_return == pytest.approx(0.0)
    assert result.benchmark_return == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_synced_bond_price_falls_before_it_had_unit_prices_are_not_redemptions(
    session: AsyncSession, test_user: User, test_workspace
):
    """#2668: a Treasury bond bought once and never sold. Its older synced
    values carry no unit price; the newer ones do, and show ten units. The
    falls among the older values are the bond's price moving, so the return
    is the one from the first value to the last."""
    end = date.today()
    start = end - timedelta(days=60)
    bond = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Tesouro RendA+ 2065",
        type="investment",
        currency="BRL",
        valuation_method="manual",
        source="pluggy",
        external_metadata={"type": "FIXED_INCOME", "status": "ACTIVE"},
        purchase_date=start,
        purchase_price=Decimal("1000"),
    )
    session.add(bond)
    await session.flush()
    history = [
        # (days after the purchase, balance, unit price)
        (0, "1000.00", None),
        (10, "950.00", None),
        (20, "1000.00", None),
        (30, "940.00", None),
        (40, "1020.00", None),
        (45, "1050.00", "105.00"),
        (50, "1030.00", "103.00"),
        (60, "1108.30", "110.83"),
    ]
    session.add_all(
        AssetValue(
            asset_id=bond.id,
            workspace_id=test_workspace.id,
            amount=Decimal(amount),
            price=Decimal(price) if price else None,
            date=start + timedelta(days=days),
            source="sync",
        )
        for days, amount, price in history
    )
    await session.commit()

    provider = FakeHistoryProvider(
        [BenchmarkHistoryPoint(start, 100.0), BenchmarkHistoryPoint(end, 100.0)]
    )
    result = await get_portfolio_performance(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        "yahoo",
        "^FLAT",
        "3m",
        end_date=end,
        provider=provider,  # type: ignore[arg-type]
    )
    assert result.portfolio_return == pytest.approx(10.83)


@pytest.mark.asyncio
async def test_a_small_dip_does_not_turn_a_cdb_s_old_redemption_into_a_loss(
    session: AsyncSession, test_user: User, test_workspace
):
    """200 redeemed from a CDB before its unit price was kept, then a single
    0.03% dip of that price: still a redemption, so it returned 838 / 800."""
    end = date.today()
    start = end - timedelta(days=60)
    cdb = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="CDB",
        type="investment",
        currency="BRL",
        valuation_method="manual",
        source="pluggy",
        external_metadata={"type": "FIXED_INCOME", "status": "ACTIVE"},
        purchase_date=start,
        purchase_price=Decimal("1000"),
    )
    session.add(cdb)
    await session.flush()
    session.add_all(
        AssetValue(
            asset_id=cdb.id,
            workspace_id=test_workspace.id,
            amount=Decimal(amount),
            price=Decimal(price) if price else None,
            date=start + timedelta(days=days),
            source="sync",
        )
        for days, amount, price in [
            (0, "1000.00", None),
            (10, "800.00", None),
            (40, "820.00", "102.5"),
            (50, "819.75", "102.46875"),
            (60, "838.00", "104.75"),
        ]
    )
    await session.commit()

    result = await get_portfolio_performance(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        "yahoo",
        "^FLAT",
        "3m",
        end_date=end,
        provider=FakeHistoryProvider(  # type: ignore[arg-type]
            [BenchmarkHistoryPoint(start, 100.0), BenchmarkHistoryPoint(end, 100.0)]
        ),
    )
    assert result.portfolio_return == pytest.approx(4.75)


@pytest.mark.asyncio
async def test_synced_equity_decline_remains_negative_performance(
    session: AsyncSession, test_user: User, test_workspace
):
    end = date.today()
    start = end - timedelta(days=30)
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Synced equity",
        type="investment",
        currency="BRL",
        valuation_method="manual",
        source="pluggy",
        external_metadata={"type": "EQUITY", "status": "ACTIVE"},
        purchase_date=start,
        purchase_price=Decimal("100"),
    )
    session.add(asset)
    await session.flush()
    session.add_all(
        [
            AssetValue(
                asset_id=asset.id,
                workspace_id=test_workspace.id,
                amount=Decimal("100"),
                date=start,
                source="pluggy",
            ),
            AssetValue(
                asset_id=asset.id,
                workspace_id=test_workspace.id,
                amount=Decimal("90"),
                date=end,
                source="pluggy",
            ),
        ]
    )
    await session.commit()

    provider = FakeHistoryProvider(
        [BenchmarkHistoryPoint(start, 100.0), BenchmarkHistoryPoint(end, 100.0)]
    )
    result = await get_portfolio_performance(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        "yahoo",
        "^FLAT",
        "3m",
        end_date=end,
        provider=provider,  # type: ignore[arg-type]
    )
    assert result.portfolio_return == pytest.approx(-10.0)


def test_snapshot_flows_price_share_count_changes_as_contributions():
    start = date(2026, 9, 28)
    flows = snapshot_position_flows(
        [
            (start, 589.69, 30.0),
            # 40 more shares bought while the price moved 19.66 -> 19.02.
            (start + timedelta(days=1), 1331.40, 70.0),
            (start + timedelta(days=2), 1345.16, 70.0),
        ]
    )
    assert flows == [(start + timedelta(days=1), pytest.approx(40 * 1331.40 / 70))]


def test_snapshot_flows_ignore_splits():
    start = date(2026, 9, 1)
    flows = snapshot_position_flows(
        [(start, 1000.0, 10.0), (start + timedelta(days=1), 1010.0, 20.0)]
    )
    assert flows == []


def balance_flows(points):
    """The flows of a holding classified by its own snapshots' unit prices."""
    prices = [Decimal(str(value / qty)) for _, value, qty in points if qty]
    return snapshot_balance_flows(points, marked_to_market=_unit_price_falls(prices))


@pytest.mark.parametrize(
    "prices, falls",
    [
        ([], False),
        ([100.0], False),
        ([100.0, 101.0, 102.0], False),
        # A CDB's dip: 0.03%.
        ([102.5, 102.469, 104.75], False),
        ([100.0, 99.6], False),
        ([100.0, 99.4], True),
        # Exactly 0.5%.
        ([100.002, 99.50199], True),
        # No step reaches 0.5%, the decline does.
        ([100.0, 99.8, 99.6, 99.4], True),
        # Measured from the highest price, not from the first.
        ([100.0, 105.0, 104.0], True),
        # Splits, one each way: the highest price starts over.
        ([100.0, 50.0, 50.1], False),
        ([100.0, 1000.0, 1001.0], False),
        ([100.0, 50.0, 49.5], True),
    ],
)
def test_unit_price_falls_only_as_far_as_a_market_price_does(prices, falls):
    assert _unit_price_falls([Decimal(str(price)) for price in prices]) is falls


def test_balance_flows_take_a_decrease_as_a_redemption_without_any_share_count():
    """A holding that never reports a share count is a balance: it only
    falls when money leaves."""
    start = date(2026, 9, 1)
    flows = balance_flows(
        [
            (start, 1000.0, None),
            (start + timedelta(days=1), 950.0, None),
            (start + timedelta(days=2), 1000.0, None),
        ]
    )
    assert flows == [(start + timedelta(days=1), pytest.approx(-50.0))]


def test_balance_flows_read_a_fall_as_a_price_move_on_a_holding_marked_to_market():
    """#2668: snapshots stored before the unit price was kept, on a holding
    whose later snapshots show its unit price falling. The fall and the
    recovery are the price; the purchase date's placeholder counts like any
    other."""
    start = date(2026, 9, 1)
    flows = balance_flows(
        [
            (start, 1000.0, None),
            (start + timedelta(days=1), 950.0, None),
            (start + timedelta(days=2), 1000.0, None),
            # The last value without a count is above the first one with it.
            (start + timedelta(days=3), 990.0, 10.0),
            (start + timedelta(days=4), 970.0, 10.0),
        ]
    )
    assert flows == []


def test_balance_flows_keep_the_redemption_where_the_unit_price_only_grows():
    """A CDB reported in units: its unit price never falls, so a lower
    balance before the unit price was kept is still money leaving."""
    start = date(2026, 9, 1)
    flows = balance_flows(
        [
            (start, 5000.0, None),
            (start + timedelta(days=1), 4000.0, None),
            (start + timedelta(days=2), 4002.0, 4.0),
            (start + timedelta(days=3), 4004.0, 4.0),
            # Stored to 6 decimals: the same price, not a fall.
            (start + timedelta(days=4), 4003.99, 4.0),
        ]
    )
    assert flows == [(start + timedelta(days=1), pytest.approx(-1000.0))]


def test_balance_flows_still_see_a_large_decrease_as_a_redemption():
    """Further than a price moves between two snapshots: money left, also on
    a holding marked to market."""
    start = date(2026, 9, 1)
    flows = balance_flows(
        [
            (start, 7116.87, None),
            (start + timedelta(days=1), 2116.96, None),
            (start + timedelta(days=2), 2120.00, 20.0),
            (start + timedelta(days=3), 2080.00, 20.0),
        ]
    )
    assert flows == [(start + timedelta(days=1), pytest.approx(2116.96 - 7116.87))]


def test_balance_flows_follow_the_share_count_where_both_snapshots_have_one():
    start = date(2026, 9, 1)
    flows = balance_flows(
        [
            (start, 1000.0, 10.0),
            # Same units, lower price: no money moved.
            (start + timedelta(days=1), 900.0, 10.0),
            # Half the units redeemed at 95 each.
            (start + timedelta(days=2), 475.0, 5.0),
        ]
    )
    assert flows == [(start + timedelta(days=2), pytest.approx(-475.0))]


def test_snapshot_flows_never_infer_a_purchase_from_value_alone():
    start = date(2026, 9, 28)
    flows = snapshot_position_flows(
        [(start, 25303.44, None), (start + timedelta(days=1), 34240.29, None)]
    )
    assert flows == []


def test_ledger_flows_land_on_the_first_snapshot_that_reflects_them():
    """AUPO11: the 09-28 buy is not in that day's snapshot, only in 09-29's."""
    flows = snapshot_ledger_flows(
        [
            (date(2026, 9, 2), Decimal("228"), Decimal("25009.32")),  # before any snapshot
            (date(2026, 9, 28), Decimal("81"), Decimal("8973.18")),
            (date(2026, 9, 30), Decimal("1"), Decimal("111")),  # no snapshot reflects it yet
        ],
        [
            (date(2026, 9, 25), 25303.44, None),
            (date(2026, 9, 28), 25303.44, None),
            (date(2026, 9, 29), 34240.29, None),
            (date(2026, 9, 30), 34240.29, None),
        ],
    )
    assert flows == [
        (date(2026, 9, 2), Decimal("25009.32"), date(2026, 9, 2)),
        (date(2026, 9, 29), Decimal("8973.18"), date(2026, 9, 28)),
    ]


def test_ledger_flows_use_a_same_day_snapshot_that_already_reflects_the_trade():
    """NU CDB: the 09-02 snapshot already shows that day's redemption."""
    flows = snapshot_ledger_flows(
        [
            (date(2026, 7, 1), Decimal("1000000"), Decimal("10000")),
            (date(2026, 9, 2), Decimal("-761481.61895785"), Decimal("-7795.63")),
        ],
        [
            (date(2026, 8, 3), 10121.52, None),
            (date(2026, 9, 1), 10232.16, None),
            (date(2026, 9, 2), 2441.82, None),
            (date(2026, 9, 3), 2443.08, None),
        ],
    )
    assert flows == [
        (date(2026, 7, 1), Decimal("10000"), date(2026, 7, 1)),
        (date(2026, 9, 2), Decimal("-7795.63"), date(2026, 9, 2)),
    ]


def test_ledger_flows_prefer_the_stored_share_count():
    flows = snapshot_ledger_flows(
        [
            (date(2026, 9, 1), Decimal("10"), Decimal("1000")),
            (date(2026, 9, 28), Decimal("5"), Decimal("500")),
        ],
        [
            (date(2026, 9, 1), 1000.0, 10.0),
            (date(2026, 9, 28), 1500.0, 10.0),
            (date(2026, 9, 29), 1500.0, 15.0),
        ],
    )
    assert flows[-1] == (date(2026, 9, 29), Decimal("500"), date(2026, 9, 28))


def test_ledger_flows_wait_past_a_snapshot_that_still_shows_the_old_count():
    """A provider can take more than a day to show a buy (settlement)."""
    flows = snapshot_ledger_flows(
        [
            (date(2026, 9, 1), Decimal("10"), Decimal("1000")),
            (date(2026, 9, 28), Decimal("5"), Decimal("500")),
        ],
        [
            (date(2026, 9, 1), 1000.0, 10.0),
            (date(2026, 9, 28), 1000.0, 10.0),
            (date(2026, 9, 29), 1000.0, 10.0),
            (date(2026, 9, 30), 1500.0, 15.0),
        ],
    )
    assert flows[-1] == (date(2026, 9, 30), Decimal("500"), date(2026, 9, 28))


def test_ledger_flows_count_a_same_day_round_trip_on_its_own_day():
    """Selling 10 at 110 and buying 10 back at 100 leaves the count at 10, so
    no snapshot can show it; the 100 taken out belongs to that day."""
    day = date(2026, 9, 10)
    flows = snapshot_ledger_flows(
        [
            (date(2026, 9, 1), Decimal("10"), Decimal("1000")),
            (day, Decimal("-10"), Decimal("-1100")),
            (day, Decimal("10"), Decimal("1000")),
        ],
        [
            (date(2026, 9, 1), 1000.0, 10.0),
            (day, 1000.0, 10.0),
            (date(2026, 9, 11), 1000.0, 10.0),
        ],
    )
    assert flows[-1] == (day, Decimal("-100"), day)


def test_ledger_flows_match_each_trade_when_two_are_in_flight():
    """Buys on consecutive days, each shown the next day: a snapshot that shows
    the first buy but not yet the second takes only the first."""
    flows = snapshot_ledger_flows(
        [
            (date(2026, 9, 1), Decimal("100"), Decimal("1000")),
            (date(2026, 9, 10), Decimal("10"), Decimal("100")),
            (date(2026, 9, 11), Decimal("10"), Decimal("100")),
        ],
        [
            (date(2026, 9, 1), 1000.0, 100.0),
            (date(2026, 9, 10), 1000.0, 100.0),
            (date(2026, 9, 11), 1100.0, 110.0),
            (date(2026, 9, 12), 1200.0, 120.0),
        ],
    )
    assert flows[1:] == [
        (date(2026, 9, 11), Decimal("100"), date(2026, 9, 10)),
        (date(2026, 9, 12), Decimal("100"), date(2026, 9, 11)),
    ]


def test_ledger_flows_count_shares_at_the_trade_price_only_on_the_trade_date():
    """Without a stored count, a later snapshot's value at the trade's price
    says more about the price since than about the shares: the trade lands
    on the next snapshot instead of waiting for the price to come back."""
    flows = snapshot_ledger_flows(
        [
            (date(2026, 9, 1), Decimal("100"), Decimal("1000")),
            (date(2026, 9, 10), Decimal("3"), Decimal("30")),
        ],
        [
            (date(2026, 9, 1), 1000.0, None),
            (date(2026, 9, 10), 1009.4, None),  # 103 units at 9.80
            (date(2026, 9, 11), 1009.4, None),
            (date(2026, 9, 24), 1019.7, None),  # 103 units at 9.90
        ],
    )
    assert flows[-1] == (date(2026, 9, 11), Decimal("30"), date(2026, 9, 10))


@pytest.mark.parametrize("quantity", [Decimal("105"), Decimal("-90")])
def test_ledger_flows_without_a_count_wait_for_the_value_to_show_the_trade(quantity):
    """A Friday trade a provider shows on Monday, synced daily with no share
    count: the weekend snapshots still hold the old value, so the cash waits
    for the snapshot whose value moved by it."""
    price = Decimal("110.78")
    friday = date(2026, 9, 25)
    snapshots = [
        (
            date(2026, 9, 21) + timedelta(days=offset),
            float((300 + (quantity if offset >= 7 else 0)) * price),
            None,
        )
        for offset in range(11)
    ]
    flows = snapshot_ledger_flows(
        [
            (date(2026, 9, 2), Decimal("300"), Decimal("300") * price),
            (friday, quantity, quantity * price),
        ],
        snapshots,
    )
    assert flows[-1] == (date(2026, 9, 28), quantity * price, friday)


def test_ledger_flows_wait_for_both_legs_of_a_round_trip_a_lagging_provider_shows():
    """Bought on day 10 and sold on day 12 at a provider three days behind: the
    day 12 count still equals the state after both trades, but the snapshots
    after it show the buy first, so neither lands on day 12."""
    start = date(2026, 9, 1)
    trades = [(0, Decimal("500000")), (10, Decimal("155000")), (12, Decimal("-155000"))]
    unit = Decimal("0.01007794")
    snapshots: list[tuple[date, float, Optional[float]]] = []
    for offset in range(5, 21):
        shown = sum(quantity for day, quantity in trades if day <= offset - 3)
        snapshots.append((start + timedelta(days=offset), float(shown * unit), float(shown)))
    flows = snapshot_ledger_flows(
        [(start + timedelta(days=day), quantity, quantity * unit) for day, quantity in trades],
        snapshots,
    )
    assert flows[1:] == [
        (date(2026, 9, 14), Decimal("155000") * unit, date(2026, 9, 11)),
        (date(2026, 9, 16), Decimal("-155000") * unit, date(2026, 9, 13)),
    ]


def test_ledger_flows_leave_out_a_buy_the_share_counts_do_not_show_yet():
    """Snapshots through the period's end still hold 10 units: the bought
    shares are not in the valuation, so their cash is not counted either."""
    flows = snapshot_ledger_flows(
        [
            (date(2026, 9, 1), Decimal("10"), Decimal("1000")),
            (date(2026, 9, 28), Decimal("5"), Decimal("500")),
        ],
        [
            (date(2026, 9, 1), 1000.0, 10.0),
            (date(2026, 9, 28), 1000.0, 10.0),
            (date(2026, 9, 29), 1000.0, 10.0),
        ],
    )
    assert flows == [(date(2026, 9, 1), Decimal("1000"), date(2026, 9, 1))]


def test_ledger_flows_without_a_count_do_not_take_a_trade_on_a_half_move():
    """A buy of 1000 against a value up 500 is as far off as no trade at all:
    it waits for the snapshot that moved by its cash."""
    flows = snapshot_ledger_flows(
        [
            (date(2026, 9, 1), Decimal("10"), Decimal("1000")),
            (date(2026, 9, 10), Decimal("10"), Decimal("1000")),
        ],
        [
            (date(2026, 9, 9), 1000.0, None),
            (date(2026, 9, 10), 1000.0, None),
            (date(2026, 9, 11), 1500.0, None),
            (date(2026, 9, 12), 3000.0, None),
        ],
    )
    assert flows[-1] == (date(2026, 9, 12), Decimal("1000"), date(2026, 9, 10))


def test_ledger_flows_never_drop_a_trade_a_later_one_offsets():
    """A buy the provider never shows, sold the next day: both flows count."""
    flows = snapshot_ledger_flows(
        [
            (date(2026, 9, 1), Decimal("10"), Decimal("1000")),
            (date(2026, 9, 2), Decimal("5"), Decimal("500")),
            (date(2026, 9, 3), Decimal("-5"), Decimal("-550")),
        ],
        [
            (date(2026, 9, 1), 1000.0, 10.0),
            (date(2026, 9, 2), 1000.0, 10.0),
            (date(2026, 9, 3), 1000.0, 10.0),
            (date(2026, 9, 4), 1000.0, 10.0),
        ],
    )
    assert sum(flow for _, flow, _ in flows) == Decimal("950")


def test_ledger_flows_survive_a_day_whose_trades_net_to_no_cash():
    """Buying 10 at 10 and selling 5 at 20 on one day moves shares but no cash."""
    day = date(2026, 9, 10)
    flows = snapshot_ledger_flows(
        [(day, Decimal("10"), Decimal("100")), (day, Decimal("-5"), Decimal("-100"))],
        [
            (date(2026, 9, 1), 500.0, None),
            (day, 600.0, None),
            (date(2026, 9, 11), 600.0, None),
        ],
    )
    assert flows == [(date(2026, 9, 11), Decimal("0"), day)]


@pytest.mark.asyncio
async def test_performance_ends_on_the_workspace_today(
    session: AsyncSession, test_user: User, test_workspace, monkeypatch
):
    """Sync dates snapshots in the workspace's time zone, which can run a day
    ahead of the server's clock."""
    workspace_today = date.today() + timedelta(days=1)
    monkeypatch.setattr(
        "app.services.portfolio_performance_service.app_today", lambda: workspace_today
    )
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Savings",
        type="investment",
        currency="BRL",
        valuation_method="manual",
    )
    session.add(asset)
    await session.flush()
    session.add_all(
        [
            AssetValue(
                asset_id=asset.id,
                workspace_id=test_workspace.id,
                amount=Decimal(amount),
                date=when,
                source="manual",
            )
            for when, amount in (
                (workspace_today - timedelta(days=10), "100"),
                (workspace_today, "110"),
            )
        ]
    )
    await session.commit()

    result = await get_portfolio_performance_multi(
        session, test_workspace.id, test_user.id, "BRL", [], "3m"
    )

    assert result.end_date == workspace_today
    assert result.portfolio_return == pytest.approx(10.0)


@pytest.mark.asyncio
async def test_synced_position_top_up_is_a_contribution_not_performance(
    session: AsyncSession, test_user: User, test_workspace
):
    end = date.today()
    start = end - timedelta(days=10)
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Synced ETF",
        type="investment",
        currency="USD",
        valuation_method="manual",
        source="broker",
    )
    session.add(asset)
    await session.flush()
    # 10 shares at 100 -> 102, then 10 more shares bought, then 105.
    snapshots = [
        (start, Decimal("1000"), Decimal("100")),
        (start + timedelta(days=5), Decimal("1020"), Decimal("102")),
        (start + timedelta(days=6), Decimal("2040"), Decimal("102")),
        (end, Decimal("2100"), Decimal("105")),
    ]
    session.add_all(
        AssetValue(
            asset_id=asset.id,
            workspace_id=test_workspace.id,
            amount=amount,
            price=price,
            date=point_date,
            source="sync",
        )
        for point_date, amount, price in snapshots
    )
    await session.commit()

    provider = FakeHistoryProvider(
        [BenchmarkHistoryPoint(start, 100.0), BenchmarkHistoryPoint(end, 100.0)]
    )
    result = await get_portfolio_performance(
        session,
        test_workspace.id,
        test_user.id,
        "USD",
        "yahoo",
        "^FLAT",
        "3m",
        end_date=end,
        provider=provider,  # type: ignore[arg-type]
    )
    # The price went 100 -> 105: +5% however many shares were added on the
    # way, not the +110% a raw valuation comparison would show.
    assert result.portfolio_return == pytest.approx(5.0, abs=1e-5)


@pytest.mark.asyncio
async def test_synced_ledger_counts_purchases_exactly(
    session: AsyncSession, test_user: User, test_workspace
):
    """AUPO11: bought 228 before Securo's first snapshot and 81 more on 09-28,
    which the provider snapshot first shows on 09-29."""
    end = date(2026, 10, 2)
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="AUPO11",
        type="investment",
        currency="BRL",
        valuation_method="manual",
        source="pluggy",
        external_metadata={"type": "EQUITY"},
    )
    session.add(asset)
    await session.flush()
    session.add_all(
        AssetValue(
            asset_id=asset.id,
            workspace_id=test_workspace.id,
            amount=Decimal(amount),
            date=point_date,
            source="sync",
        )
        for point_date, amount in [
            (date(2026, 9, 25), "25303.44"),
            (date(2026, 9, 28), "25303.44"),
            (date(2026, 9, 29), "34240.29"),
            (date(2026, 10, 2), "34336.08"),
        ]
    )
    session.add_all(
        AssetTransaction(
            asset_id=asset.id,
            workspace_id=test_workspace.id,
            kind="buy",
            quantity=Decimal(quantity),
            price=Decimal(price),
            fee=Decimal(fee),
            date=trade_date,
            source="pluggy",
        )
        for trade_date, quantity, price, fee in [
            (date(2026, 9, 2), "228", "109.69", "4.50"),
            (date(2026, 9, 28), "81", "110.78", "0"),
        ]
    )
    await session.commit()

    result = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        [],
        "3m",
        end_date=end,
        include_holdings=True,
    )
    # The period opens at zero the day before the first buy; each interval
    # compounds net of the money added, the first buy's commission included.
    assert result.start_date == date(2026, 9, 1)
    assert result.valuation_start_date == date(2026, 9, 25)
    growth = (
        25009.32
        / (25009.32 + 4.50)
        * 25303.44
        / 25009.32
        * 34240.29
        / (25303.44 + 8973.18)
        * 34336.08
        / 34240.29
    )
    assert result.portfolio_return == pytest.approx((growth - 1) * 100, abs=1e-5)
    by_date = {point.date: point.portfolio for point in result.points}
    # No dip on the trade date: the cash is booked when the value shows it.
    assert by_date[date(2026, 9, 28)] == pytest.approx(by_date[date(2026, 9, 25)])
    holding = next(item for item in result.holdings if item.asset_id == asset.id)
    assert holding.start_date == date(2026, 9, 25)
    assert holding.coverage_reason == "valuation_history"
    assert holding.period_return_pct == pytest.approx(0.173471, abs=1e-6)
    assert holding.contribution_pct == pytest.approx(1.333319, abs=1e-6)
    assert holding.weight_start_pct == pytest.approx(100.0)


@pytest.mark.asyncio
async def test_observed_boundary_keeps_holdings_present_at_the_requested_start(
    session: AsyncSession, test_user: User, test_workspace
):
    end = date(2026, 10, 2)
    older = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Older holding",
        type="fund",
        currency="BRL",
        valuation_method="manual",
        purchase_date=date(2025, 12, 31),
        purchase_price=Decimal("100"),
    )
    newer = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Newer holding",
        type="fund",
        currency="BRL",
        valuation_method="manual",
        purchase_date=date(2026, 9, 25),
        purchase_price=Decimal("100"),
    )
    session.add_all([older, newer])
    await session.flush()
    session.add_all(
        [
            AssetValue(
                asset_id=older.id,
                workspace_id=test_workspace.id,
                amount=Decimal("100"),
                date=date(2025, 12, 31),
                source="manual",
            ),
            AssetValue(
                asset_id=older.id,
                workspace_id=test_workspace.id,
                amount=Decimal("110"),
                date=end,
                source="manual",
            ),
            AssetValue(
                asset_id=newer.id,
                workspace_id=test_workspace.id,
                amount=Decimal("100"),
                date=date(2026, 9, 25),
                source="manual",
            ),
            AssetValue(
                asset_id=newer.id,
                workspace_id=test_workspace.id,
                amount=Decimal("105"),
                date=end,
                source="manual",
            ),
        ]
    )
    await session.commit()

    result = await get_portfolio_performance_multi(
        session, test_workspace.id, test_user.id, "BRL", [], "ytd", end_date=end
    )

    assert result.start_date == date(2026, 1, 1)
    assert result.valuation_start_date == date(2026, 1, 1)


@pytest.mark.asyncio
async def test_holdings_report_return_and_linked_contribution(
    session: AsyncSession, test_user: User, test_workspace
):
    end = date.today()
    start = end - timedelta(days=30)
    first = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="First",
        type="fund",
        currency="BRL",
        valuation_method="manual",
        purchase_date=start,
        purchase_price=Decimal("100"),
    )
    second = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Second",
        type="fund",
        currency="BRL",
        valuation_method="manual",
        purchase_date=start,
        purchase_price=Decimal("100"),
    )
    session.add_all([first, second])
    await session.flush()
    for asset, final_value in ((first, "120"), (second, "110")):
        session.add_all(
            [
                AssetValue(
                    asset_id=asset.id,
                    workspace_id=test_workspace.id,
                    amount=Decimal("100"),
                    date=start,
                    source="manual",
                ),
                AssetValue(
                    asset_id=asset.id,
                    workspace_id=test_workspace.id,
                    amount=Decimal(final_value),
                    date=end,
                    source="manual",
                ),
            ]
        )
    await session.commit()

    result = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        [],
        "3m",
        end_date=end,
        include_holdings=True,
    )

    by_name = {item.name: item for item in result.holdings}
    assert by_name["First"].period_return_pct == pytest.approx(20.0)
    assert by_name["Second"].period_return_pct == pytest.approx(10.0)
    assert by_name["First"].weight_start_pct == pytest.approx(50.0)
    assert by_name["Second"].weight_start_pct == pytest.approx(50.0)
    assert by_name["First"].weight_end_pct == pytest.approx(120 / 230 * 100)
    assert by_name["Second"].weight_end_pct == pytest.approx(110 / 230 * 100)
    assert by_name["First"].contribution_pct == pytest.approx(10.0, abs=1e-6)
    assert by_name["Second"].contribution_pct == pytest.approx(5.0, abs=1e-6)


@pytest.mark.asyncio
async def test_holding_added_midperiod_reports_since_added(
    session: AsyncSession, test_user: User, test_workspace
):
    end = date.today()
    start = end - timedelta(days=30)
    mid = end - timedelta(days=15)
    existing = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Existing",
        type="fund",
        currency="BRL",
        valuation_method="manual",
        purchase_date=start,
        purchase_price=Decimal("100"),
    )
    added = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Added later",
        type="fund",
        currency="BRL",
        valuation_method="manual",
        purchase_date=mid,
        purchase_price=Decimal("100"),
    )
    session.add_all([existing, added])
    await session.flush()
    session.add_all(
        [
            AssetValue(
                asset_id=existing.id,
                workspace_id=test_workspace.id,
                amount=Decimal("100"),
                date=start,
                source="manual",
            ),
            AssetValue(
                asset_id=existing.id,
                workspace_id=test_workspace.id,
                amount=Decimal("110"),
                date=mid,
                source="manual",
            ),
            AssetValue(
                asset_id=existing.id,
                workspace_id=test_workspace.id,
                amount=Decimal("121"),
                date=end,
                source="manual",
            ),
            AssetValue(
                asset_id=added.id,
                workspace_id=test_workspace.id,
                amount=Decimal("100"),
                date=mid,
                source="manual",
            ),
            AssetValue(
                asset_id=added.id,
                workspace_id=test_workspace.id,
                amount=Decimal("120"),
                date=end,
                source="manual",
            ),
        ]
    )
    await session.commit()

    result = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        [],
        "3m",
        end_date=end,
        include_holdings=True,
    )

    by_name = {item.name: item for item in result.holdings}
    assert by_name["Added later"].start_date == mid
    assert by_name["Added later"].period_return_pct == pytest.approx(20.0)
    assert by_name["Added later"].weight_start_pct == pytest.approx(100 / 210 * 100)
    assert by_name["Added later"].weight_end_pct == pytest.approx(120 / 241 * 100)
    assert by_name["Added later"].contribution_pct == pytest.approx(10.003362, abs=1e-6)
    assert sum(item.contribution_pct or 0.0 for item in by_name.values()) == pytest.approx(
        result.portfolio_return, abs=1e-5
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first_value", "expected"), [("1200", 20.0), ("900", -10.0)]
)
async def test_manual_holding_worth_other_than_its_cost_on_day_one_contributes(
    session: AsyncSession, test_user: User, test_workspace, first_value, expected
):
    start, bought, end = date(2026, 1, 1), date(2026, 3, 1), date(2026, 4, 30)
    kept, added = (
        Asset(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            name=name,
            type="investment",
            currency="BRL",
            valuation_method="manual",
        )
        for name in ("Kept", "Added")
    )
    session.add_all([kept, added])
    await session.flush()
    session.add(
        AssetTransaction(
            asset_id=added.id,
            workspace_id=test_workspace.id,
            kind="buy",
            quantity=Decimal("10"),
            price=Decimal("100"),
            date=bought,
            source="manual",
        )
    )
    session.add_all(
        AssetValue(
            asset_id=asset.id,
            workspace_id=test_workspace.id,
            amount=Decimal(amount),
            date=day,
            source="manual",
        )
        for asset, amount, day in (
            (kept, "1000", start),
            (kept, "1000", end),
            (added, first_value, bought),
            (added, first_value, end),
        )
    )
    await session.commit()

    result = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        [],
        "max",
        end_date=end,
        include_holdings=True,
    )

    by_name = {item.name: item for item in result.holdings}
    assert result.portfolio_return == pytest.approx(expected)
    assert by_name["Kept"].contribution_pct == pytest.approx(0.0)
    assert by_name["Added"].contribution_pct == pytest.approx(expected)


@pytest.mark.asyncio
async def test_holding_coverage_keeps_starts_missing_from_portfolio_dates(
    session: AsyncSession, test_user: User, test_workspace
):
    january, february, march, april = (
        date(2026, 1, 1),
        date(2026, 2, 1),
        date(2026, 3, 1),
        date(2026, 4, 1),
    )
    holdings = [
        Asset(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            name=name,
            type="investment",
            currency="BRL",
            valuation_method="manual",
            source="pluggy",
            purchase_date=january,
            purchase_price=Decimal("100"),
            external_metadata={"type": "FIXED_INCOME"},
        )
        for name in ("First CDB", "Second CDB")
    ]
    session.add_all(holdings)
    await session.flush()
    first, second = holdings
    session.add_all(
        [
            AssetValue(
                asset_id=first.id,
                workspace_id=test_workspace.id,
                amount=Decimal("100"),
                date=january,
                source="sync",
            ),
            AssetValue(
                asset_id=first.id,
                workspace_id=test_workspace.id,
                amount=Decimal("110"),
                date=february,
                source="sync",
            ),
            AssetValue(
                asset_id=first.id,
                workspace_id=test_workspace.id,
                amount=Decimal("130"),
                date=april,
                source="sync",
            ),
            AssetValue(
                asset_id=second.id,
                workspace_id=test_workspace.id,
                amount=Decimal("100"),
                date=january,
                source="sync",
            ),
            AssetValue(
                asset_id=second.id,
                workspace_id=test_workspace.id,
                amount=Decimal("115"),
                date=march,
                source="sync",
            ),
            AssetValue(
                asset_id=second.id,
                workspace_id=test_workspace.id,
                amount=Decimal("125"),
                date=april,
                source="sync",
            ),
        ]
    )
    await session.commit()

    result = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        [],
        "max",
        end_date=april,
        include_holdings=True,
    )

    by_name = {item.name: item for item in result.holdings}
    assert by_name["First CDB"].start_date == february
    assert by_name["Second CDB"].start_date == march
    assert sum(
        item.contribution_pct or 0.0 for item in result.holdings
    ) == pytest.approx(result.portfolio_return, abs=1e-5)


@pytest.mark.asyncio
async def test_holding_contributions_use_buy_exposure_when_coverage_splits_period(
    session: AsyncSession, test_user: User, test_workspace
):
    """A purchase between snapshots cannot use a different exposure in attribution."""
    january, february, march, april = (
        date(2026, 1, 1),
        date(2026, 2, 1),
        date(2026, 3, 1),
        date(2026, 4, 1),
    )
    first_cdb, second_cdb = (
        Asset(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            name=name,
            type="investment",
            currency="BRL",
            valuation_method="manual",
            source="pluggy",
            purchase_date=january,
            purchase_price=Decimal("100"),
            external_metadata={"type": "FIXED_INCOME"},
        )
        for name in ("First CDB", "Second CDB")
    )
    stock = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Stock",
        type="stock",
        currency="BRL",
        valuation_method="manual",
        source="pluggy",
    )
    session.add_all([first_cdb, second_cdb, stock])
    await session.flush()
    session.add_all(
        [
            AssetValue(
                asset_id=first_cdb.id,
                workspace_id=test_workspace.id,
                amount=Decimal("100"),
                date=january,
                source="sync",
            ),
            AssetValue(
                asset_id=first_cdb.id,
                workspace_id=test_workspace.id,
                amount=Decimal("110"),
                date=february,
                source="sync",
            ),
            AssetValue(
                asset_id=first_cdb.id,
                workspace_id=test_workspace.id,
                amount=Decimal("130"),
                date=april,
                source="sync",
            ),
            AssetValue(
                asset_id=second_cdb.id,
                workspace_id=test_workspace.id,
                amount=Decimal("100"),
                date=january,
                source="sync",
            ),
            AssetValue(
                asset_id=second_cdb.id,
                workspace_id=test_workspace.id,
                amount=Decimal("115"),
                date=march,
                source="sync",
            ),
            AssetValue(
                asset_id=second_cdb.id,
                workspace_id=test_workspace.id,
                amount=Decimal("125"),
                date=april,
                source="sync",
            ),
            AssetTransaction(
                asset_id=stock.id,
                workspace_id=test_workspace.id,
                kind="buy",
                quantity=Decimal("1"),
                price=Decimal("100"),
                date=january,
                source="pluggy",
            ),
            AssetTransaction(
                asset_id=stock.id,
                workspace_id=test_workspace.id,
                kind="buy",
                quantity=Decimal("1"),
                price=Decimal("100"),
                date=date(2026, 2, 20),
                source="pluggy",
            ),
            AssetValue(
                asset_id=stock.id,
                workspace_id=test_workspace.id,
                amount=Decimal("240"),
                price=Decimal("120"),
                date=march,
                source="sync",
            ),
            AssetValue(
                asset_id=stock.id,
                workspace_id=test_workspace.id,
                amount=Decimal("260"),
                price=Decimal("130"),
                date=april,
                source="sync",
            ),
        ]
    )
    await session.commit()

    result = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        [],
        "max",
        start_date=january,
        end_date=april,
        include_holdings=True,
    )

    assert len(result.holdings) == 3
    assert result.portfolio_return == pytest.approx(29.796748, abs=1e-6)
    by_name = {item.name: item for item in result.holdings}
    assert by_name["First CDB"].contribution_pct == pytest.approx(8.413668, abs=1e-6)
    assert by_name["Second CDB"].contribution_pct == pytest.approx(6.256057, abs=1e-6)
    assert by_name["Stock"].contribution_pct == pytest.approx(15.127024, abs=1e-6)
    assert all(item.contribution_pct is not None for item in result.holdings)
    assert sum(
        item.contribution_pct or 0.0 for item in result.holdings
    ) == pytest.approx(result.portfolio_return, abs=1e-5)


@pytest.mark.asyncio
async def test_holding_without_price_history_does_not_flatten_the_others(
    session: AsyncSession, test_user: User, test_workspace
):
    """Issue #2506: one holding bought long ago whose only stored value is
    today's moves the observation boundary to today. The other holdings'
    daily prices before it are still the portfolio's path, not one straight
    line from the start to today."""
    start, end = date(2026, 1, 1), date(2026, 1, 11)

    def stock(ticker: str) -> Asset:
        return Asset(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            name=ticker,
            type="stock",
            currency="BRL",
            valuation_method="market_price",
            ticker=ticker,
        )

    rising, falling, new = stock("RISE3"), stock("FALL3"), stock("NEW3")
    session.add_all([rising, falling, new])
    await session.flush()
    rows: list[object] = []
    for asset, step in ((rising, Decimal("1")), (falling, Decimal("-0.5"))):
        rows.append(
            AssetTransaction(
                asset_id=asset.id,
                workspace_id=test_workspace.id,
                kind="buy",
                quantity=Decimal("10"),
                price=Decimal("100"),
                date=start,
            )
        )
        for offset in range((end - start).days + 1):
            price = Decimal("100") + step * offset
            rows.append(
                AssetValue(
                    asset_id=asset.id,
                    workspace_id=test_workspace.id,
                    amount=price * 10,
                    price=price,
                    date=start + timedelta(days=offset),
                    source="market",
                )
            )
    rows += [
        AssetTransaction(
            asset_id=new.id,
            workspace_id=test_workspace.id,
            kind="buy",
            quantity=Decimal("10"),
            price=Decimal("50"),
            date=start,
        ),
        AssetValue(
            asset_id=new.id,
            workspace_id=test_workspace.id,
            amount=Decimal("600"),
            price=Decimal("60"),
            date=end,
            source="market",
        ),
    ]
    session.add_all(rows)
    await session.commit()

    result = await get_portfolio_performance_multi(
        session, test_workspace.id, test_user.id, "BRL", [], "3m", end_date=end
    )

    # The holding without history still limits the observed window.
    assert result.valuation_start_date == end
    by_date = {point.date: point.portfolio for point in result.points}
    # Every day the other holdings were priced is on the chart: the book is
    # 2500 + 5 a day (the new holding at its cost until it is valued).
    for offset in range(1, (end - start).days):
        day = start + timedelta(days=offset)
        assert by_date[day] == pytest.approx(5 * offset / 2500 * 100, abs=1e-6)
    # The new holding's first value still counts, on the day it is observed.
    assert result.portfolio_return == pytest.approx(
        (2500 + 5 * 10 + 100) / 2500 * 100 - 100, abs=1e-6
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("priced_on_2nd", [100, 110])
async def test_restored_days_skip_a_synced_purchase_not_yet_in_its_snapshot(
    session: AsyncSession, test_user: User, test_workspace, priced_on_2nd: int
):
    """The days #2506 puts back on the chart before the observation boundary
    must not split a synced holding's purchase from the snapshot that first
    shows it: on those days the money already left but the book lacks it,
    and the return would read the purchase as a loss. That includes the
    purchase day itself, whose snapshot does not show it either: with the
    other holding already up on the 2nd, keeping that day read 8.37%."""
    ws = test_workspace.id

    def day(n: int) -> date:
        return date(2026, 1, n)

    priced = Asset(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=ws, name="A",
        type="stock", currency="BRL", valuation_method="market_price", ticker="AAA3",
    )
    synced = Asset(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=ws, name="B",
        type="investment", currency="BRL", valuation_method="manual",
        source="pluggy", external_metadata={"type": "EQUITY"},
    )
    late = Asset(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=ws, name="C",
        type="stock", currency="BRL", valuation_method="market_price", ticker="CCC3",
    )
    session.add_all([priced, synced, late])
    await session.flush()

    def buy(asset: Asset, on: date, source: Optional[str] = None) -> AssetTransaction:
        return AssetTransaction(
            asset_id=asset.id, workspace_id=ws, kind="buy", quantity=Decimal("1"),
            price=Decimal("100"), date=on, source=source,
        )

    def value(asset: Asset, on: date, amount: int, source: str) -> AssetValue:
        price = Decimal(amount) if source == "market" else None
        return AssetValue(
            asset_id=asset.id, workspace_id=ws, amount=Decimal(amount),
            price=price, date=on, source=source,
        )

    session.add_all(
        [buy(priced, day(1))]
        + [value(priced, day(n), p, "market") for n, p in ((1, 100), (2, priced_on_2nd), (3, 110), (4, 110))]
        # The second purchase only shows in the snapshot of the 4th.
        + [buy(synced, day(1), "pluggy"), buy(synced, day(2), "pluggy")]
        + [value(synced, day(1), 100, "sync"), value(synced, day(4), 220, "sync")]
        # Valued only on the last day: the boundary moves to the 4th.
        + [buy(late, day(1)), value(late, day(4), 100, "market")]
    )
    await session.commit()

    result = await get_portfolio_performance_multi(
        session, ws, test_user.id, "BRL", [], "3m", end_date=day(4)
    )

    assert result.valuation_start_date == day(4)
    # 300 opened, the synced purchase of 100 exposed from the 1st, and the
    # book ends at 430: 30 earned on 400.
    assert result.portfolio_return == pytest.approx(7.5, abs=1e-6)
    dates = {point.date for point in result.points}
    # From the purchase day to the day before its snapshot, nothing restored.
    assert day(2) not in dates and day(3) not in dates
    assert {day(1), day(4)} <= dates


def _day(day: int) -> date:
    return date(2026, 3, day)


_BUY = ("buy", "10", "20.00", _day(2))


@pytest.mark.parametrize(
    "trades, values, sell_price, expected",
    [
        # Reported gone with no sale trade: it leaves at its last value.
        pytest.param([_BUY], [(3, "200", "20"), (10, "220", "22")], None, 10.0, id="no-sale"),
        pytest.param([_BUY], [(3, "200", None), (10, "220", None)], None, 10.0, id="no-unit-price"),
        pytest.param(
            [_BUY], [(3, "200", "20", "200"), (10, "210", "21", "220")], None, 10.0, id="gross"
        ),
        # The trades sold almost all; the sale-day valuation still counts 10.
        pytest.param(
            [_BUY, ("sell", "9.99", "22.00", _day(10))],
            [(3, "200", "20"), (10, "220", "22")], None, 10.0, id="sliver",
        ),
        # A stored sale price does not pay the trades' sale out again.
        pytest.param(
            [_BUY, ("sell", "9.99", "22.00", _day(10))],
            [(3, "200", "20"), (10, "220", "22")], Decimal("220"), 10.0, id="sliver-sale-price",
        ),
        # Half sold; what is left leaves at the valuation that shows the sale.
        pytest.param(
            [_BUY, ("sell", "5", "22.00", _day(10))],
            [(3, "200", None), (10, "110", None)], None, 10.0, id="same-day-shows-sale",
        ),
        pytest.param(
            [_BUY, ("sell", "5", "22.00", _day(10))],
            [(3, "200", None), (10, "120", None)], None, 15.0, id="same-day-rest-at-120",
        ),
        pytest.param(
            [_BUY, ("sell", "5", "22.00", _day(5))],
            [(3, "200", None), (10, "120", None)], None, 15.0, id="later-rest-at-120",
        ),
        pytest.param(
            [_BUY, ("sell", "5", "22.00", _day(5))],
            [(3, "200", "20", "200"), (8, "105", "21", "110")], None, 10.0, id="gross-rest",
        ),
        # Half sold, but the last valuation still counts all 10 shares: the
        # 5 left leave at its price per share.
        pytest.param(
            [_BUY, ("sell", "5", "22.00", _day(5))],
            [(3, "200", "20"), (8, "220", "22")], None, 10.0, id="valuation-behind-sale",
        ),
        pytest.param(
            [_BUY, ("sell", "5", "20.00", _day(5))],
            [(3, "200", "20"), (8, "240", "24")], None, 10.0, id="behind-sale-newer-price",
        ),
    ],
)
@pytest.mark.asyncio
async def test_a_holding_reported_gone_leaves_with_what_its_trades_still_hold(
    session: AsyncSession, test_user: User, test_workspace, trades, values, sell_price, expected
):
    """A synced holding with trades, sold on Mar 10 by a withdrawal rather
    than (only) a sale trade: Mar 2 to Mar 20 returns the expected percent."""
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="ABCD3",
        type="investment",
        currency="BRL",
        valuation_method="manual",
        source="pluggy",
        external_metadata={"type": "EQUITY", "status": "TOTAL_WITHDRAWAL"},
        sell_date=_day(10),
        sell_price=sell_price,
    )
    session.add(asset)
    await session.flush()
    session.add_all(
        AssetTransaction(
            asset_id=asset.id,
            workspace_id=test_workspace.id,
            kind=kind,
            quantity=Decimal(quantity),
            price=Decimal(price),
            date=trade_date,
            source="pluggy",
        )
        for kind, quantity, price, trade_date in trades
    )
    session.add_all(
        AssetValue(
            asset_id=asset.id,
            workspace_id=test_workspace.id,
            amount=Decimal(value[1]),
            price=Decimal(value[2]) if value[2] else None,
            gross_amount=Decimal(value[3]) if len(value) > 3 else None,
            date=_day(value[0]),
            source="sync",
        )
        for value in values
    )
    await session.commit()

    result = await get_portfolio_performance_multi(
        session, test_workspace.id, test_user.id, "BRL", [], "3m", end_date=_day(20)
    )
    assert result.portfolio_return == pytest.approx(expected)


@pytest.mark.asyncio
async def test_placeholder_after_partial_redemption_is_not_a_valuation(
    session: AsyncSession, test_user: User, test_workspace
):
    """NU CDB: R$10,000 bought 07-01. After a partial redemption Pluggy's
    purchase price is the remaining cost (2,385.18), so the 07-01 placeholder
    no longer equals it, yet it must still not count as a snapshot."""
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="CDB",
        type="investment",
        currency="BRL",
        valuation_method="manual",
        source="pluggy",
        external_metadata={"type": "FIXED_INCOME"},
        purchase_date=date(2026, 7, 1),
        purchase_price=Decimal("2385.18"),
    )
    session.add(asset)
    await session.flush()
    session.add_all(
        AssetValue(
            asset_id=asset.id,
            workspace_id=test_workspace.id,
            amount=Decimal(amount),
            date=point_date,
            source="sync",
        )
        for point_date, amount in [
            (date(2026, 7, 1), "10000"),
            (date(2026, 8, 3), "10121.52"),
            (date(2026, 9, 1), "10232.16"),
        ]
    )
    session.add(
        AssetTransaction(
            asset_id=asset.id,
            workspace_id=test_workspace.id,
            kind="buy",
            quantity=Decimal("1000000"),
            price=Decimal("0.01"),
            date=date(2026, 7, 1),
            source="pluggy",
        )
    )
    await session.commit()

    result = await get_portfolio_performance_multi(
        session, test_workspace.id, test_user.id, "BRL", [], "6m", end_date=date(2026, 9, 1)
    )
    by_date = {point.date: point.portfolio for point in result.points}
    assert by_date[date(2026, 7, 1)] == pytest.approx(0.0)
    assert result.portfolio_return == pytest.approx(232.16 / 10000 * 100, abs=1e-5)


@pytest.mark.asyncio
async def test_market_placeholder_does_not_fake_a_holding_return(
    test_connection: BankConnection,
    session: AsyncSession, test_user: User, test_workspace
):
    """Pluggy's purchase-date cost seed is not a market valuation.

    A buy of 840 shares at 151.7745 is worth 127,490.58, but the first stored
    value is only the provider's 39,319.80 placeholder. Valuing that seed as
    the opening market price makes the next complete snapshot look like a
    224% return, even though the holding moved under 3%.
    """
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="WRLD11",
        type="etf",
        currency="BRL",
        valuation_method="market_price",
        ticker="WRLD11.SA",
        source="pluggy",
        connection_id=test_connection.id,
        purchase_date=date(2026, 11, 6),
        purchase_price=Decimal("127490.58"),
        units=Decimal("840"),
    )
    session.add(asset)
    await session.flush()
    session.add(
        AssetTransaction(
            asset_id=asset.id,
            workspace_id=test_workspace.id,
            kind="buy",
            quantity=Decimal("840"),
            price=Decimal("151.7745"),
            date=date(2026, 11, 6),
            source="pluggy",
        )
    )
    session.add_all(
        [
            AssetValue(
                asset_id=asset.id,
                workspace_id=test_workspace.id,
                amount=Decimal("39319.80"),
                date=date(2026, 11, 6),
                source="sync",
            ),
            AssetValue(
                asset_id=asset.id,
                workspace_id=test_workspace.id,
                amount=Decimal("127344.00"),
                date=date(2026, 11, 7),
                source="sync",
            ),
            AssetValue(
                asset_id=asset.id,
                workspace_id=test_workspace.id,
                amount=Decimal("130536.00"),
                price=Decimal("155.40"),
                date=date(2026, 11, 26),
                source="sync",
            ),
        ]
    )
    await session.commit()

    result = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        [],
        "max",
        end_date=date(2026, 11, 26),
        include_holdings=True,
    )

    expected = (130536.0 / 127490.58 - 1.0) * 100.0
    holding = next(item for item in result.holdings if item.asset_id == asset.id)
    assert holding.start_date == date(2026, 11, 6)
    assert holding.period_return_pct == pytest.approx(expected, abs=1e-5)
    assert holding.contribution_pct == pytest.approx(result.portfolio_return, abs=1e-5)


@pytest.mark.asyncio
async def test_app_created_ticker_keeps_its_real_purchase_day_quote(
    session: AsyncSession, test_user: User, test_workspace
):
    """A ticker added by the user is not a broker-synced holding.

    Its first sync row is a live market quote, even when the purchase happened
    on the same day at a different entered cost. Only a connection's purchase-date
    cost placeholder may be removed from the market replay.
    """
    class AppQuoteProvider(MarketPriceProvider):
        async def search(self, query: str, limit: int = 20) -> list[MarketSymbolMatch]:
            return []

        async def get_quote(self, symbol: str) -> MarketSymbolQuote:
            return MarketSymbolQuote(
                symbol=symbol,
                name="Apple",
                exchange="NMS",
                currency="USD",
                price=Decimal("120"),
            )

    asset = await create_asset(
        session,
        test_workspace.id,
        test_user.id,
        AssetCreate(
            name="Apple",
            type="stock",
            valuation_method="market_price",
            ticker="AAPL",
            units=Decimal("10"),
            purchase_date=app_today(),
            unit_price=Decimal("100"),
        ),
        market_provider=AppQuoteProvider(),
    )
    asset = await session.get(Asset, asset.id)
    assert asset is not None
    session.add(
        AssetValue(
            asset_id=asset.id,
            workspace_id=test_workspace.id,
            amount=Decimal("1300"),
            price=Decimal("130"),
            date=app_today() + timedelta(days=1),
            source="sync",
        )
    )
    await session.commit()

    result = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "USD",
        [],
        "max",
        end_date=app_today() + timedelta(days=1),
        include_holdings=True,
    )

    holding = next(item for item in result.holdings if item.asset_id == asset.id)
    assert holding.start_date == app_today()
    assert holding.period_return_pct == pytest.approx(
        (1300.0 / 1200.0 - 1.0) * 100.0, abs=1e-6
    )


@pytest.mark.asyncio
async def test_app_created_tesouro_keeps_its_real_purchase_day_quote(
    session: AsyncSession, test_user: User, test_workspace
):
    """A Tesouro Direto holding added in the app is not broker-synced either.

    Its source is `tesouro_direto`, so filtering the placeholder by the
    `yfinance` source would still drop the live purchase-day quote. Only a
    connection's placeholder is removed: the check is the connection, not
    the source.
    """
    class TesouroQuoteProvider(MarketPriceProvider):
        async def search(self, query: str, limit: int = 20) -> list[MarketSymbolMatch]:
            return []

        async def get_quote(self, symbol: str) -> MarketSymbolQuote:
            return MarketSymbolQuote(
                symbol=symbol,
                name="Tesouro Selic 2029",
                exchange="Tesouro Direto",
                currency="BRL",
                price=Decimal("120"),
            )

    asset = await create_asset(
        session,
        test_workspace.id,
        test_user.id,
        AssetCreate(
            name="Tesouro Selic 2029",
            type="bond",
            valuation_method="market_price",
            ticker="Tesouro Selic 2029",
            units=Decimal("10"),
            purchase_date=app_today(),
            unit_price=Decimal("100"),
        ),
        market_provider=TesouroQuoteProvider(),
    )
    asset = await session.get(Asset, asset.id)
    assert asset is not None
    assert asset.source == "tesouro_direto"
    session.add(
        AssetValue(
            asset_id=asset.id,
            workspace_id=test_workspace.id,
            amount=Decimal("1300"),
            price=Decimal("130"),
            date=app_today() + timedelta(days=1),
            source="sync",
        )
    )
    await session.commit()

    result = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        [],
        "max",
        end_date=app_today() + timedelta(days=1),
        include_holdings=True,
    )

    holding = next(item for item in result.holdings if item.asset_id == asset.id)
    assert holding.start_date == app_today()
    assert holding.period_return_pct == pytest.approx(
        (1300.0 / 1200.0 - 1.0) * 100.0, abs=1e-6
    )


@pytest.mark.asyncio
async def test_active_collection_filters_portfolio_assets(
    session: AsyncSession, test_user: User, test_workspace
):
    end = date.today()
    start = end - timedelta(days=30)
    included_group = AssetGroup(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Included",
    )
    excluded_group = AssetGroup(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Excluded",
    )
    session.add_all([included_group, excluded_group])
    await session.flush()

    included = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        group_id=included_group.id,
        name="Included asset",
        type="fund",
        currency="BRL",
        valuation_method="manual",
        purchase_date=start,
        purchase_price=Decimal("100"),
    )
    excluded = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        group_id=excluded_group.id,
        name="Excluded asset",
        type="fund",
        currency="BRL",
        valuation_method="manual",
        purchase_date=start,
        purchase_price=Decimal("100"),
    )
    session.add_all([included, excluded])
    await session.flush()
    session.add_all(
        [
            AssetValue(
                asset_id=included.id,
                workspace_id=test_workspace.id,
                amount=Decimal("100"),
                date=start,
                source="manual",
            ),
            AssetValue(
                asset_id=included.id,
                workspace_id=test_workspace.id,
                amount=Decimal("110"),
                date=end,
                source="manual",
            ),
            AssetValue(
                asset_id=excluded.id,
                workspace_id=test_workspace.id,
                amount=Decimal("100"),
                date=start,
                source="manual",
            ),
            AssetValue(
                asset_id=excluded.id,
                workspace_id=test_workspace.id,
                amount=Decimal("200"),
                date=end,
                source="manual",
            ),
        ]
    )
    await session.commit()
    provider = FakeHistoryProvider(
        [BenchmarkHistoryPoint(start, 100.0), BenchmarkHistoryPoint(end, 100.0)]
    )
    result = await get_portfolio_performance(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        "yahoo",
        "^FLAT",
        "3m",
        asset_group_ids=[included_group.id],
        end_date=end,
        provider=provider,
    )
    assert result.portfolio_return == pytest.approx(10.0)


@pytest.mark.asyncio
async def test_multiple_benchmarks_share_one_portfolio_series(
    session: AsyncSession, test_user: User, test_workspace
):
    end = date.today()
    start = end - timedelta(days=30)
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Shared portfolio",
        type="fund",
        currency="BRL",
        valuation_method="manual",
        purchase_date=start,
        purchase_price=Decimal("100"),
    )
    session.add(asset)
    await session.flush()
    session.add_all(
        [
            AssetValue(
                asset_id=asset.id,
                workspace_id=test_workspace.id,
                amount=Decimal("100"),
                date=start,
                source="manual",
            ),
            AssetValue(
                asset_id=asset.id,
                workspace_id=test_workspace.id,
                amount=Decimal("110"),
                date=end,
                source="manual",
            ),
        ]
    )
    await session.commit()

    provider = MultiHistoryProvider(
        {
            "^FIVE": [
                BenchmarkHistoryPoint(start, 100.0),
                BenchmarkHistoryPoint(end, 105.0),
            ],
            "^TWENTY": [
                BenchmarkHistoryPoint(start, 100.0),
                BenchmarkHistoryPoint(end, 120.0),
            ],
        }
    )
    result = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        [("yahoo", "^FIVE"), ("yahoo", "^TWENTY")],
        "3m",
        end_date=end,
        provider=provider,
    )

    assert set(provider.calls) == {"^FIVE", "^TWENTY"}
    assert result.portfolio_return == pytest.approx(10.0)
    assert [metric.benchmark_return for metric in result.benchmarks] == pytest.approx([5.0, 20.0])
    assert [metric.excess_return for metric in result.benchmarks] == pytest.approx([5.0, -10.0])
    assert result.points[-1].benchmarks == pytest.approx(
        {"yahoo:^FIVE": 5.0, "yahoo:^TWENTY": 20.0}
    )


@pytest.mark.asyncio
async def test_custom_scope_unites_whole_wallets_and_individual_assets(
    session: AsyncSession, test_user: User, test_workspace
):
    end = date.today()
    start = end - timedelta(days=30)
    selected_group = AssetGroup(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Selected wallet",
    )
    other_group = AssetGroup(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Other wallet",
    )
    session.add_all([selected_group, other_group])
    await session.flush()
    wallet_asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        group_id=selected_group.id,
        name="Wallet asset",
        type="fund",
        currency="BRL",
        valuation_method="manual",
        purchase_date=start,
        purchase_price=Decimal("100"),
    )
    individual_asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        group_id=other_group.id,
        name="Selected individual",
        type="fund",
        currency="BRL",
        valuation_method="manual",
        purchase_date=start,
        purchase_price=Decimal("100"),
    )
    excluded_asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        group_id=other_group.id,
        name="Excluded individual",
        type="fund",
        currency="BRL",
        valuation_method="manual",
        purchase_date=start,
        purchase_price=Decimal("100"),
    )
    session.add_all([wallet_asset, individual_asset, excluded_asset])
    await session.flush()
    for asset, final_value in (
        (wallet_asset, "110"),
        (individual_asset, "130"),
        (excluded_asset, "200"),
    ):
        session.add_all(
            [
                AssetValue(
                    asset_id=asset.id,
                    workspace_id=test_workspace.id,
                    amount=Decimal("100"),
                    date=start,
                    source="manual",
                ),
                AssetValue(
                    asset_id=asset.id,
                    workspace_id=test_workspace.id,
                    amount=Decimal(final_value),
                    date=end,
                    source="manual",
                ),
            ]
        )
    await session.commit()
    provider = FakeHistoryProvider(
        [BenchmarkHistoryPoint(start, 100.0), BenchmarkHistoryPoint(end, 100.0)]
    )

    result = await get_portfolio_performance(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        "yahoo",
        "^FLAT",
        "3m",
        selected_asset_group_ids=[selected_group.id],
        asset_ids=[individual_asset.id],
        end_date=end,
        provider=provider,
    )

    assert result.portfolio_return == pytest.approx(20.0)


@pytest.mark.asyncio
async def test_selling_and_buying_back_the_same_day_keeps_the_days_move(
    session: AsyncSession, test_user: User, test_workspace
):
    """A sale of shares held that morning is not a day trade of that day's buy."""
    end = date.today()
    day0 = end - timedelta(days=20)
    day1 = day0 + timedelta(days=1)
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Round trip",
        type="stock",
        currency="BRL",
        valuation_method="market_price",
        ticker="RTRP3",
    )
    session.add(asset)
    await session.flush()
    for kind, when, price in (("buy", day0, "100"), ("sell", day1, "110"), ("buy", day1, "110")):
        session.add(
            AssetTransaction(
                asset_id=asset.id,
                workspace_id=test_workspace.id,
                kind=kind,
                quantity=Decimal("10"),
                price=Decimal(price),
                date=when,
            )
        )
    for when, price in ((day0, "100"), (day1, "110")):
        session.add(
            AssetValue(
                asset_id=asset.id,
                workspace_id=test_workspace.id,
                amount=Decimal(price) * 10,
                price=Decimal(price),
                date=when,
                source="market",
            )
        )
    await session.commit()

    result = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        [],
        "3m",
        end_date=end,
        include_holdings=True,
    )
    # The ten shares held overnight rose 10% before they were sold; the ten
    # bought back at the close have not moved since.
    assert result.portfolio_return == pytest.approx(10.0)
    assert result.holdings[0].period_return_pct == pytest.approx(10.0)
    assert result.holdings[0].contribution_pct == pytest.approx(10.0)


@pytest.mark.asyncio
async def test_intraday_sale_removes_its_weight_from_contribution(
    session: AsyncSession, test_user: User, test_workspace
):
    day0, day1 = date(2026, 3, 2), date(2026, 3, 3)
    sold = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Sold intraday",
        type="stock",
        currency="BRL",
        valuation_method="market_price",
        ticker="SOLD3",
    )
    kept = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Kept",
        type="stock",
        currency="BRL",
        valuation_method="market_price",
        ticker="KEPT3",
    )
    session.add_all([sold, kept])
    await session.flush()
    session.add_all(
        [
            AssetTransaction(
                asset_id=sold.id,
                workspace_id=test_workspace.id,
                kind="buy",
                quantity=Decimal("2"),
                price=Decimal("50"),
                date=day0,
            ),
            AssetTransaction(
                asset_id=kept.id,
                workspace_id=test_workspace.id,
                kind="buy",
                quantity=Decimal("1"),
                price=Decimal("100"),
                date=day0,
            ),
            AssetTransaction(
                asset_id=sold.id,
                workspace_id=test_workspace.id,
                kind="sell",
                quantity=Decimal("1"),
                price=Decimal("50"),
                date=day1,
            ),
            AssetValue(
                asset_id=sold.id,
                workspace_id=test_workspace.id,
                amount=Decimal("100"),
                price=Decimal("50"),
                date=day0,
                source="market",
            ),
            AssetValue(
                asset_id=sold.id,
                workspace_id=test_workspace.id,
                amount=Decimal("50"),
                price=Decimal("50"),
                date=day1,
                source="market",
            ),
            AssetValue(
                asset_id=kept.id,
                workspace_id=test_workspace.id,
                amount=Decimal("100"),
                price=Decimal("100"),
                date=day0,
                source="market",
            ),
            AssetValue(
                asset_id=kept.id,
                workspace_id=test_workspace.id,
                amount=Decimal("110"),
                price=Decimal("110"),
                date=day1,
                source="market",
            ),
        ]
    )
    await session.commit()

    result = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        [],
        "3m",
        end_date=day1,
        include_holdings=True,
    )

    assert result.portfolio_return == pytest.approx(6.666667, abs=1e-6)
    by_name = {item.name: item for item in result.holdings}
    assert by_name["Sold intraday"].contribution_pct == pytest.approx(0.0)
    assert by_name["Kept"].contribution_pct == pytest.approx(6.666667, abs=1e-6)
    assert sum(item.contribution_pct or 0.0 for item in result.holdings) == pytest.approx(
        result.portfolio_return, abs=1e-6
    )


@pytest.mark.asyncio
async def test_intraday_sale_fee_is_charged_only_to_the_selling_holding(
    session: AsyncSession, test_user: User, test_workspace
):
    day0, day1 = date(2026, 3, 2), date(2026, 3, 3)
    seller = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Seller",
        type="stock",
        currency="BRL",
        valuation_method="market_price",
        ticker="SELL3",
    )
    keeper = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Keeper",
        type="stock",
        currency="BRL",
        valuation_method="market_price",
        ticker="KEEP3",
    )
    session.add_all([seller, keeper])
    await session.flush()
    session.add_all(
        [
            AssetTransaction(
                asset_id=seller.id,
                workspace_id=test_workspace.id,
                kind="buy",
                quantity=Decimal("10"),
                price=Decimal("10"),
                date=day0,
            ),
            AssetTransaction(
                asset_id=keeper.id,
                workspace_id=test_workspace.id,
                kind="buy",
                quantity=Decimal("10"),
                price=Decimal("10"),
                date=day0,
            ),
            AssetTransaction(
                asset_id=seller.id,
                workspace_id=test_workspace.id,
                kind="sell",
                quantity=Decimal("5"),
                price=Decimal("10"),
                fee=Decimal("10"),
                date=day1,
            ),
            AssetValue(
                asset_id=seller.id,
                workspace_id=test_workspace.id,
                amount=Decimal("100"),
                price=Decimal("10"),
                date=day0,
                source="market",
            ),
            AssetValue(
                asset_id=keeper.id,
                workspace_id=test_workspace.id,
                amount=Decimal("100"),
                price=Decimal("10"),
                date=day0,
                source="market",
            ),
            AssetValue(
                asset_id=seller.id,
                workspace_id=test_workspace.id,
                amount=Decimal("50"),
                price=Decimal("10"),
                date=day1,
                source="market",
            ),
            AssetValue(
                asset_id=keeper.id,
                workspace_id=test_workspace.id,
                amount=Decimal("100"),
                price=Decimal("10"),
                date=day1,
                source="market",
            ),
        ]
    )
    await session.commit()

    result = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        [],
        "3m",
        end_date=day1,
        include_holdings=True,
    )

    by_name = {item.name: item for item in result.holdings}
    assert result.portfolio_return == pytest.approx(-5.0, abs=1e-6)
    assert by_name["Seller"].contribution_pct == pytest.approx(-5.0, abs=1e-6)
    assert by_name["Keeper"].contribution_pct == pytest.approx(0.0, abs=1e-6)
    assert sum(item.contribution_pct or 0.0 for item in result.holdings) == pytest.approx(
        result.portfolio_return, abs=1e-6
    )


@pytest.mark.asyncio
async def test_purchase_day_fee_contributes_without_moving_the_holding_period_start(
    session: AsyncSession, test_user: User, test_workspace
):
    day0, day1, day2 = date(2026, 1, 1), date(2026, 1, 2), date(2026, 1, 3)
    bought = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Bought",
        type="stock",
        currency="BRL",
        valuation_method="market_price",
        ticker="BUY3",
        source="yfinance",
    )
    kept = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Kept",
        type="investment",
        currency="BRL",
        valuation_method="manual",
    )
    session.add_all([bought, kept])
    await session.flush()
    session.add_all(
        [
            AssetTransaction(
                asset_id=bought.id,
                workspace_id=test_workspace.id,
                kind="buy",
                quantity=Decimal("1"),
                price=Decimal("100"),
                fee=Decimal("10"),
                date=day1,
            ),
            AssetValue(
                asset_id=bought.id,
                workspace_id=test_workspace.id,
                amount=Decimal("100"),
                price=Decimal("100"),
                date=day1,
                source="sync",
            ),
            AssetValue(
                asset_id=bought.id,
                workspace_id=test_workspace.id,
                amount=Decimal("100"),
                price=Decimal("100"),
                date=day2,
                source="sync",
            ),
            AssetValue(
                asset_id=kept.id,
                workspace_id=test_workspace.id,
                amount=Decimal("100"),
                date=day0,
                source="manual",
            ),
            AssetValue(
                asset_id=kept.id,
                workspace_id=test_workspace.id,
                amount=Decimal("100"),
                date=day1,
                source="manual",
            ),
            AssetValue(
                asset_id=kept.id,
                workspace_id=test_workspace.id,
                amount=Decimal("100"),
                date=day2,
                source="manual",
            ),
        ]
    )
    await session.commit()

    result = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        [],
        "3m",
        end_date=day2,
        include_holdings=True,
    )

    by_name = {item.name: item for item in result.holdings}
    assert result.portfolio_return == pytest.approx(-4.761905, abs=1e-6)
    assert by_name["Bought"].period_return_pct == pytest.approx(0.0, abs=1e-6)
    assert by_name["Bought"].contribution_pct == pytest.approx(-4.761905, abs=1e-6)
    assert by_name["Kept"].contribution_pct == pytest.approx(0.0, abs=1e-6)
    assert sum(item.contribution_pct or 0.0 for item in result.holdings) == pytest.approx(
        result.portfolio_return, abs=1e-6
    )


@pytest.mark.asyncio
async def test_intraday_sale_fee_is_not_capped_at_the_selling_holding_value(
    session: AsyncSession, test_user: User, test_workspace
):
    day0, day1 = date(2026, 3, 2), date(2026, 3, 3)
    seller = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Seller",
        type="stock",
        currency="BRL",
        valuation_method="market_price",
        ticker="PENNY3",
    )
    keeper = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Keeper",
        type="stock",
        currency="BRL",
        valuation_method="market_price",
        ticker="KEPT3",
    )
    session.add_all([seller, keeper])
    await session.flush()
    session.add_all(
        [
            AssetTransaction(
                asset_id=seller.id,
                workspace_id=test_workspace.id,
                kind="buy",
                quantity=Decimal("1"),
                price=Decimal("1"),
                date=day0,
            ),
            AssetTransaction(
                asset_id=keeper.id,
                workspace_id=test_workspace.id,
                kind="buy",
                quantity=Decimal("10"),
                price=Decimal("10"),
                date=day0,
            ),
            AssetTransaction(
                asset_id=seller.id,
                workspace_id=test_workspace.id,
                kind="sell",
                quantity=Decimal("1"),
                price=Decimal("1"),
                fee=Decimal("5"),
                date=day1,
            ),
            AssetValue(
                asset_id=seller.id,
                workspace_id=test_workspace.id,
                amount=Decimal("1"),
                price=Decimal("1"),
                date=day0,
                source="market",
            ),
            AssetValue(
                asset_id=keeper.id,
                workspace_id=test_workspace.id,
                amount=Decimal("100"),
                price=Decimal("10"),
                date=day0,
                source="market",
            ),
            AssetValue(
                asset_id=seller.id,
                workspace_id=test_workspace.id,
                amount=Decimal("0"),
                price=Decimal("1"),
                date=day1,
                source="market",
            ),
            AssetValue(
                asset_id=keeper.id,
                workspace_id=test_workspace.id,
                amount=Decimal("100"),
                price=Decimal("10"),
                date=day1,
                source="market",
            ),
        ]
    )
    await session.commit()

    result = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        [],
        "3m",
        end_date=day1,
        include_holdings=True,
    )

    by_name = {item.name: item for item in result.holdings}
    assert result.portfolio_return == pytest.approx(-4.950495, abs=1e-6)
    assert by_name["Seller"].contribution_pct == pytest.approx(-4.950495, abs=1e-6)
    assert by_name["Keeper"].contribution_pct == pytest.approx(0.0, abs=1e-6)
    assert sum(item.contribution_pct or 0.0 for item in result.holdings) == pytest.approx(
        result.portfolio_return, abs=1e-6
    )


@pytest.mark.asyncio
async def test_sale_fee_does_not_reduce_the_base_for_a_later_same_day_writeoff(
    session: AsyncSession, test_user: User, test_workspace
):
    day0, day1 = date(2026, 3, 2), date(2026, 3, 3)
    written_off = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Written off",
        type="stock",
        currency="BRL",
        valuation_method="market_price",
        ticker="LOSS3",
    )
    kept = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Kept",
        type="stock",
        currency="BRL",
        valuation_method="market_price",
        ticker="KEPT3",
    )
    session.add_all([written_off, kept])
    await session.flush()
    session.add_all(
        [
            AssetTransaction(
                asset_id=written_off.id,
                workspace_id=test_workspace.id,
                kind="buy",
                quantity=Decimal("2"),
                price=Decimal("50"),
                date=day0,
                created_at=datetime(2026, 3, 2, 1, tzinfo=timezone.utc),
            ),
            AssetTransaction(
                asset_id=kept.id,
                workspace_id=test_workspace.id,
                kind="buy",
                quantity=Decimal("1"),
                price=Decimal("10"),
                date=day0,
                created_at=datetime(2026, 3, 2, 2, tzinfo=timezone.utc),
            ),
            AssetTransaction(
                asset_id=written_off.id,
                workspace_id=test_workspace.id,
                kind="sell",
                quantity=Decimal("1"),
                price=Decimal("50"),
                fee=Decimal("10"),
                date=day1,
                created_at=datetime(2026, 3, 3, 1, tzinfo=timezone.utc),
            ),
            AssetTransaction(
                asset_id=written_off.id,
                workspace_id=test_workspace.id,
                kind="sell",
                quantity=Decimal("1"),
                price=Decimal("0"),
                date=day1,
                created_at=datetime(2026, 3, 3, 2, tzinfo=timezone.utc),
            ),
            AssetValue(
                asset_id=written_off.id,
                workspace_id=test_workspace.id,
                amount=Decimal("100"),
                price=Decimal("50"),
                date=day0,
                source="market",
            ),
            AssetValue(
                asset_id=kept.id,
                workspace_id=test_workspace.id,
                amount=Decimal("10"),
                price=Decimal("10"),
                date=day0,
                source="market",
            ),
            AssetValue(
                asset_id=written_off.id,
                workspace_id=test_workspace.id,
                amount=Decimal("0"),
                price=Decimal("0"),
                date=day1,
                source="market",
            ),
            AssetValue(
                asset_id=kept.id,
                workspace_id=test_workspace.id,
                amount=Decimal("10"),
                price=Decimal("10"),
                date=day1,
                source="market",
            ),
        ]
    )
    await session.commit()

    result = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        [],
        "3m",
        end_date=day1,
        include_holdings=True,
    )

    assert result.portfolio_return == pytest.approx(-84.848485, abs=1e-6)
    assert sum(item.contribution_pct or 0.0 for item in result.holdings) == pytest.approx(
        result.portfolio_return, abs=1e-6
    )


@pytest.mark.asyncio
async def test_close_below_a_first_purchase_does_not_erase_the_holding_loss(
    session: AsyncSession, test_user: User, test_workspace
):
    first_purchase = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="First purchase",
        type="investment",
        currency="BRL",
        valuation_method="manual",
        source="pluggy",
        external_metadata={"type": "EQUITY"},
    )
    kept = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Kept",
        type="investment",
        currency="BRL",
        valuation_method="manual",
    )
    session.add_all([first_purchase, kept])
    await session.flush()
    session.add_all(
        [
            AssetTransaction(
                asset_id=first_purchase.id,
                workspace_id=test_workspace.id,
                kind="buy",
                quantity=Decimal("1"),
                price=Decimal("100"),
                date=date(2026, 11, 1),
                source="pluggy",
            ),
            AssetValue(
                asset_id=first_purchase.id,
                workspace_id=test_workspace.id,
                amount=Decimal("50"),
                price=Decimal("25"),
                date=date(2026, 11, 2),
                source="sync",
            ),
            AssetValue(
                asset_id=kept.id,
                workspace_id=test_workspace.id,
                amount=Decimal("100"),
                date=date(2026, 11, 2),
                source="manual",
            ),
            AssetValue(
                asset_id=kept.id,
                workspace_id=test_workspace.id,
                amount=Decimal("100"),
                date=date(2026, 11, 2),
                source="manual",
            ),
        ]
    )
    await session.commit()

    result = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        [],
        "3m",
        end_date=date(2026, 12, 31),
        include_holdings=True,
    )

    by_name = {item.name: item for item in result.holdings}
    assert result.portfolio_return == pytest.approx(-50.0, abs=1e-6)
    assert by_name["First purchase"].contribution_pct == pytest.approx(
        result.portfolio_return, abs=1e-6
    )
    assert sum(
        item.contribution_pct or 0.0 for item in result.holdings
    ) == pytest.approx(result.portfolio_return, abs=1e-6)


@pytest.mark.asyncio
async def test_holding_return_after_a_total_loss_starts_at_observed_coverage(
    session: AsyncSession, test_user: User, test_workspace
):
    day0, day1, day2, day3, day4 = (
        date(2026, 1, 1),
        date(2026, 1, 2),
        date(2026, 1, 3),
        date(2026, 1, 4),
        date(2026, 1, 5),
    )
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Rebought after loss",
        type="stock",
        currency="BRL",
        valuation_method="market_price",
        source="pluggy",
        ticker="REBUY3",
    )
    session.add(asset)
    await session.flush()
    session.add_all(
        [
            AssetTransaction(
                asset_id=asset.id,
                workspace_id=test_workspace.id,
                kind="buy",
                quantity=Decimal("1"),
                price=Decimal("100"),
                date=day0,
                source="pluggy",
            ),
            AssetTransaction(
                asset_id=asset.id,
                workspace_id=test_workspace.id,
                kind="sell",
                quantity=Decimal("1"),
                price=Decimal("0"),
                date=day1,
                source="pluggy",
            ),
            AssetTransaction(
                asset_id=asset.id,
                workspace_id=test_workspace.id,
                kind="buy",
                quantity=Decimal("1"),
                price=Decimal("110"),
                date=day2,
                source="pluggy",
            ),
            AssetValue(
                asset_id=asset.id,
                workspace_id=test_workspace.id,
                amount=Decimal("110"),
                price=Decimal("110"),
                date=day3,
                source="market",
            ),
            AssetValue(
                asset_id=asset.id,
                workspace_id=test_workspace.id,
                amount=Decimal("121"),
                price=Decimal("121"),
                date=day4,
                source="market",
            ),
        ]
    )
    await session.commit()

    result = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        [],
        "3m",
        end_date=day4,
        include_holdings=True,
    )

    holding = next(item for item in result.holdings if item.asset_id == asset.id)
    assert holding.start_date == day3
    assert holding.period_return_pct == pytest.approx(10.0, abs=1e-6)


async def _fund_up_in_january(session: AsyncSession, user: User, workspace) -> None:
    asset = Asset(
        id=uuid.uuid4(),
        user_id=user.id,
        workspace_id=workspace.id,
        name="Manual fund",
        type="fund",
        currency="BRL",
        valuation_method="manual",
    )
    session.add(asset)
    await session.flush()
    session.add_all(
        AssetValue(
            asset_id=asset.id,
            workspace_id=workspace.id,
            amount=Decimal(amount),
            date=when,
            source="manual",
        )
        for when, amount in (
            (date(2026, 1, 1), "100"),
            (date(2026, 1, 31), "120"),
            (date(2026, 6, 30), "120"),
        )
    )
    await session.commit()


@pytest.mark.asyncio
async def test_a_benchmark_with_a_later_history_does_not_move_the_portfolio_start(
    session: AsyncSession, test_user: User, test_workspace
):
    await _fund_up_in_january(session, test_user, test_workspace)
    end = date(2026, 6, 30)
    late_start = date(2026, 2, 2)
    provider = MultiHistoryProvider(
        {
            "^LATE": [
                BenchmarkHistoryPoint(late_start, 100.0),
                BenchmarkHistoryPoint(date(2026, 4, 1), 105.0),
                BenchmarkHistoryPoint(end, 110.0),
            ]
        }
    )

    alone = await get_portfolio_performance_multi(
        session, test_workspace.id, test_user.id, "BRL", [], "ytd", end_date=end
    )
    compared = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        [("yahoo", "^LATE")],
        "ytd",
        end_date=end,
        provider=provider,
    )

    for result in (alone, compared):
        assert result.start_date == date(2026, 1, 1)
        assert result.portfolio_return == pytest.approx(20.0)
        assert result.points[0].date == date(2026, 1, 1)
    metric = compared.benchmarks[0]
    assert metric.start_date == late_start
    assert metric.source_error is None
    assert metric.benchmark_return == pytest.approx(10.0)
    # Risk needs the same observed window as the portfolio. A benchmark that
    # starts after it has no comparable risk row.
    assert metric.risk is None
    # The portfolio was flat from Feb 2 to Jun 30, so it trails by the full 10%.
    assert metric.excess_return == pytest.approx(-10.0)
    assert compared.benchmark_return == pytest.approx(10.0)
    assert compared.excess_return == pytest.approx(-10.0)
    key = "yahoo:^LATE"
    before = [point for point in compared.points if point.date < late_start]
    assert before and all(key not in point.benchmarks for point in before)
    assert all(point.benchmark is None for point in before)
    on_start = next(point for point in compared.points if point.date == late_start)
    assert on_start.benchmarks[key] == 0.0
    assert on_start.benchmark == 0.0
    assert compared.points[-1].benchmarks[key] == pytest.approx(10.0)


@pytest.mark.asyncio
async def test_a_benchmark_with_only_look_back_closes_has_no_data(
    session: AsyncSession, test_user: User, test_workspace
):
    await _fund_up_in_january(session, test_user, test_workspace)
    provider = MultiHistoryProvider(
        {
            "^GONE": [
                BenchmarkHistoryPoint(date(2025, 12, 29), 100.0),
                BenchmarkHistoryPoint(date(2025, 12, 30), 101.0),
            ]
        }
    )
    result = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        [("yahoo", "^GONE")],
        "ytd",
        end_date=date(2026, 6, 30),
        provider=provider,
    )
    metric = result.benchmarks[0]
    assert metric.source_error == "no_data"
    assert metric.benchmark_return is None
    assert metric.excess_return is None
    assert metric.start_date is None
    assert metric.risk is None
    assert result.portfolio_return == pytest.approx(20.0)
    assert all(point.benchmarks == {} for point in result.points)


def test_blended_benchmark_returns_80_20_two_steps():
    day0 = date(2026, 1, 1)
    day1 = date(2026, 1, 2)
    day2 = date(2026, 1, 3)
    series_a = [(day0, 100.0), (day1, 110.0), (day2, 110.0)]
    series_b = [(day0, 100.0), (day1, 100.0), (day2, 105.0)]

    returns = _blended_benchmark_returns(
        [(series_a, 0.8), (series_b, 0.2)],
        day0,
        day2,
        {day0, day1, day2},
    )

    assert [d for d, _ in returns] == [day0, day1, day2]
    assert [v for _, v in returns] == pytest.approx([0.0, 8.0, 9.08], abs=1e-9)


def test_blended_benchmark_returns_50_50_identical_series():
    day0 = date(2026, 1, 1)
    day1 = date(2026, 1, 2)
    series = [(day0, 100.0), (day1, 125.0)]

    returns = _blended_benchmark_returns(
        [(series, 0.5), (series, 0.5)],
        day0,
        day1,
        {day0, day1},
    )

    assert returns == [(day0, 0.0), (day1, pytest.approx(25.0))]


def _cb_payload(name: str, components: list[tuple[str, str, str]]) -> CustomBenchmarkCreate:
    return CustomBenchmarkCreate(
        name=name,
        components=[
            {
                "provider": provider_name,
                "symbol": symbol,
                "name": symbol,
                "weight": Decimal(weight),
            }
            for provider_name, symbol, weight in components
        ],
    )


@pytest.mark.asyncio
async def test_custom_benchmark_uses_latest_component_start_date(
    session: AsyncSession, test_user: User, test_workspace
):
    await _fund_up_in_january(session, test_user, test_workspace)
    cb = await create_custom_benchmark(
        session,
        test_workspace.id,
        _cb_payload("Staggered", [("yahoo", "EARLY", "50.00"), ("yahoo", "LATE", "50.00")]),
    )
    end = date(2026, 6, 30)
    late_start = date(2026, 2, 2)
    provider = MultiHistoryProvider(
        {
            "EARLY": [
                BenchmarkHistoryPoint(date(2026, 1, 1), 100.0, "BRL"),
                BenchmarkHistoryPoint(late_start, 105.0, "BRL"),
                BenchmarkHistoryPoint(end, 115.5, "BRL"),
            ],
            "LATE": [
                BenchmarkHistoryPoint(late_start, 50.0, "BRL"),
                BenchmarkHistoryPoint(end, 55.0, "BRL"),
            ],
        }
    )

    result = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        [("custom", str(cb.id))],
        "ytd",
        end_date=end,
        provider=provider,  # type: ignore[arg-type]
    )

    metric = result.benchmarks[0]
    assert metric.source_error is None
    assert metric.start_date == late_start
    assert metric.benchmark_return == pytest.approx(10.0)
    # Portfolio was flat from Feb 2 to Jun 30, so excess return is -10.0%.
    assert metric.excess_return == pytest.approx(-10.0)
    key = f"custom:{cb.id}"
    assert all(key not in p.benchmarks for p in result.points if p.date < late_start)
    on_start = next(p for p in result.points if p.date == late_start)
    assert on_start.benchmarks[key] == pytest.approx(0.0)
    assert result.points[-1].benchmarks[key] == pytest.approx(10.0)


@pytest.mark.asyncio
async def test_custom_benchmark_mixed_fx_conversion(
    session: AsyncSession, test_user: User, test_workspace
):
    day0 = date(2026, 1, 1)
    day1 = date(2026, 1, 2)
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="EUR Cash Fund",
        type="fund",
        currency="EUR",
        valuation_method="manual",
    )
    session.add(asset)
    await session.flush()
    session.add_all(
        [
            AssetValue(
                asset_id=asset.id,
                workspace_id=test_workspace.id,
                amount=Decimal("100"),
                date=day0,
                source="manual",
            ),
            AssetValue(
                asset_id=asset.id,
                workspace_id=test_workspace.id,
                amount=Decimal("100"),
                date=day1,
                source="manual",
            ),
            FxRate(
                base_currency="USD",
                quote_currency="EUR",
                rate=Decimal("1.0"),
                date=day0,
                source="manual",
            ),
            FxRate(
                base_currency="USD",
                quote_currency="EUR",
                rate=Decimal("1.1"),
                date=day1,
                source="manual",
            ),
        ]
    )
    await session.commit()

    cb = await create_custom_benchmark(
        session,
        test_workspace.id,
        _cb_payload("Mixed FX", [("yahoo", "US_IDX", "80.00"), ("yahoo", "EU_IDX", "20.00")]),
    )
    provider = MultiHistoryProvider(
        {
            "US_IDX": [
                BenchmarkHistoryPoint(day0, 100.0, "USD"),
                BenchmarkHistoryPoint(day1, 110.0, "USD"),
            ],
            "EU_IDX": [
                BenchmarkHistoryPoint(day0, 100.0, "EUR"),
                BenchmarkHistoryPoint(day1, 105.0, "EUR"),
            ],
        }
    )

    result = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "EUR",
        [("custom", str(cb.id))],
        "3m",
        end_date=day1,
        provider=provider,  # type: ignore[arg-type]
    )

    metric = result.benchmarks[0]
    assert metric.source_error is None
    # US_IDX in EUR: 1.1 * 1.1 - 1 = +21%; EU_IDX: +5%; 0.8 * 21 + 0.2 * 5 = +17.8%.
    assert metric.benchmark_return == pytest.approx(17.8)
    assert metric.excess_return == pytest.approx(-17.8)


@pytest.mark.asyncio
async def test_custom_benchmark_deduplicates_provider_history_calls(
    session: AsyncSession, test_user: User, test_workspace
):
    await _fund_up_in_january(session, test_user, test_workspace)
    cb = await create_custom_benchmark(
        session,
        test_workspace.id,
        _cb_payload("80/20", [("yahoo", "SPY", "80.00"), ("yahoo", "AGG", "20.00")]),
    )
    start = date(2026, 1, 1)
    end = date(2026, 6, 30)
    provider = MultiHistoryProvider(
        {
            "SPY": [
                BenchmarkHistoryPoint(start, 100.0, "BRL"),
                BenchmarkHistoryPoint(end, 110.0, "BRL"),
            ],
            "AGG": [
                BenchmarkHistoryPoint(start, 100.0, "BRL"),
                BenchmarkHistoryPoint(end, 105.0, "BRL"),
            ],
        }
    )

    result = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        [("yahoo", "SPY"), ("custom", str(cb.id))],
        "ytd",
        end_date=end,
        provider=provider,  # type: ignore[arg-type]
    )

    assert len(provider.calls) == 2
    assert set(provider.calls) == {"SPY", "AGG"}
    assert [m.benchmark_return for m in result.benchmarks] == pytest.approx([10.0, 9.0])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("errors_by_symbol", "expected_error"),
    [
        ({"A": "rate_limited", "B": "unavailable"}, "rate_limited"),
        ({"A": "unavailable", "B": "no_fx_rate"}, "unavailable"),
        ({"A": "no_fx_rate", "B": "no_data"}, "no_fx_rate"),
        ({"A": "no_data", "B": "ok"}, "no_data"),
        ({"A": "lookback_only", "B": "ok"}, "no_data"),
    ],
)
async def test_custom_benchmark_error_propagation_and_priority(
    session: AsyncSession,
    test_user: User,
    test_workspace,
    errors_by_symbol: dict[str, str],
    expected_error: str,
):
    await _fund_up_in_january(session, test_user, test_workspace)
    cb = await create_custom_benchmark(
        session,
        test_workspace.id,
        _cb_payload("ErrBlend", [("yahoo", "A", "50.00"), ("yahoo", "B", "50.00")]),
    )
    start = date(2026, 1, 1)
    end = date(2026, 6, 30)

    class MixedErrorProvider:
        async def history(self, provider_name, symbol, start_date, end_date):
            if symbol == "HEALTHY":
                return [
                    BenchmarkHistoryPoint(start, 100.0, "BRL"),
                    BenchmarkHistoryPoint(end, 110.0, "BRL"),
                ]
            kind = errors_by_symbol[symbol]
            if kind == "rate_limited":
                raise BenchmarkRateLimitedError("429")
            if kind == "unavailable":
                raise BenchmarkProviderError("503")
            if kind == "no_data":
                return []
            if kind == "lookback_only":
                return [
                    BenchmarkHistoryPoint(date(2025, 12, 29), 100.0, "BRL"),
                    BenchmarkHistoryPoint(date(2025, 12, 30), 101.0, "BRL"),
                ]
            if kind == "no_fx_rate":
                return [
                    BenchmarkHistoryPoint(start, 100.0, "CHF"),
                    BenchmarkHistoryPoint(end, 110.0, "CHF"),
                ]
            return [
                BenchmarkHistoryPoint(start, 100.0, "BRL"),
                BenchmarkHistoryPoint(end, 105.0, "BRL"),
            ]

    result = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        [("custom", str(cb.id)), ("yahoo", "HEALTHY")],
        "ytd",
        end_date=end,
        provider=MixedErrorProvider(),  # type: ignore[arg-type]
    )

    custom_metric, healthy_metric = result.benchmarks
    assert custom_metric.source_error == expected_error
    assert custom_metric.benchmark_return is None
    assert custom_metric.excess_return is None
    assert healthy_metric.source_error is None
    assert healthy_metric.benchmark_return == pytest.approx(10.0)


@pytest.mark.asyncio
async def test_custom_benchmark_workspace_isolation(
    session: AsyncSession, test_user: User, test_workspace
):
    await _fund_up_in_january(session, test_user, test_workspace)
    other_workspace = Workspace(
        id=uuid.uuid4(),
        name="Other Workspace",
        kind="personal",
        default_currency="BRL",
        created_by_user_id=test_user.id,
    )
    session.add(other_workspace)
    await session.commit()

    foreign_cb = await create_custom_benchmark(
        session,
        other_workspace.id,
        _cb_payload("Foreign", [("yahoo", "SPY", "50.00"), ("yahoo", "AGG", "50.00")]),
    )

    class FailProvider:
        async def history(self, provider_name, symbol, start_date, end_date):
            raise AssertionError("provider must not be called for inaccessible custom benchmark")

    result = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        [("custom", str(foreign_cb.id))],
        "ytd",
        end_date=date(2026, 6, 30),
        provider=FailProvider(),  # type: ignore[arg-type]
    )

    metric = result.benchmarks[0]
    assert metric.source_error == "no_data"
    assert metric.benchmark_return is None
    assert metric.excess_return is None


@pytest.mark.asyncio
async def test_custom_benchmark_fx_return_is_invariant_to_weekend_comparison_benchmark(
    session: AsyncSession, test_user: User, test_workspace
):
    friday = date(2026, 1, 2)
    saturday = date(2026, 1, 3)
    monday = date(2026, 1, 5)
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="EUR Cash Fund",
        type="fund",
        currency="EUR",
        valuation_method="manual",
    )
    session.add(asset)
    await session.flush()
    session.add_all(
        [
            AssetValue(
                asset_id=asset.id,
                workspace_id=test_workspace.id,
                amount=Decimal("100"),
                date=friday,
                source="manual",
            ),
            AssetValue(
                asset_id=asset.id,
                workspace_id=test_workspace.id,
                amount=Decimal("100"),
                date=monday,
                source="manual",
            ),
            FxRate(
                base_currency="USD",
                quote_currency="EUR",
                rate=Decimal("1.00"),
                date=friday,
                source="manual",
            ),
            FxRate(
                base_currency="USD",
                quote_currency="EUR",
                rate=Decimal("1.05"),
                date=saturday,
                source="manual",
            ),
            FxRate(
                base_currency="USD",
                quote_currency="EUR",
                rate=Decimal("1.10"),
                date=monday,
                source="manual",
            ),
        ]
    )
    await session.commit()

    cb = await create_custom_benchmark(
        session,
        test_workspace.id,
        _cb_payload("50/50 FX", [("yahoo", "USD_ETF", "50.00"), ("yahoo", "EUR_ETF", "50.00")]),
    )
    provider = MultiHistoryProvider(
        {
            "USD_ETF": [
                BenchmarkHistoryPoint(friday, 100.0, "USD"),
                BenchmarkHistoryPoint(monday, 100.0, "USD"),
            ],
            "EUR_ETF": [
                BenchmarkHistoryPoint(friday, 100.0, "EUR"),
                BenchmarkHistoryPoint(monday, 100.0, "EUR"),
            ],
            "BTC-USD": [
                BenchmarkHistoryPoint(friday, 100.0, "USD"),
                BenchmarkHistoryPoint(saturday, 102.0, "USD"),
                BenchmarkHistoryPoint(monday, 105.0, "USD"),
            ],
        }
    )

    alone = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "EUR",
        [("custom", str(cb.id))],
        "3m",
        end_date=monday,
        provider=provider,  # type: ignore[arg-type]
    )
    with_btc = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "EUR",
        [("custom", str(cb.id)), ("yahoo", "BTC-USD")],
        "3m",
        end_date=monday,
        provider=provider,  # type: ignore[arg-type]
    )

    alone_metric = alone.benchmarks[0]
    with_btc_metric = with_btc.benchmarks[0]
    btc_metric = with_btc.benchmarks[1]
    assert alone_metric.source_error is None
    assert with_btc_metric.source_error is None
    assert btc_metric.source_error is None
    # USD_ETF in EUR: +10%, EUR_ETF: 0% -> 0.5 * 10% + 0.5 * 0% = +5.00% regardless of BTC-USD's Saturday close.
    assert alone_metric.benchmark_return == pytest.approx(5.0)
    assert with_btc_metric.benchmark_return == pytest.approx(5.0)
    assert with_btc_metric.excess_return == pytest.approx(-5.0)
    assert with_btc_metric.excess_return == alone_metric.excess_return
    custom_key = f"custom:{cb.id}"
    sat_point = next(p for p in with_btc.points if p.date == saturday)
    # Saturday is marked to market at its FX rate (+5% USD/EUR * 50% = +2.5%)
    # without rebalancing, so Monday still lands on the exact +5.0% return.
    assert sat_point.benchmarks[custom_key] == pytest.approx(2.5)
    assert with_btc.points[-1].benchmarks[custom_key] == pytest.approx(5.0)


def _lagging_buy_fixture(ws, user_id, *, with_priced: bool, fee: Decimal = Decimal("0")):
    """A synced holding whose Jan 2 purchase only shows in the Jan 4 snapshot,
    optionally next to a stock valued every day (issue #2529)."""

    def day(n: int) -> date:
        return date(2026, 1, n)

    priced = Asset(
        id=uuid.uuid4(), user_id=user_id, workspace_id=ws, name="A",
        type="stock", currency="BRL", valuation_method="market_price", ticker="AAA3",
    )
    synced = Asset(
        id=uuid.uuid4(), user_id=user_id, workspace_id=ws, name="B",
        type="investment", currency="BRL", valuation_method="manual",
        source="pluggy", external_metadata={"type": "EQUITY"},
    )

    def buy(asset: Asset, on: date, source: Optional[str] = None, fee=Decimal("0")):
        return AssetTransaction(
            asset_id=asset.id, workspace_id=ws, kind="buy", quantity=Decimal("1"),
            price=Decimal("100"), fee=fee, date=on, source=source,
        )

    def value(asset: Asset, on: date, amount: int, source: str) -> AssetValue:
        price = Decimal(amount) if source == "market" else None
        return AssetValue(
            asset_id=asset.id, workspace_id=ws, amount=Decimal(amount),
            price=price, date=on, source=source,
        )

    assets = [synced]
    rows = [
        buy(synced, day(1), "pluggy"),
        buy(synced, day(2), "pluggy", fee),
        value(synced, day(1), 100, "sync"),
        value(synced, day(4), 220, "sync"),
    ]
    if with_priced:
        assets.append(priced)
        rows += [buy(priced, day(1))] + [
            value(priced, day(n), p, "market") for n, p in ((1, 100), (2, 100), (3, 110), (4, 110))
        ]
    return assets, rows


@pytest.mark.asyncio
async def test_a_synced_buy_a_later_snapshot_shows_keeps_the_base_of_the_days_between(
    session: AsyncSession, test_user: User, test_workspace
):
    """Issue #2529: the Jan 2 purchase is in the base from Jan 2 on, so A's
    +10 on Jan 3 counts on 300, not on the 200 the book still shows. Both
    holdings gained 10%, and so did the portfolio."""
    assets, rows = _lagging_buy_fixture(test_workspace.id, test_user.id, with_priced=True)
    session.add_all(assets)
    await session.flush()
    session.add_all(rows)
    await session.commit()

    result = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        [],
        "3m",
        end_date=date(2026, 1, 4),
        include_holdings=True,
    )

    assert result.portfolio_return == pytest.approx(10.0, abs=1e-6)
    assert sum(
        item.contribution_pct or 0.0 for item in result.holdings
    ) == pytest.approx(result.portfolio_return, abs=1e-6)
    by_date = {point.date: point.portfolio for point in result.points}
    assert by_date[date(2026, 1, 2)] == pytest.approx(0.0, abs=1e-6)
    assert by_date[date(2026, 1, 3)] == pytest.approx(10 / 300 * 100, abs=1e-6)


@pytest.mark.asyncio
async def test_a_synced_buy_a_later_snapshot_shows_alone_is_unchanged(
    session: AsyncSession, test_user: User, test_workspace
):
    """Nothing is valued between the two snapshots: the purchase still counts
    from the one before, as it did."""
    assets, rows = _lagging_buy_fixture(test_workspace.id, test_user.id, with_priced=False)
    session.add_all(assets)
    await session.flush()
    session.add_all(rows)
    await session.commit()

    result = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        [],
        "3m",
        end_date=date(2026, 1, 4),
        include_holdings=True,
    )

    assert result.portfolio_return == pytest.approx(10.0, abs=1e-6)


@pytest.mark.asyncio
async def test_a_lagging_synced_buys_fee_is_a_loss_when_it_is_paid(
    session: AsyncSession, test_user: User, test_workspace
):
    """A commission on the lagging purchase bought nothing: it costs the
    portfolio on the day of the buy, and A's later move still counts on the
    money that did buy shares."""
    assets, rows = _lagging_buy_fixture(
        test_workspace.id, test_user.id, with_priced=True, fee=Decimal("10")
    )
    session.add_all(assets)
    await session.flush()
    session.add_all(rows)
    await session.commit()

    result = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        [],
        "3m",
        end_date=date(2026, 1, 4),
        include_holdings=True,
    )

    assert result.portfolio_return == pytest.approx(6.451613, abs=1e-6)
    assert sum(
        item.contribution_pct or 0.0 for item in result.holdings
    ) == pytest.approx(result.portfolio_return, abs=1e-6)


async def _stock_bought_at(
    session: AsyncSession,
    user: User,
    workspace,
    name: str,
    prices: list[tuple[date, str]],
) -> Asset:
    """Ten shares bought on the first date at its price, then valued at each one."""
    asset = Asset(
        id=uuid.uuid4(),
        user_id=user.id,
        workspace_id=workspace.id,
        name=name,
        type="stock",
        currency="BRL",
        valuation_method="market_price",
    )
    session.add(asset)
    await session.flush()
    session.add(
        AssetTransaction(
            asset_id=asset.id,
            workspace_id=workspace.id,
            kind="buy",
            quantity=Decimal("10"),
            price=Decimal(prices[0][1]),
            date=prices[0][0],
        )
    )
    for when, price in prices:
        session.add(
            AssetValue(
                asset_id=asset.id,
                workspace_id=workspace.id,
                amount=Decimal(price) * 10,
                price=Decimal(price),
                date=when,
                source="market",
            )
        )
    return asset


@pytest.mark.asyncio
async def test_max_period_starts_at_the_first_trade(
    session: AsyncSession, test_user: User, test_workspace
):
    """Bought at 10, worth 40 when 5Y starts and 30 today: 5Y is -25%, while
    Max counts from the purchase, +200%, as the broker's return on cost does."""
    end = date(2026, 12, 1)
    bought = date(2019, 6, 3)
    await _stock_bought_at(
        session,
        test_user,
        test_workspace,
        "Long held",
        [(bought, "10"), (date(2021, 12, 1), "40"), (end, "30")],
    )
    await session.commit()

    five_years = await get_portfolio_performance_multi(
        session, test_workspace.id, test_user.id, "BRL", [], "5y", end_date=end
    )
    since_start = await get_portfolio_performance_multi(
        session, test_workspace.id, test_user.id, "BRL", [], "max", end_date=end
    )

    assert five_years.portfolio_return == pytest.approx(-25.0)
    assert since_start.period == "max"
    assert since_start.start_date == bought - timedelta(days=1)
    assert since_start.portfolio_return == pytest.approx(200.0)


@pytest.mark.asyncio
async def test_max_period_starts_at_the_first_trade_of_the_selected_holding(
    session: AsyncSession, test_user: User, test_workspace
):
    end = date(2026, 12, 1)
    await _stock_bought_at(
        session,
        test_user,
        test_workspace,
        "Older",
        [(date(2018, 3, 1), "10"), (end, "20")],
    )
    later_buy = date(2024, 5, 6)
    later = await _stock_bought_at(
        session,
        test_user,
        test_workspace,
        "Newer",
        [(later_buy, "50"), (end, "60")],
    )
    await session.commit()

    result = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        [],
        "max",
        asset_ids=[later.id],
        end_date=end,
    )

    assert result.start_date == later_buy - timedelta(days=1)
    assert result.portfolio_return == pytest.approx(20.0)


@pytest.mark.asyncio
async def test_max_period_with_one_valuation_is_dated_from_it(
    session: AsyncSession, test_user: User, test_workspace
):
    end = date(2026, 4, 1)
    only_value = date(2026, 1, 1)
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Just added",
        type="fund",
        currency="BRL",
        valuation_method="manual",
    )
    session.add(asset)
    await session.flush()
    session.add(
        AssetValue(
            asset_id=asset.id,
            workspace_id=test_workspace.id,
            amount=Decimal("100"),
            date=only_value,
            source="manual",
        )
    )
    await session.commit()

    result = await get_portfolio_performance_multi(
        session, test_workspace.id, test_user.id, "BRL", [], "max", end_date=end
    )

    assert result.start_date == only_value
    assert result.portfolio_return is None


@pytest.mark.asyncio
async def test_max_period_of_a_manual_holding_starts_at_its_purchase_cost(
    session: AsyncSession, test_user: User, test_workspace
):
    """No trades, but a purchase price and date: Max opens at that cost, the
    same opening the longest preset already uses, so it reads as return on cost."""
    end = date(2026, 4, 1)
    bought = date(2026, 1, 1)
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Manual fund",
        type="fund",
        currency="BRL",
        valuation_method="manual",
        purchase_date=bought,
        purchase_price=Decimal("100"),
    )
    session.add(asset)
    await session.flush()
    session.add_all(
        [
            AssetValue(
                asset_id=asset.id,
                workspace_id=test_workspace.id,
                amount=Decimal(amount),
                date=when,
                source="manual",
            )
            for when, amount in ((date(2026, 3, 1), "120"), (end, "132"))
        ]
    )
    await session.commit()

    since_start, five_years = [
        await get_portfolio_performance_multi(
            session, test_workspace.id, test_user.id, "BRL", [], period, end_date=end
        )
        for period in ("max", "5y")
    ]

    assert since_start.start_date == five_years.start_date == bought
    assert since_start.portfolio_return == pytest.approx(32.0)
    assert five_years.portfolio_return == pytest.approx(32.0)


@pytest.mark.asyncio
async def test_max_period_asks_the_benchmark_source_from_the_start_of_a_year(
    session: AsyncSession, test_user: User, test_workspace
):
    """The source gets a calendar bound, not the day the portfolio began."""

    class RecordingProvider(FakeHistoryProvider):
        def __init__(self, points: list[BenchmarkHistoryPoint]) -> None:
            super().__init__(points)
            self.starts: list[date] = []

        async def history(self, provider_name, symbol, start_date, end_date):
            self.starts.append(start_date)
            return await super().history(provider_name, symbol, start_date, end_date)

    end = date(2026, 12, 1)
    bought = date(2019, 6, 3)
    await _stock_bought_at(
        session, test_user, test_workspace, "Long held", [(bought, "10"), (end, "30")]
    )
    await session.commit()
    provider = RecordingProvider(
        [BenchmarkHistoryPoint(date(2019, 1, 2), 100.0), BenchmarkHistoryPoint(end, 150.0)]
    )

    result = await get_portfolio_performance_multi(
        session,
        test_workspace.id,
        test_user.id,
        "BRL",
        [("yahoo", "^TEST")],
        "max",
        end_date=end,
        provider=provider,  # type: ignore[arg-type]
    )

    assert provider.starts == [date(2019, 1, 1)]
    assert result.start_date == bought - timedelta(days=1)
    assert result.portfolio_return == pytest.approx(200.0)
    assert result.benchmark_return == pytest.approx(50.0)
