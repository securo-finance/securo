"""Payouts in performance (issue #2457, ADR 0100).

A payout is money that left the holding on its ex-date, so a price that drops
by it is no loss. Every expected figure is worked out by hand.
"""

import uuid
from datetime import date, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.asset import Asset
from app.models.asset_income import AssetIncome
from app.models.asset_transaction import AssetTransaction
from app.models.asset_value import AssetValue
from app.models.fx_rate import FxRate
from app.models.transaction import Transaction
from app.providers.benchmark import BenchmarkHistoryPoint
from app.schemas.asset import PortfolioPerformanceRead
from app.services import asset_service
from app.services.portfolio_invested_service import get_invested_capital
from app.services.portfolio_performance_service import get_portfolio_performance_multi
from tests.test_market_price_day import close, quote

END = date.today()
D0 = END - timedelta(days=40)


def day(offset: int) -> date:
    return D0 + timedelta(days=offset)


@pytest_asyncio.fixture
async def book(session: AsyncSession, test_user, test_workspace):
    return Book(session, test_user, test_workspace)


class Book:
    def __init__(self, session, user, workspace):
        self.session, self.user, self.workspace = session, user, workspace

    async def add(self, *rows):
        self.session.add_all(rows)
        await self.session.commit()

    async def asset(self, name: str, **extra) -> Asset:
        fields = {"currency": "BRL", "valuation_method": "market_price", "type": "stock", **extra}
        asset = Asset(
            id=uuid.uuid4(),
            user_id=self.user.id,
            workspace_id=self.workspace.id,
            name=name,
            **fields,
        )
        await self.add(asset)
        return asset

    async def stock(self, name: str, prices: dict[int, str], quantity: str = "100") -> Asset:
        """Bought on day 0 at the first price, then valued at each close."""
        asset = await self.asset(name, ticker=name)
        await self.trade(asset, "buy", 0, quantity, prices[0])
        await self.closes(asset, prices)
        return asset

    async def closes(self, asset: Asset, prices: dict[int, str]) -> None:
        await self.add(*(
            AssetValue(asset_id=asset.id, workspace_id=self.workspace.id, amount=Decimal(price) * 100,
                       price=Decimal(price), date=day(offset), source="market")
            for offset, price in prices.items()
        ))

    async def values(self, asset: Asset, amounts: dict[int, str], source: str = "sync") -> None:
        await self.add(*(
            AssetValue(asset_id=asset.id, workspace_id=self.workspace.id, amount=Decimal(amount),
                       date=day(offset), source=source)
            for offset, amount in amounts.items()
        ))

    async def trade(self, asset: Asset, kind: str, offset: int, quantity: str, price: str, fee: str = "0"):
        await self.add(AssetTransaction(
            asset_id=asset.id, workspace_id=self.workspace.id, kind=kind, quantity=Decimal(quantity),
            price=Decimal(price), fee=Decimal(fee), date=day(offset),
        ))

    async def pay(self, asset: Asset, amount: str, *, on: int, ex: int | None = None, **extra) -> AssetIncome:
        fields = {"income_type": "dividend", "currency": asset.currency, **extra}
        income = AssetIncome(
            workspace_id=self.workspace.id, asset_id=asset.id, amount=Decimal(amount),
            date=day(on), ex_date=None if ex is None else day(ex), **fields,
        )
        await self.add(income)
        return income

    async def pay_by_credit(self, asset: Asset, account, amount: str, *, on: int, ex: int | None = None, **credit):
        tx = Transaction(
            id=uuid.uuid4(), user_id=self.user.id, workspace_id=self.workspace.id, account_id=account.id,
            description="DIVIDENDO", amount=Decimal(amount), currency="BRL", date=day(on), type="credit",
            source="manual", **credit,
        )
        await self.add(tx)
        await self.add(AssetIncome(
            workspace_id=self.workspace.id, asset_id=asset.id, income_type="dividend", currency="BRL",
            amount=Decimal(amount), cash_transaction_id=tx.id, cash_amount=Decimal(amount),
            ex_date=None if ex is None else day(ex),
        ))

    async def bond(self, amounts: dict[int, str]) -> Asset:
        """Synced as a balance, with no share count and no trades."""
        bond = await self.asset(
            "Bond", valuation_method="manual", source="pluggy", type="fixed_income",
            external_metadata={"type": "FIXED_INCOME"},
        )
        await self.values(bond, amounts)
        return bond

    async def performance(
        self, start: int | None = None, end: int | None = None, **extra
    ) -> PortfolioPerformanceRead:
        return await get_portfolio_performance_multi(
            self.session, self.workspace.id, self.user.id, "BRL", extra.pop("benchmarks", []), "3m",
            start_date=None if start is None else day(start), end_date=END if end is None else day(end), include_holdings=True, **extra,
        )


def holding(result: PortfolioPerformanceRead, name: str):
    return next(item for item in result.holdings if item.name == name)


def assert_adds_up(result: PortfolioPerformanceRead):
    assert sum(item.contribution_pct or 0.0 for item in result.holdings) == pytest.approx(
        result.portfolio_return, abs=1e-4
    )


pytestmark = pytest.mark.asyncio


async def test_a_price_that_drops_by_its_payout_is_no_loss(book):
    acme = await book.stock("ACME", {0: "10", 5: "9.5", 7: "9.5"})
    await book.stock("FLAT", {0: "10", 5: "10"})
    before = await book.performance()
    assert before.portfolio_return == pytest.approx(-2.5)

    await book.pay(acme, "50", on=30, ex=5)
    result = await book.performance()
    assert result.portfolio_return == pytest.approx(0.0, abs=1e-6)
    assert [point.portfolio for point in result.points] == pytest.approx([0.0] * len(result.points), abs=1e-6)
    assert holding(result, "ACME").period_return_pct == pytest.approx(0.0, abs=1e-6)
    assert holding(result, "ACME").contribution_pct == pytest.approx(0.0, abs=1e-6)
    assert result.risk is not None and result.risk.max_drawdown == pytest.approx(0.0, abs=1e-6)


@pytest.mark.parametrize("run", ["sweep", "one holding"])
@pytest.mark.parametrize("ex_days_ago, price", [(0, "10"), (1, "9.5")], ids=["on the ex-date", "the day after"])
async def test_a_refresh_before_the_open_keeps_a_payout_with_its_drop(book, run, ex_days_ago, price):
    # 0.50 a share, and the price drops from 10 to 9.50. Before the market
    # opens the latest close is yesterday's: still 10 on the ex-date itself,
    # and 9.50 the day after, which belongs to the ex-date (ADR 0104).
    end = (END - D0).days
    ex, yesterday = end - ex_days_ago, end - 1
    acme = await book.stock("ACME", {0: "10", end - 3: "10"})
    acme.last_price, acme.last_price_on = Decimal("10"), day(end - 3)
    await book.pay(acme, "50", on=end + 20, ex=ex)

    if run == "sweep":
        await asset_service.refresh_all_market_prices(book.session, market_provider=close(price, day(yesterday)))
    else:
        feed = quote(float(price), day(yesterday))
        assert feed.quote is not None
        feed.quote = feed.quote.model_copy(update={"symbol": "ACME", "currency": "BRL"})
        await asset_service.refresh_market_price_asset(book.session, acme, market_provider=feed)
        await book.session.commit()

    stored = await book.session.scalar(
        select(AssetValue.price).where(AssetValue.asset_id == acme.id, AssetValue.date == day(yesterday))
    )
    assert stored == Decimal(price)
    # No gain on the ex-date for a drop still to come, and no loss the day after.
    for cut in (yesterday, end):
        result = await book.performance(end=cut)
        assert [p.portfolio for p in result.points] == pytest.approx([0.0] * len(result.points), abs=1e-6)
        assert holding(result, "ACME").period_return_pct == pytest.approx(0.0, abs=1e-6)


async def test_a_payout_is_a_return_on_top_of_the_price(book):
    acme = await book.stock("ACME", {0: "10", 5: "10", 10: "11"})
    await book.stock("FLAT", {0: "10", 5: "10", 10: "10"}, quantity="300")
    await book.pay(acme, "50", on=5)
    result = await book.performance()
    # 5% on the payout, then 10% on the price.
    assert holding(result, "ACME").period_return_pct == pytest.approx(15.5)
    assert result.portfolio_return == pytest.approx((4050 / 4000 * 4100 / 4000 - 1) * 100)
    assert holding(result, "FLAT").contribution_pct == pytest.approx(0.0, abs=1e-6)
    assert_adds_up(result)


@pytest.mark.parametrize("kind", ["dividend", "return_of_capital"])
async def test_several_payouts_in_a_day_and_capital_returned_count_gross(book, kind):
    acme = await book.stock("ACME", {0: "10", 5: "9"})
    await book.pay(acme, "60", on=5, tax_withheld=Decimal("9"))
    await book.pay(acme, "40", on=5, income_type=kind)
    result = await book.performance()
    assert result.portfolio_return == pytest.approx(0.0, abs=1e-6)


@pytest.mark.parametrize(
    "kind, quantity, held_after",
    [("buy", "100", "200"), ("sell", "50", "50"), ("sell", "100", "0")],
)
async def test_a_payout_on_a_trade_day_belongs_to_the_units_held_before(book, kind, quantity, held_after):
    acme = await book.stock("ACME", {0: "10", 4: "10"})
    await book.stock("FLAT", {0: "10", 5: "10"})
    await book.trade(acme, kind, 5, quantity, "9.5")
    if held_after != "0":
        await book.closes(acme, {5: "9.5"})
    await book.pay(acme, "50", on=5)
    result = await book.performance()
    assert result.portfolio_return == pytest.approx(0.0, abs=1e-6)
    assert holding(result, "ACME").period_return_pct == pytest.approx(0.0, abs=1e-6)
    assert holding(result, "ACME").contribution_pct == pytest.approx(0.0, abs=1e-6)
    money = await book.performance(method="mwr")
    assert money.portfolio_return == pytest.approx(0.0, abs=1e-6)


async def test_the_ex_date_decides_the_period(book):
    acme = await book.stock("ACME", {0: "10", 5: "9.5", 20: "9.5", 25: "9.025"})
    # Out of the price before the period opened, paid inside it.
    await book.pay(acme, "50", on=20, ex=5)
    result = await book.performance(start=10)
    assert result.portfolio_return == pytest.approx(-5.0)
    # Out of the price inside the period, paid after it ends.
    await book.pay(acme, "47.5", on=60, ex=25)
    result = await book.performance(start=10)
    assert result.portfolio_return == pytest.approx(0.0, abs=1e-6)


async def test_a_payout_before_the_first_valuation_is_left_out(book):
    acme = await book.asset("ACME", valuation_method="manual")
    await book.values(acme, {10: "1000", 20: "1000"}, source="manual")
    await book.pay(acme, "50", on=5)
    result = await book.performance()
    assert result.portfolio_return == pytest.approx(0.0, abs=1e-6)


async def test_a_payout_received_after_the_sale_counts_when_the_holding_left(book):
    acme = await book.stock("ACME", {0: "10", 4: "10"})
    await book.stock("FLAT", {0: "10", 10: "10"})
    await book.trade(acme, "sell", 5, "100", "9.5")
    await book.pay(acme, "50", on=20)
    result = await book.performance()
    assert result.portfolio_return == pytest.approx(0.0, abs=1e-6)
    assert holding(result, "ACME").period_return_pct == pytest.approx(0.0, abs=1e-6)
    # Sold before the period: the payout belongs to the time it was held.
    later = await book.performance(start=10)
    assert later.portfolio_return == pytest.approx(0.0, abs=1e-6)


async def test_a_holding_sold_by_hand_keeps_its_last_payout(book):
    acme = await book.asset(
        "ACME", valuation_method="manual", purchase_date=day(0), purchase_price=Decimal("1000"),
        sell_date=day(10), sell_price=Decimal("950"),
    )
    await book.values(acme, {0: "1000", 5: "1000"}, source="manual")
    await book.pay(acme, "50", on=20)
    result = await book.performance()
    assert result.portfolio_return == pytest.approx(0.0, abs=1e-6)


async def test_a_payout_dated_when_nothing_is_priced_waits_for_the_next_price(book):
    acme = await book.stock("ACME", {0: "10", 5: "10", 8: "9.5"})
    await book.pay(acme, "50", on=6)
    result = await book.performance()
    assert [point.portfolio for point in result.points] == pytest.approx([0.0] * len(result.points), abs=1e-6)


async def test_a_holding_valued_now_and_then_counts_its_payout_on_its_date(book):
    flat = await book.asset("Apartment", valuation_method="manual", type="real_estate")
    await book.values(flat, {0: "1000", 30: "1000"}, source="manual")
    await book.pay(flat, "10", on=10, income_type="other")
    result = await book.performance()
    by_date = {point.date: point.portfolio for point in result.points}
    assert by_date[day(10)] == pytest.approx(1.0)
    assert result.portfolio_return == pytest.approx(1.0)


async def test_a_balance_that_already_dropped_as_a_redemption_is_not_counted_twice(book):
    bond = await book.bond({0: "1000", 9: "1050", 11: "1001"})
    # The coupon of 50 took the balance down by 49: 1 more was earned.
    await book.pay(bond, "50", on=10, income_type="interest")
    result = await book.performance()
    assert result.portfolio_return == pytest.approx((1.05 * (1051 / 1050) - 1) * 100)


@pytest.mark.parametrize(
    "credit, ex, counts",
    [
        ({"status": "posted"}, None, True),
        ({"status": "pending"}, None, False),
        ({"status": "pending"}, 5, True),
        ({"status": "posted", "is_ignored": True}, 5, False),
    ],
)
async def test_a_linked_payout_counts_from_its_ex_date_or_once_received(book, test_account, credit, ex, counts):
    acme = await book.stock("ACME", {0: "10", 5: "9.5"})
    await book.pay_by_credit(acme, test_account, "50", on=5, ex=ex, **credit)
    result = await book.performance()
    assert result.portfolio_return == pytest.approx(0.0 if counts else -5.0, abs=1e-6)
    read = await asset_service.get_asset(book.session, acme.id, book.workspace.id)
    assert read is not None
    assert read.payout_total == (50.0 if counts else None)


async def test_a_payout_in_a_currency_with_no_rate_is_left_out_and_named(book):
    acme = await book.stock("ACME", {0: "10", 5: "10"})
    await book.pay(acme, "50", on=5, currency="CHF")
    result = await book.performance()
    assert result.portfolio_return == pytest.approx(0.0, abs=1e-6)
    assert result.unconverted_payout_currencies == ["CHF"]


async def test_a_foreign_payout_converts_at_the_rate_of_the_day_it_counts(book):
    book.session.add_all([
        FxRate(base_currency="USD", quote_currency="BRL", date=day(0), rate=Decimal("5"), source="test"),
        FxRate(base_currency="USD", quote_currency="BRL", date=day(5), rate=Decimal("6"), source="test"),
    ])
    acme = await book.asset("ACME", ticker="ACME", currency="USD")
    await book.trade(acme, "buy", 0, "100", "10")
    await book.closes(acme, {0: "10", 5: "9.5"})
    await book.pay(acme, "50", on=5)
    result = await book.performance()
    # Only the currency moved: 5000 to 5700 + 300.
    assert result.portfolio_return == pytest.approx(20.0)


async def test_the_money_weighted_benchmark_takes_the_payout_out_too(book):
    acme = await book.stock("ACME", {0: "10", 5: "9.5"})
    await book.pay(acme, "50", on=5)

    class Flat:
        async def history(self, provider, symbol, start_date, end_date):
            return [BenchmarkHistoryPoint(date=day(offset), value=100.0, currency="BRL") for offset in (-1, 0, 5, 30)]

    result = await book.performance(method="mwr", benchmarks=[("yahoo", "FLAT")], provider=Flat())
    assert result.portfolio_return == pytest.approx(0.0, abs=1e-6)
    assert result.benchmarks[0].benchmark_return == pytest.approx(0.0, abs=1e-6)
    assert result.money_weighted is not None
    moved = result.money_weighted.benchmark_flows["yahoo:FLAT"]
    assert sum(taken_out for _, taken_out in moved) == pytest.approx(50.0)


async def test_the_invested_line_never_sees_a_payout(book):
    acme = await book.stock("ACME", {0: "10", 5: "9.5"})
    await book.pay(acme, "50", on=5)
    points = await get_invested_capital(book.session, book.workspace.id, book.user.id)
    assert [point["amount"] for point in points] == [1000.0]


async def test_an_archived_holding_and_another_workspace_stay_out(book, test_user):
    acme = await book.stock("ACME", {0: "10", 5: "10"})
    gone = await book.stock("GONE", {0: "10", 5: "10"})
    gone.is_archived = True
    await book.pay(gone, "500", on=5)
    await book.add(AssetIncome(
        workspace_id=uuid.uuid4(), asset_id=acme.id, income_type="dividend", currency="BRL",
        amount=Decimal("500"), date=day(5),
    ))
    result = await book.performance()
    assert result.portfolio_return == pytest.approx(0.0, abs=1e-6)


async def test_the_holding_carries_its_payouts_and_yield_on_cost(book):
    acme = await book.stock("ACME", {0: "10", 5: "9.5"})
    acme.purchase_price = Decimal("1000")
    await book.pay(acme, "50", on=5, tax_withheld=Decimal("7.5"))
    await book.pay(acme, "20", on=6, income_type="return_of_capital")
    await book.add(AssetIncome(
        workspace_id=book.workspace.id, asset_id=acme.id, income_type="dividend", currency="BRL",
        amount=Decimal("30"), date=END - timedelta(days=500),
    ))
    read = await asset_service.get_asset(book.session, acme.id, book.workspace.id)
    assert read is not None
    # All of it belongs to the total return; the yield is a year of income.
    assert read.payout_total == 100.0
    assert read.yield_on_cost == pytest.approx(5.0)


async def test_payouts_are_read_in_one_query_for_all_holdings(book):
    for index in range(4):
        stock = await book.stock(f"B{index}", {0: "10", 5: "10"})
        await book.pay(stock, "10", on=5)
    seen: list[str] = []
    bind = book.session.get_bind()

    def record(conn, cursor, statement, *rest):
        if "FROM asset_incomes" in statement:
            seen.append(statement)

    event.listen(bind, "before_cursor_execute", record)
    try:
        await asset_service.get_assets(book.session, book.workspace.id)
        assert len(seen) == 1
        await book.performance()
        assert len(seen) == 2
    finally:
        event.remove(bind, "before_cursor_execute", record)


@pytest.mark.parametrize("shown_by", ["price", "sale"])
@pytest.mark.parametrize("start, end", [(None, None), (None, 6), (None, 7), (6, 20), (7, 20)])
async def test_no_period_parts_a_payout_from_the_price_that_shows_it(book, shown_by, start, end):
    prices = {0: "10", 5: "10", 6: "10", 7: "10"}
    await book.stock("FLAT", {**prices, 8: "10", 20: "10"})
    if shown_by == "price":
        acme = await book.stock("ACME", {0: "10", 5: "10", 8: "9.5"})
    else:
        acme = await book.stock("ACME", {0: "10", 5: "10"})
        await book.trade(acme, "sell", 8, "100", "9.5")
    await book.pay(acme, "50", on=6)
    result = await book.performance(start=start, end=end)
    assert result.portfolio_return == pytest.approx(0.0, abs=1e-6)


async def test_a_payout_waits_a_week_for_a_price_still_to_come(book):
    today = (END - D0).days
    acme = await book.stock("ACME", {0: "10", today - 1: "10"})
    await book.pay(acme, "50", on=today)
    assert (await book.performance()).portfolio_return == pytest.approx(0.0, abs=1e-6)
    await book.closes(acme, {today: "9.5"})
    assert (await book.performance()).portfolio_return == pytest.approx(0.0, abs=1e-6)


@pytest.mark.parametrize("paid, dropped", [(11, 9), (9, 12)])
@pytest.mark.parametrize("start, end", [(None, None), (10, None), (None, 10)])
async def test_a_balance_drop_meets_its_payout_whatever_the_period(book, paid, dropped, start, end):
    bond = await book.bond({
        offset: "1000" if offset < dropped else "950" for offset in (0, 8, 9, 10, 11, 12, 20)
    })
    await book.pay(bond, "50", on=paid, income_type="interest")
    result = await book.performance(start=start, end=end)
    assert result.portfolio_return == pytest.approx(0.0, abs=1e-6)


async def test_a_payout_waits_for_a_balance_that_has_not_dropped_yet(book):
    today = (END - D0).days
    bond = await book.bond({0: "1000", today: "1000"})
    await book.pay(bond, "50", on=today, income_type="interest")
    assert (await book.performance()).portfolio_return == pytest.approx(0.0, abs=1e-6)


@pytest.mark.parametrize("start, end", [(None, None), (None, 9), (None, 12), (6, None)])
async def test_a_payout_between_a_sale_and_a_late_shown_purchase_is_the_sale_s(book, start, end):
    await book.stock("FLAT", {offset: "10" for offset in (0, 4, 5, 9, 12, 13, 20)})
    acme = await book.asset("ACME", valuation_method="manual", source="pluggy")
    await book.trade(acme, "buy", 0, "100", "10")
    await book.trade(acme, "sell", 5, "100", "9.5")
    await book.trade(acme, "buy", 10, "100", "10")
    await book.add(*(
        AssetValue(asset_id=acme.id, workspace_id=book.workspace.id, amount=Decimal("1000"),
                   price=Decimal("10"), date=day(offset), source="sync")
        for offset in (0, 4, 13, 20)
    ))
    await book.values(acme, {5: "0"})
    await book.pay(acme, "50", on=8)
    result = await book.performance(start=start, end=end)
    assert result.portfolio_return == pytest.approx(0.0, abs=1e-6)


async def test_a_balance_not_yet_lower_does_not_end_the_wait_for_its_drop(book):
    """A drop within a week of the payout is its own, so a balance that has
    not dropped yet must not turn the payout into a gain for a few days."""
    today = (END - D0).days
    bond = await book.bond({0: "1000", today - 4: "1000", today - 2: "1000"})
    await book.pay(bond, "50", on=today - 3, income_type="interest")
    assert (await book.performance()).portfolio_return == pytest.approx(0.0, abs=1e-6)
    await book.values(bond, {today: "950"})
    assert (await book.performance()).portfolio_return == pytest.approx(0.0, abs=1e-6)


async def test_one_share_count_does_not_hide_the_other_balance_drops(book):
    bond = await book.bond({5: "1000", 10: "950"})
    await book.add(AssetValue(
        asset_id=bond.id, workspace_id=book.workspace.id, amount=Decimal("1000"),
        price=Decimal("100"), date=day(0), source="sync",
    ))
    await book.pay(bond, "50", on=10, income_type="interest")
    result = await book.performance()
    assert result.portfolio_return == pytest.approx(0.0, abs=1e-6)


async def test_free_shares_on_the_ex_date_leave_the_payout_alone(book):
    acme = await book.stock("ACME", {0: "10", 4: "10"})
    await book.trade(acme, "buy", 5, "100", "0")
    await book.values(acme, {5: "950"}, source="market")
    await book.pay(acme, "50", on=5)
    result = await book.performance()
    assert result.portfolio_return == pytest.approx(0.0, abs=1e-6)


async def test_no_yield_on_cost_when_units_were_sold_in_the_year(book):
    acme = await book.stock("ACME", {0: "10", 5: "10"})
    acme.purchase_price = Decimal("100")
    await book.pay(acme, "50", on=5)
    await book.trade(acme, "sell", 6, "90", "10")
    read = await asset_service.get_asset(book.session, acme.id, book.workspace.id)
    assert read is not None
    assert read.payout_total == 50.0
    assert read.yield_on_cost is None


async def test_the_holding_total_converts_a_payout_on_its_ex_date(book):
    book.session.add_all([
        FxRate(base_currency="USD", quote_currency="BRL", date=day(5), rate=Decimal("5"), source="test"),
        FxRate(base_currency="USD", quote_currency="BRL", date=day(20), rate=Decimal("10"), source="test"),
    ])
    acme = await book.stock("ACME", {0: "10", 5: "10"})
    await book.pay(acme, "10", on=20, ex=5, currency="USD")
    read = await asset_service.get_asset(book.session, acme.id, book.workspace.id)
    assert read is not None and read.payout_total == 50.0


@pytest.mark.parametrize("mistyped", [date(1, 1, 1), date(202, 11, 3)])
async def test_a_mistyped_year_leaves_the_payout_out(book, mistyped):
    acme = await book.stock("ACME", {0: "10", 5: "10"})
    await book.add(AssetIncome(
        workspace_id=book.workspace.id, asset_id=acme.id, income_type="dividend", currency="BRL",
        amount=Decimal("50"), date=mistyped,
    ))
    result = await book.performance()
    assert result.portfolio_return == pytest.approx(0.0, abs=1e-6)


@pytest.mark.parametrize("end", [8, 10, 19, 20, None])
async def test_a_payout_of_units_bought_back_stays_out_of_the_period_they_were_sold_in(book, end):
    acme = await book.stock("ACME", {offset: "10" for offset in (0, 7, 8)})
    await book.stock("FLAT", {offset: "10" for offset in (0, 7, 8, 10, 19, 20, 25)})
    await book.trade(acme, "sell", 8, "100", "10")
    await book.trade(acme, "buy", 20, "100", "10")
    await book.closes(acme, {20: "10", 25: "10"})
    await book.pay(acme, "50", on=25)
    result = await book.performance(end=end)
    assert result.portfolio_return == pytest.approx(0.0 if end else 2.5, abs=1e-6)


@pytest.mark.parametrize(
    "amounts, paid",
    [
        # A small dip next to the real drop, and a coupon that left in two steps.
        ({0: "1000", 9: "1000", 10: "999", 12: "949"}, 10),
        ({0: "1000", 9: "1000", 10: "970", 11: "950"}, 10),
        # Not synced for longer than a week around the payment.
        ({0: "1000", 5: "1000", 19: "950"}, 10),
    ],
)
async def test_a_payout_explains_every_drop_it_may_have_caused(book, amounts, paid):
    bond = await book.bond(amounts)
    await book.pay(bond, "50", on=paid, income_type="interest")
    result = await book.performance()
    assert result.portfolio_return == pytest.approx(0.0, abs=1e-6)


@pytest.mark.parametrize("start, end, expected", [(None, None, 20), (None, 12, 0), (10, None, 20), (12, None, 20)])
async def test_a_drop_explains_one_payout_only_whatever_the_period(book, start, end, expected):
    bond = await book.bond({0: "1000", 8: "1000", 10: "950", 12: "950", 20: "950"})
    await book.pay(bond, "50", on=10, income_type="interest")
    await book.pay(bond, "20", on=14, income_type="interest")
    result = await book.performance(start=start, end=end)
    assert result.portfolio_return == pytest.approx(expected / 950 * 100, abs=1e-6)


async def test_the_part_no_drop_covers_yet_waits_too(book):
    today = (END - D0).days
    bond = await book.bond({0: "1000", today - 1: "1000", today: "999"})
    await book.pay(bond, "50", on=today, income_type="interest")
    assert (await book.performance()).portfolio_return == pytest.approx(0.0, abs=1e-6)


async def test_a_payout_waits_for_the_next_balance_of_a_stopped_connection(book):
    bond = await book.bond({0: "1000", 5: "1000"})
    await book.pay(bond, "50", on=10, income_type="interest")
    assert (await book.performance()).portfolio_return == pytest.approx(0.0, abs=1e-6)
    # It came, and not lower: the interest was on top.
    await book.values(bond, {25: "1000"})
    assert (await book.performance()).portfolio_return == pytest.approx(5.0)


@pytest.mark.parametrize("ago", [0, 3, 7, 8])
async def test_a_balance_with_a_share_count_does_not_wait(book, ago):
    today = (END - D0).days
    bond = await book.bond({})
    await book.add(*(
        AssetValue(asset_id=bond.id, workspace_id=book.workspace.id, amount=Decimal(price) * 10,
                   price=Decimal(price), date=day(offset), source="sync")
        for offset, price in {0: "100", today - ago - 1: "100", today - ago: "95"}.items()
    ))
    await book.pay(bond, "50", on=today - ago, income_type="interest")
    result = await book.performance()
    assert result.portfolio_return == pytest.approx(0.0, abs=1e-6)


@pytest.mark.parametrize("paid", [8, 10, 11, 12, 20])
@pytest.mark.parametrize("start, end", [(None, None), (None, 9), (None, 10), (None, 11), (10, None), (11, None)])
async def test_a_sale_price_and_the_payout_it_is_short_of_share_a_day(book, paid, start, end):
    await book.stock("FLAT", {offset: "10" for offset in (0, 9, 10, 11, 20)})
    acme = await book.asset(
        "ACME", valuation_method="manual", purchase_date=day(0), purchase_price=Decimal("1000"),
        sell_date=day(10), sell_price=Decimal("950"),
    )
    await book.values(acme, {0: "1000", 5: "1000"}, source="manual")
    await book.pay(acme, "50", on=paid)
    result = await book.performance(start=start, end=end)
    assert result.portfolio_return == pytest.approx(0.0, abs=1e-6)


@pytest.mark.parametrize("first", [9, 20])
@pytest.mark.parametrize("start, end", [(None, None), (None, 5), (None, 7), (6, None)])
async def test_a_synced_holding_is_priced_by_its_trades_until_its_first_valuation(book, first, start, end):
    await book.stock("FLAT", {offset: "10" for offset in (0, 5, 6, 7, 9, 20)})
    acme = await book.asset("ACME", valuation_method="manual", source="pluggy")
    await book.trade(acme, "buy", 0, "100", "10")
    await book.trade(acme, "buy", 5, "100", "9.5")
    await book.add(*(
        AssetValue(asset_id=acme.id, workspace_id=book.workspace.id, amount=Decimal("1900"),
                   price=Decimal("9.5"), date=day(offset), source="sync")
        for offset in (first, 30)
    ))
    await book.pay(acme, "50", on=3)
    result = await book.performance(start=start, end=end)
    assert result.portfolio_return == pytest.approx(0.0, abs=1e-6)


async def test_the_last_interest_of_a_withdrawn_bond_is_in_the_balance_that_left(book):
    bond = await book.bond({0: "1000", 9: "1050"})
    bond.sell_date = day(10)
    await book.pay(bond, "50", on=10, income_type="interest")
    result = await book.performance()
    assert result.portfolio_return == pytest.approx(5.0)


@pytest.mark.parametrize("start, end", [(None, None), (None, 4), (4, None), (5, None)])
async def test_a_synced_holding_never_valued_is_priced_by_its_trades(book, start, end):
    await book.stock("FLAT", {offset: "10" for offset in (0, 3, 4, 5, 20)})
    acme = await book.asset("ACME", valuation_method="manual", source="pluggy")
    await book.trade(acme, "buy", 0, "100", "10")
    await book.trade(acme, "sell", 5, "50", "9.5")
    await book.trade(acme, "sell", 20, "50", "9.5")
    await book.pay(acme, "50", on=3)
    result = await book.performance(start=start, end=end)
    assert result.portfolio_return == pytest.approx(0.0, abs=1e-6)


@pytest.mark.parametrize("sold_before", [False, True])
async def test_a_payout_before_a_late_purchase_shows_counts_with_it(book, sold_before):
    """Shown at the lower price already: the payout is what it lost."""
    await book.stock("FLAT", {offset: "10" for offset in (0, 5, 10, 13, 20)})
    acme = await book.asset("ACME", valuation_method="manual", source="pluggy")
    shown = {13: "9.5", 20: "9.5"}
    if sold_before:
        await book.trade(acme, "buy", 0, "100", "10")
        await book.trade(acme, "sell", 5, "100", "10")
        shown = {0: "10", 4: "10", **shown}
        await book.values(acme, {5: "0"})
    await book.trade(acme, "buy", 10, "100", "10")
    await book.add(*(
        AssetValue(asset_id=acme.id, workspace_id=book.workspace.id, amount=Decimal(price) * 100,
                   price=Decimal(price), date=day(offset), source="sync")
        for offset, price in shown.items()
    ))
    await book.pay(acme, "50", on=12)
    # Also periods that end before the valuation that shows the purchase.
    for start, end in [(None, None), (None, 12), (None, 13), (11, None), (11, 12)]:
        result = await book.performance(start=start, end=end)
        assert result.portfolio_return == pytest.approx(0.0, abs=1e-6), (start, end)


@pytest.mark.parametrize("start, end, expected", [(None, None, 20), (None, 12, 0), (12, None, 20)])
async def test_what_a_drop_leaves_uncovered_counts_on_its_day(book, start, end, expected):
    bond = await book.bond({0: "1000", 9: "1000", 12: "1000", 14: "970", 20: "970"})
    await book.pay(bond, "50", on=10, income_type="interest")
    result = await book.performance(start=start, end=end)
    assert result.portfolio_return == pytest.approx(expected / 1000 * 100, abs=1e-6)


async def test_the_drop_the_next_balance_shows_comes_before_a_nearer_one(book):
    # 60 paid, 50 of it in the two drops: the other 10 counts with the drop
    # of day 19, the first balance after the payment, not with that of day 9.
    bond = await book.bond({0: "1000", 8: "1000", 9: "990", 19: "950", 25: "950"})
    await book.pay(bond, "60", on=10, income_type="interest")
    assert (await book.performance(end=12)).portfolio_return == pytest.approx(0.0, abs=1e-6)
    assert (await book.performance()).portfolio_return == pytest.approx(10 / 990 * 100)


# (day, amount, unit price, gross) of a bond that fell 1000 -> 950 before its
# unit price was kept. Only the gross value falls later, or the unit price does.
TAX_FALLS = [(0, "1000", None, None), (5, "950", None, None),
             (10, "1077.50", "107.75", "1100"), (20, "1079.20", "107.92", "1099")]
PRICE_FALLS = [(0, "1000", None, None), (5, "950", None, None),
               (10, "1077.50", "107.75", "1100"), (20, "1066.70", "106.67", "1089")]


async def bond_with_unit_prices(book, snapshots) -> Asset:
    bond = await book.bond({})
    await book.add(*(
        AssetValue(asset_id=bond.id, workspace_id=book.workspace.id, amount=Decimal(amount),
                   price=price and Decimal(price), gross_amount=gross and Decimal(gross),
                   date=day(offset), source="sync")
        for offset, amount, price, gross in snapshots
    ))
    return bond


@pytest.mark.asyncio
@pytest.mark.parametrize("snapshots, invested, returned", [
    # Money left: 1099 / 950.
    (TAX_FALLS, 950.0, 15.684211),
    # The price moved: 1089 / 1000.
    (PRICE_FALLS, 1000.0, 8.9),
])
async def test_performance_and_invested_read_the_same_old_fall_alike(book, snapshots, invested, returned):
    await bond_with_unit_prices(book, snapshots)

    points = await get_invested_capital(book.session, book.workspace.id, book.user.id, end_date=END)
    result = await book.performance()

    assert points[-1]["amount"] == invested
    assert result.portfolio_return == pytest.approx(returned, abs=1e-3)


@pytest.mark.asyncio
async def test_an_old_fall_reads_the_same_in_a_period_that_ends_before_the_unit_price_falls(book):
    await bond_with_unit_prices(book, PRICE_FALLS)
    result = await book.performance(end=7)
    assert result.portfolio_return == pytest.approx(-5.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("snapshots, returned", [
    # The 50 paid is the 50 that left the balance, so it adds nothing.
    (TAX_FALLS, 0.0),
    # The price fell by 50 and the payout made up for it.
    (PRICE_FALLS, 0.0),
])
async def test_a_payout_meets_an_old_fall_read_as_the_flows_read_it(book, snapshots, returned):
    bond = await bond_with_unit_prices(book, snapshots)
    await book.pay(bond, "50", on=5)
    result = await book.performance(end=7)
    assert result.portfolio_return == pytest.approx(returned)


async def marked_bond(book, latest: dict[int, str]) -> Asset:
    """A bond whose unit price was seen falling, then values with no share count."""
    return await bond_with_unit_prices(book, [
        (0, "1000", "100", None), (2, "990", "99", None), (4, "1000", "100", None),
        *((offset, amount, None, None) for offset, amount in latest.items()),
    ])


@pytest.mark.parametrize("ago", [0, 3, 7, 8])
async def test_a_fall_read_as_the_price_counts_its_payout_at_once(book, ago):
    """No drop will be read from the next balance, so there is none to wait for."""
    today = (END - D0).days
    bond = await marked_bond(book, {today - ago - 1: "1000", today - ago: "950"})
    await book.pay(bond, "50", on=today - ago, income_type="interest")
    assert (await book.performance()).portfolio_return == pytest.approx(0.0, abs=1e-6)


async def test_a_payout_after_the_last_balance_of_a_marked_bond_waits_only_its_week(book):
    today = (END - D0).days
    bond = await marked_bond(book, {today - 20: "1000"})
    await book.pay(bond, "50", on=today - 8, income_type="interest")
    assert (await book.performance()).portfolio_return == pytest.approx(5.0)
    await book.pay(bond, "30", on=today - 7, income_type="interest")
    assert (await book.performance()).portfolio_return == pytest.approx(5.0)


@pytest.mark.parametrize("payouts", [["500"], ["450", "50"]])
async def test_payouts_too_large_for_a_price_move_still_wait_for_the_balance(book, payouts):
    """Together they would leave a balance read as a redemption."""
    today = (END - D0).days
    bond = await marked_bond(book, {today - 1: "1000", today: "1000"})
    for amount in payouts:
        await book.pay(bond, amount, on=today, income_type="interest")
    assert (await book.performance()).portfolio_return == pytest.approx(0.0, abs=1e-6)


@pytest.mark.parametrize("latest, payouts, returned", [
    # The 600 is the redemption, so only the 50 is left to compare.
    ({3: "1000", 1: "400", 0: "350"}, [("600", 1), ("50", 0)], 0.0),
    # Large, but the last balance already shows it: 1000 -> 1400 is the gain.
    ({1: "1400", 0: "1000"}, [("400", 0)], 40.0),
    ({1: "1450", 0: "1000"}, [("450", 0)], 45.0),
    # Together above what a price can move, each already shown.
    ({6: "1000", 4: "900", 2: "800", 0: "700"}, [("100", 4), ("100", 2), ("100", 0)], 0.0),
    # The 500 still waits, the 50 does not wait with it.
    ({2: "1000", 1: "950", 0: "950"}, [("50", 1), ("500", 0)], 0.0),
    # Of the 900, the 450 already shown counts and the rest waits.
    ({1: "1450", 0: "1000"}, [("900", 0)], 45.0),
])
async def test_only_what_no_balance_shows_yet_waits_for_the_next(book, latest, payouts, returned):
    today = (END - D0).days
    bond = await marked_bond(book, {today - ago: amount for ago, amount in latest.items()})
    for amount, ago in payouts:
        await book.pay(bond, amount, on=today - ago, income_type="interest")
    assert (await book.performance()).portfolio_return == pytest.approx(returned, abs=1e-6)


@pytest.mark.parametrize("amounts", [
    ["321.98", "67.47", "10.55"], ["10.55", "67.47", "321.98"],
])
async def test_payouts_of_exactly_what_a_price_can_move_count_in_any_order(book, amounts):
    """In floats the first order adds up to 400.00000000000006."""
    today = (END - D0).days
    bond = await marked_bond(book, {today - 1: "1000", today: "1000"})
    for number, amount in enumerate(amounts):
        # Payouts of a day are read by id.
        await book.pay(bond, amount, on=today, income_type="interest", id=uuid.UUID(int=number + 1))
    assert (await book.performance()).portfolio_return == pytest.approx(40.0)


async def test_a_payout_with_no_rate_is_named_while_it_waits(book):
    """It holds back neither its warning nor a payout already shown."""
    today = (END - D0).days
    bond = await marked_bond(book, {today - 1: "1000", today: "950"})
    await book.pay(bond, "50", on=today, income_type="interest")
    await book.pay(bond, "10", on=today, income_type="interest", currency="XYZ")
    result = await book.performance()
    assert result.portfolio_return == pytest.approx(0.0, abs=1e-6)
    assert result.unconverted_payout_currencies == ["XYZ"]


async def test_a_payout_recorded_after_the_balance_that_shows_it_does_not_wait(book):
    today = (END - D0).days
    bond = await marked_bond(book, {today - 2: "1000", today - 1: "950"})
    await book.pay(bond, "50", on=today, income_type="interest")
    assert (await book.performance()).portfolio_return == pytest.approx(0.0, abs=1e-6)


@pytest.mark.parametrize("latest, amount", [
    ({2: "1000", 1: "950"}, "900"),
    ({2: "1000", 1: "950"}, "60"),
    # Two falls show 100 of it.
    ({3: "1000", 2: "950", 1: "900"}, "700"),
    # A redemption shows 600 of it, and what is left is no gain yet.
    ({2: "1000", 1: "400"}, "650"),
    # A redemption, then a fall: each part counts on the day that shows it.
    ({3: "1000", 2: "400", 1: "380"}, "650"),
])
async def test_the_part_the_last_balance_shows_counts_while_the_rest_waits(book, latest, amount):
    today = (END - D0).days
    bond = await marked_bond(book, {today - ago: value for ago, value in latest.items()})
    await book.pay(bond, amount, on=today, income_type="interest")
    assert (await book.performance()).portfolio_return == pytest.approx(0.0, abs=1e-6)


async def test_a_payout_with_no_rate_after_the_last_balance_is_named_in_its_period(book):
    today = (END - D0).days
    bond = await marked_bond(book, {today - 2: "1000", today - 1: "950"})
    await book.pay(bond, "10", on=today, income_type="interest", currency="XYZ")
    assert (await book.performance()).unconverted_payout_currencies == ["XYZ"]
    assert (await book.performance(end=today - 1)).unconverted_payout_currencies == []


@pytest.mark.parametrize("amount", ["50", "900"])
@pytest.mark.parametrize("ago", [0, 7, 8])
async def test_the_part_a_balance_shows_keeps_its_day_once_the_wait_ends(book, amount, ago):
    paid = (END - D0).days - ago
    bond = await marked_bond(book, {paid - 2: "1000", paid - 1: "950"})
    await book.pay(bond, amount, on=paid, income_type="interest")
    for end in (paid - 1, None):
        assert (await book.performance(end=end)).portfolio_return == pytest.approx(0.0, abs=1e-6)


async def test_the_part_a_balance_shows_is_worth_the_fall_at_the_rate_of_its_day(book):
    today = (END - D0).days
    bond = await marked_bond(book, {today - 2: "1000", today - 1: "950"})
    await book.add(*(
        FxRate(base_currency="USD", quote_currency="BRL", rate=Decimal(rate), date=day(on), source="test")
        for on, rate in ((today - 1, "4"), (today, "5"))
    ))
    await book.pay(bond, "900", on=today, income_type="interest", currency="USD")
    assert (await book.performance()).portfolio_return == pytest.approx(0.0, abs=1e-6)
