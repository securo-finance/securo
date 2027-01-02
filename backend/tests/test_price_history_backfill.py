"""Filling in a holding's values before it was added (ADR 0080)."""

import uuid
from datetime import date, timedelta
from decimal import Decimal
from typing import Optional

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.asset import Asset
from app.models.asset_transaction import AssetTransaction
from app.models.asset_value import AssetValue
from app.models.user import User
from app.providers.market_price import (
    DailyCloses,
    MarketPriceProvider,
    MarketSymbolQuote,
    set_market_price_provider,
    unadjust_for_splits,
)
from app.services.asset_service import _load_asset_native_values
from app.services.price_history_service import (
    Gap,
    Shares,
    StoredPoint,
    find_gap,
    plan_fill,
)

D = Decimal
FIRST_VALUE = date(2026, 6, 1)  # a Monday


def weekdays(start: date, end: date) -> list[date]:
    days = []
    day = start
    while day <= end:
        if day.weekday() < 5:
            days.append(day)
        day += timedelta(days=1)
    return days


class FakeHistory(MarketPriceProvider):
    """Closes per symbol; fails the test on any call when ``refuse`` is set."""

    name = "fake"

    def __init__(self, closes: dict[str, tuple], refuse: bool = False, on_fetch=None):
        self.closes = closes
        self.refuse = refuse
        self.on_fetch = on_fetch
        self.calls: list[tuple[str, date, date]] = []

    async def search(self, query: str, limit: int = 20):
        return []

    async def get_quote(self, symbol: str) -> Optional[MarketSymbolQuote]:
        return None

    def has_daily_closes(self, symbol: str) -> bool:
        return True

    async def get_daily_closes(self, symbol: str, start: date, end: date) -> Optional[DailyCloses]:
        assert not self.refuse, "the market source must not be called"
        self.calls.append((symbol, start, end))
        if self.on_fetch is not None:
            await self.on_fetch(len(self.calls))
        found = self.closes.get(symbol.upper())
        if found is None:
            return None
        currency, closes, *rest = found
        splits = rest[0] if rest else []
        return DailyCloses(currency, [(d, p) for d, p in closes if start <= d <= end], splits)


def rising(start: date, end: date, first: Decimal, step: Decimal) -> list[tuple[date, Decimal]]:
    return [(d, first + step * i) for i, d in enumerate(weekdays(start, end))]


AAPL = rising(date(2025, 12, 1), FIRST_VALUE, D("100"), D("0.5"))
AAPL_FIRST_VALUE_CLOSE = AAPL[-1][1]


@pytest_asyncio.fixture
async def provider():
    fake = FakeHistory({"AAPL": ("USD", AAPL)})
    set_market_price_provider(fake)
    yield fake
    set_market_price_provider(None)


async def _market_holding(session: AsyncSession, user: User, workspace, *, first_price: Decimal) -> Asset:
    """AAPL added on FIRST_VALUE with a backdated buy of 10 on 5 Jan."""
    asset = Asset(
        id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, name="Apple", type="investment",
        currency="USD", valuation_method="market_price", ticker="AAPL", source="yfinance", units=D("10"),
    )
    session.add(asset)
    await session.flush()
    session.add_all([
        AssetTransaction(
            asset_id=asset.id, workspace_id=workspace.id, kind="buy", quantity=D("10"), price=D("100"),
            date=date(2026, 1, 5),
        ),
        AssetValue(
            asset_id=asset.id, workspace_id=workspace.id, amount=first_price * 10, price=first_price,
            date=FIRST_VALUE, source="sync",
        ),
    ])
    await session.commit()
    return asset


async def _connection_id(session: AsyncSession, user: User, workspace) -> uuid.UUID:
    """A Pluggy connection: its holdings are valued from their provider's
    trades while those add up to the units it reports."""
    from datetime import datetime, timezone

    from app.models.bank_connection import BankConnection

    connection = BankConnection(
        id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, provider="pluggy",
        external_id=f"item-{uuid.uuid4()}", institution_name="Broker", credentials={"item_id": "item-1"},
        settings={"holding_trades": {}}, status="active", created_at=datetime.now(timezone.utc),
    )
    session.add(connection)
    await session.flush()
    return connection.id


async def _values(session: AsyncSession, asset: Asset, source: Optional[str] = None) -> list[AssetValue]:
    query = (
        select(AssetValue)
        .where(AssetValue.asset_id == asset.id)
        .order_by(AssetValue.date)
        .execution_options(populate_existing=True)
    )
    if source:
        query = query.where(AssetValue.source == source)
    return list((await session.execute(query)).scalars())


# --- Pure rules --------------------------------------------------------------


def test_closes_are_put_back_as_quoted_across_splits():
    """A 2-for-1 on 10 Mar and a 1-for-10 on 20 Mar: a close before both is
    multiplied by 2 × 0.1, one between them by 0.1, the split days by what
    follows them only."""
    closes = [(date(2026, 3, 9), D("10")), (date(2026, 3, 10), D("10")), (date(2026, 3, 20), D("10"))]
    splits = [(date(2026, 3, 10), D("2")), (date(2026, 3, 20), D("0.1"))]
    assert unadjust_for_splits(closes, splits) == [
        (date(2026, 3, 9), D("2.0")),
        (date(2026, 3, 10), D("1.0")),
        (date(2026, 3, 20), D("10")),
    ]


def _yahoo_history(monkeypatch, frame, *, symbol="AAPL", currency="USD"):
    """``YFinanceProvider._history_sync`` on a frame, without the network."""
    import yfinance as yf

    from app.providers.market_price import YFinanceProvider

    class Ticker:
        def __init__(self, symbol):
            pass

        def history(self, **kwargs):
            return frame

        def get_history_metadata(self):
            return {"currency": currency}

    monkeypatch.setattr(yf, "Ticker", Ticker)
    return YFinanceProvider._history_sync(symbol, date(2026, 3, 1), date(2026, 3, 31))


@pytest.mark.parametrize("symbol,minor,major,close,expected", [
    ("RIO.L", "GBp", "GBP", 6400.0, D("64.00")),
    ("NPN.JO", "ZAc", "ZAR", 612300.0, D("6123.00")),
    ("TEVA.TA", "ILA", "ILS", 6540.0, D("65.40")),
])
def test_a_history_quoted_in_a_minor_unit_comes_back_in_the_major_one(monkeypatch, symbol, minor, major, close, expected):
    """Issue #1310: an LSE close of 6,400 pence is 64 pounds, not 6,400."""
    import pandas as pd

    frame = pd.DataFrame({"Close": [close]}, index=pd.to_datetime(["2026-03-10"]))
    history = _yahoo_history(monkeypatch, frame, symbol=symbol, currency=minor)
    assert history is not None
    assert history.currency == major
    assert history.closes == [(date(2026, 3, 10), expected)]


def test_an_unreadable_split_refuses_the_whole_history(monkeypatch):
    """A split cell that is not a number would leave every earlier close in
    the wrong units: the answer is no history, not a 500 or a guess."""
    import pandas as pd

    index = pd.to_datetime(["2026-03-09", "2026-03-10"])
    good = pd.DataFrame({"Close": [10.0, 20.0], "Stock Splits": [0.0, 0.0]}, index=index)
    assert _yahoo_history(monkeypatch, good).closes == [(date(2026, 3, 9), D("10.0")), (date(2026, 3, 10), D("20.0"))]
    bad = pd.DataFrame({"Close": [10.0, 20.0], "Stock Splits": [0.0, "2:1"]}, index=index)
    assert _yahoo_history(monkeypatch, bad) is None


def _gap(points, trades=(), **kwargs) -> Optional[Gap]:
    return find_gap(
        points=points,
        shares=Shares(list(trades), []),
        replayed=kwargs.get("replayed", bool(trades)),
        is_seed=kwargs.get("is_seed", lambda point, index, count: False),
    )


def test_the_gap_runs_from_the_first_buy_to_the_day_before_the_first_value():
    buy = (date(2026, 1, 5), "buy", D("10"), D("100"))
    gap = _gap([StoredPoint(FIRST_VALUE, D("1500"), D("150"), "sync")], [buy])
    assert gap is not None
    assert (gap.start, gap.end, gap.reference.date) == (date(2026, 1, 5), date(2026, 5, 31), FIRST_VALUE)


def test_a_weekend_between_the_buy_and_the_first_value_is_no_gap():
    buy = (date(2026, 5, 29), "buy", D("10"), D("100"))
    assert _gap([StoredPoint(FIRST_VALUE, D("1500"), D("150"), "sync")], [buy]) is None


def test_the_sync_placeholder_is_never_the_value_a_gap_leads_into():
    buy = (date(2026, 1, 5), "buy", D("10"), D("100"))
    points = [
        StoredPoint(date(2026, 1, 5), D("1000"), None, "sync"),
        StoredPoint(FIRST_VALUE, D("1500"), None, "sync"),
    ]
    gap = _gap(points, [buy], is_seed=lambda point, index, count: index == 0)
    assert gap is not None
    assert (gap.start, gap.reference.date) == (date(2026, 1, 5), FIRST_VALUE)
    # A holding its readers do not value from a ledger has nothing to fill.
    assert _gap(points, [buy], replayed=False, is_seed=lambda point, index, count: index == 0) is None


def _plan(reference_price: Decimal, history: DailyCloses, occupied=frozenset(), *, trade_price=D("100"),
          amount: Optional[Decimal] = None, reference_value_is_read=False):
    reference = StoredPoint(FIRST_VALUE, amount if amount is not None else reference_price * 10, reference_price, "sync")
    gap = Gap(date(2026, 5, 25), date(2026, 5, 31), reference, date(2026, 5, 31))
    trades = [(date(2026, 5, 25), "buy", D("10"), trade_price)]
    return plan_fill(gap, history, "USD", Shares(trades, []), trades, set(occupied), reference_value_is_read=reference_value_is_read)


@pytest.mark.parametrize("reference,status", [
    (D("100"), "filled"), (D("115"), "filled"), (D("118"), "mismatch"), (D("87"), "filled"), (D("86"), "mismatch"),
])
def test_the_close_must_match_the_first_price_within_the_tolerance(reference, status):
    history = DailyCloses("USD", [(d, D("100")) for d in weekdays(date(2026, 5, 25), FIRST_VALUE)])
    assert _plan(reference, history, trade_price=None).status == status


def test_nothing_lands_on_or_after_the_first_value_or_on_a_taken_day():
    history = DailyCloses("USD", [(d, D("100")) for d in weekdays(date(2026, 5, 25), date(2026, 6, 5))])
    plan = _plan(D("100"), history, occupied={date(2026, 5, 27)})
    assert [d for d, _, _ in plan.rows] == [date(2026, 5, 25), date(2026, 5, 26), date(2026, 5, 28), date(2026, 5, 29)]
    assert plan.rows[0][1:] == (D("1000"), D("100"))


def test_a_trade_price_the_symbol_disagrees_with_stores_nothing():
    """A split the ledger doesn't record shows on its trades: bought at 25 in
    today's units while the source quoted 100 that day. No trade agrees, so
    the closes are trusted from the first value on: nothing before it."""
    history = DailyCloses("USD", [(d, D("100")) for d in weekdays(date(2026, 5, 25), FIRST_VALUE)])
    plan = _plan(D("100"), history, trade_price=D("25"))
    assert (plan.status, plan.rows, plan.checked_from) == ("trades_disagree", [], FIRST_VALUE)
    assert _plan(D("100"), history, trade_price=D("108")).status == "filled"


def test_a_share_count_the_value_disagrees_with_stores_nothing_where_reference_value_is_read():
    """The provider says 1000 (10 shares at 100); the ledger holds 2 shares."""
    history = DailyCloses("USD", [(d, D("100")) for d in weekdays(date(2026, 5, 25), FIRST_VALUE)])
    assert _plan(D("100"), history, amount=D("5000"), reference_value_is_read=True).status == "mismatch"
    assert _plan(D("100"), history, amount=D("5000"), reference_value_is_read=False).status == "filled"
    assert _plan(D("100"), history, amount=D("1000"), reference_value_is_read=True).status == "filled"


def test_no_row_where_nothing_is_held():
    """Sold out on 27 May and bought back on 29 May: 28 May gets no row."""
    trades = [
        (date(2026, 5, 25), "buy", D("10"), D("100")),
        (date(2026, 5, 27), "sell", D("10"), D("100")),
        (date(2026, 5, 29), "buy", D("10"), D("100")),
    ]
    reference = StoredPoint(FIRST_VALUE, D("1000"), D("100"), "sync")
    gap = Gap(date(2026, 5, 25), date(2026, 5, 31), reference, date(2026, 5, 31))
    history = DailyCloses("USD", [(d, D("100")) for d in weekdays(date(2026, 5, 25), FIRST_VALUE)])
    plan = plan_fill(gap, history, "USD", Shares(trades, []), trades, set(), reference_value_is_read=False)
    assert [d for d, _, _ in plan.rows] == [date(2026, 5, 25), date(2026, 5, 26), date(2026, 5, 29)]


def test_a_day_whose_value_the_amount_column_cannot_hold_is_left_out():
    """A close the price column holds, times shares, past the amount column:
    that day is left out instead of failing the fill."""
    shares = D("2e10")
    trades = [(date(2026, 5, 25), "buy", shares, D("100"))]
    reference = StoredPoint(FIRST_VALUE, shares * 100, D("100"), "sync")
    gap = Gap(date(2026, 5, 25), date(2026, 5, 29), reference, date(2026, 5, 31))
    # 1.8e22 is too large even to round; 2e13 rounds but is past the column.
    bad = {date(2026, 5, 26): D("9e11"), date(2026, 5, 27): D("1000")}
    history = DailyCloses("USD", [(d, bad.get(d, D("100"))) for d in weekdays(date(2026, 5, 25), FIRST_VALUE)])
    plan = plan_fill(gap, history, "USD", Shares(trades, []), trades, set(), reference_value_is_read=False)
    assert plan.status == "filled"
    days = {d for d, _, _ in plan.rows}
    assert not days & bad.keys() and date(2026, 5, 28) in days


def test_the_synced_replay_is_the_market_replay_cut_at_the_first_snapshot():
    """Before the provider's first value a synced holding is replayed like a
    market-priced one: splits included, filled-in prices used, and a day's
    value is its closing share count × its last known price."""
    from app.services.asset_service import build_market_value_series, build_synced_ledger_series

    trades = [(date(2026, 1, 5), "buy", D("10"), D("100"))]
    splits = [(date(2026, 3, 2), 1, 2, False)]
    prices = [(date(2026, 2, 27), D("100")), (date(2026, 3, 2), D("50")), (date(2026, 3, 3), D("50"))]
    snapshots = [(FIRST_VALUE, 1000.0)]
    synced = build_synced_ledger_series(snapshots, trades, prices, splits)
    assert synced == [
        (date(2026, 1, 5), 1000.0), (date(2026, 2, 27), 1000.0), (date(2026, 3, 2), 1000.0),
        (date(2026, 3, 3), 1000.0), (FIRST_VALUE, 1000.0),
    ]
    market = build_market_value_series(
        [(d, D(0), p) for d, p in prices], trades, splits, has_ledger=True, price_only_dates={d for d, _ in prices}
    )
    assert synced[:-1] == market
    # Same day, a priced buy then a sell without a price: 5 shares at 5.
    same_day = [(date(2026, 1, 5), "buy", D("10"), D("5")), (date(2026, 1, 5), "sell", D("5"), None)]
    assert build_synced_ledger_series([], same_day) == [(date(2026, 1, 5), 25.0)]


def test_only_a_positive_trade_price_is_evidence_and_it_must_be_confirmed():
    history = DailyCloses("USD", [(d, D("100")) for d in weekdays(date(2026, 5, 25), FIRST_VALUE)])
    # A grant at 0 says nothing about the market.
    assert _plan(D("100"), history, trade_price=D("0")).status == "filled"
    # A buy the source has no close for cannot be checked: nothing is stored.
    late = DailyCloses("USD", [(d, D("100")) for d in weekdays(date(2026, 5, 28), FIRST_VALUE)])
    assert _plan(D("100"), late, trade_price=D("100")).status == "no_data"


def test_only_the_leading_stretch_is_offered_and_a_fill_repairs_holes_behind_it():
    """March has no value: a market closed, a halt, or a sale since deleted.
    It is not offered on its own, since the source may have nothing for it,
    but a fill writes every missing day it has a close for."""
    trades = [(date(2026, 1, 5), "buy", D("10"), D("100"))]
    filled = [StoredPoint(d, D("1000"), D("100"), "history")
              for d in [*weekdays(date(2026, 1, 5), date(2026, 2, 27)), *weekdays(date(2026, 4, 1), date(2026, 5, 29))]]
    points = [*filled, StoredPoint(FIRST_VALUE, D("1000"), D("100"), "sync")]
    no_seed = lambda point, index, count: False  # noqa: E731
    assert find_gap(points=points, shares=Shares(trades, []), replayed=True,
                    is_seed=no_seed) is None

    earlier = [(date(2025, 12, 1), "buy", D("5"), D("100")), *trades]
    gap = find_gap(points=points, shares=Shares(earlier, []), replayed=True,
                   is_seed=no_seed)
    assert gap is not None and (gap.start, gap.open_until) == (date(2025, 12, 1), date(2026, 1, 4))
    history = DailyCloses("USD", [(d, D("100")) for d in weekdays(date(2025, 11, 24), FIRST_VALUE)])
    plan = plan_fill(gap, history, "USD", Shares(earlier, []), earlier, {p.date for p in points},
                     reference_value_is_read=False)
    written = {d for d, _, _ in plan.rows}
    assert date(2025, 12, 1) in written and date(2026, 3, 16) in written and date(2026, 2, 2) not in written


def test_a_trade_day_with_no_known_price_has_no_point():
    """It used to be drawn at 0; its value is unknown, not nothing."""
    from app.services.asset_service import build_synced_ledger_series

    trades = [(date(2026, 1, 2), "buy", D("10"), None), (date(2026, 2, 2), "buy", D("5"), D("100"))]
    assert build_synced_ledger_series([], trades) == [(date(2026, 2, 2), 1500.0)]


def test_closes_lowered_before_an_unreported_event_are_trusted_only_after_it():
    """A source lowers every close before a rights issue it doesn't report as
    a split, here 30x before 2 March, with no jump to show it. Two old buys at
    the day's real price and three newer ones: the newer outvote the older,
    yet the closes are trusted only from the first trade that agrees, and the
    days before it are not filled with prices 30x too low."""
    event = date(2026, 3, 2)
    history = DailyCloses(
        "USD", [(d, D("0.25") if d < event else D("7.5")) for d in weekdays(date(2026, 1, 5), FIRST_VALUE)]
    )
    trades = [
        (date(2026, 1, 5), "buy", D("10"), D("7.5")), (date(2026, 1, 20), "buy", D("10"), D("7.5")),
        (date(2026, 3, 16), "buy", D("10"), D("7.4")), (date(2026, 4, 1), "buy", D("10"), D("7.6")),
        (date(2026, 5, 4), "buy", D("10"), D("7.5")),
    ]
    reference = StoredPoint(FIRST_VALUE, D("375"), D("7.5"), "sync")
    gap = Gap(date(2026, 1, 5), date(2026, 5, 31), reference, date(2026, 5, 31))
    plan = plan_fill(gap, history, "USD", Shares(trades, []), trades, set(), reference_value_is_read=False)
    assert (plan.status, plan.checked_from) == ("trades_disagree", date(2026, 3, 16))
    assert min(d for d, _, _ in plan.rows) == date(2026, 3, 16)
    assert all(price == D("7.5") for _, _, price in plan.rows)


def test_a_discounted_lot_between_agreeing_ones_keeps_the_whole_gap():
    """Only a run of disagreeing trades with none agreeing before it moves the
    start: a lot bought at a discount among market-priced ones does not."""
    history = DailyCloses("USD", [(d, D("100")) for d in weekdays(date(2026, 5, 18), FIRST_VALUE)])
    reference = StoredPoint(FIRST_VALUE, D("3000"), D("100"), "sync")
    gap = Gap(date(2026, 5, 18), date(2026, 5, 31), reference, date(2026, 5, 31))
    trades = [(date(2026, 5, 18), "buy", D("10"), D("100")), (date(2026, 5, 19), "buy", D("10"), D("60")),
              (date(2026, 5, 20), "buy", D("10"), D("100"))]
    plan = plan_fill(gap, history, "USD", Shares(trades, []), trades, set(), reference_value_is_read=False)
    assert (plan.status, min(d for d, _, _ in plan.rows)) == ("filled", date(2026, 5, 18))
    # The same lot first: nothing before it can say whether the closes were
    # lowered, so the fill starts at the next trade.
    first = [(date(2026, 5, 18), "buy", D("10"), D("60")), *trades[2:]]
    plan = plan_fill(gap, history, "USD", Shares(first, []), first, set(), reference_value_is_read=False)
    assert (plan.status, plan.checked_from) == ("trades_disagree", date(2026, 5, 20))


def test_trade_prices_speak_for_the_instrument_together():
    """One lot bought at a 20% discount among market-priced ones is no reason
    to refuse; every trade off by 4x (a wrong symbol) leaves nothing to fill."""
    history = DailyCloses("USD", [(d, D("100")) for d in weekdays(date(2026, 5, 18), FIRST_VALUE)])
    reference = StoredPoint(FIRST_VALUE, D("3000"), D("100"), "sync")
    gap = Gap(date(2026, 5, 18), date(2026, 5, 31), reference, date(2026, 5, 31))
    trades = [(date(2026, 5, 18), "buy", D("10"), D("101")), (date(2026, 5, 19), "buy", D("10"), D("80")),
              (date(2026, 5, 20), "buy", D("10"), D("99"))]
    assert plan_fill(gap, history, "USD", Shares(trades, []), trades, set(), reference_value_is_read=False).status == "filled"
    wrong = [(d, k, q, p / 4) for d, k, q, p in trades]
    plan = plan_fill(gap, history, "USD", Shares(wrong, []), wrong, set(), reference_value_is_read=False)
    assert (plan.status, plan.rows) == ("trades_disagree", [])


def test_an_extension_must_come_from_the_instrument_filled_before():
    history = DailyCloses("USD", [(d, D("100")) for d in weekdays(date(2026, 5, 18), FIRST_VALUE)])
    reference = StoredPoint(FIRST_VALUE, D("1000"), D("100"), "sync")
    gap = Gap(date(2026, 5, 18), date(2026, 5, 31), reference, date(2026, 5, 24))
    trades = [(date(2026, 5, 18), "buy", D("10"), None)]
    earlier = [(d, D("100")) for d in weekdays(date(2026, 5, 25), date(2026, 5, 29))]
    other_class = [(d, D("106")) for d, _ in earlier]  # another share class, 6% apart
    # Differences in opposite directions do not cancel out.
    opposite = [(d, D("80") if i % 2 else D("120")) for i, (d, _) in enumerate(earlier[:4])]
    args = (gap, history, "USD", Shares(trades, []), trades, {d for d, _ in earlier})
    assert plan_fill(*args, reference_value_is_read=False, filled=earlier).status == "filled"
    assert plan_fill(*args, reference_value_is_read=False, filled=other_class).status == "mismatch"
    assert plan_fill(*args, reference_value_is_read=False, filled=opposite).status == "mismatch"


def test_a_split_the_broker_dates_a_day_later_still_matches():
    """The source's 2-for-1 is on 10 Mar, the ledger's on 11 Mar: they match,
    and 10 Mar, when the two disagree on units, gets no value."""
    trades = [(date(2026, 3, 2), "buy", D("10"), D("100"))]
    splits = [(date(2026, 3, 11), 1, 2, False)]
    quoted = unadjust_for_splits([(d, D("50")) for d in weekdays(date(2026, 2, 23), FIRST_VALUE)], [(date(2026, 3, 10), D("2"))])
    history = DailyCloses("USD", quoted, [(date(2026, 3, 10), D("2"))])
    reference = StoredPoint(FIRST_VALUE, D("1000"), D("50"), "sync")
    gap = Gap(date(2026, 3, 2), date(2026, 5, 31), reference, date(2026, 5, 31))
    plan = plan_fill(gap, history, "USD", Shares(trades, splits), trades, set(), reference_value_is_read=False)
    assert plan.status == "filled"
    days = {d: amount for d, amount, _ in plan.rows}
    assert date(2026, 3, 10) not in days
    assert days[date(2026, 3, 9)] == days[date(2026, 3, 11)] == D("1000")


def test_a_filled_day_on_a_split_counts_only_while_shares_are_held():
    from app.services.asset_service import build_market_value_series

    rows = [(date(2026, 3, 2), D("0"), D("50"))]
    trades = [(date(2026, 3, 9), "buy", D("10"), D("50"))]
    splits = [(date(2026, 3, 2), 1, 2, False)]
    out = build_market_value_series(rows, trades, splits, has_ledger=True, price_only_dates={date(2026, 3, 2)})
    assert out == [(date(2026, 3, 9), 500.0)]


def test_a_ledger_in_todays_units_is_told_so_not_to_record_the_split():
    """Bought before a 10-for-1 split, entered as the broker shows it today:
    100 shares at 15 instead of 10 at 150. Recording the split would make it
    1000 shares; the answer says the trades are in today's units."""
    split_day = date(2026, 3, 2)
    quoted = unadjust_for_splits([(d, D("15")) for d in weekdays(date(2026, 1, 5), FIRST_VALUE)], [(split_day, D("10"))])
    history = DailyCloses("USD", quoted, [(split_day, D("10"))])
    reference = StoredPoint(FIRST_VALUE, D("1500"), D("15"), "sync")
    gap = Gap(date(2026, 1, 5), date(2026, 5, 31), reference, date(2026, 5, 31))
    adjusted = [(date(2026, 1, 5), "buy", D("100"), D("15"))]
    plan = plan_fill(gap, history, "USD", Shares(adjusted, []), adjusted, set(), reference_value_is_read=False)
    assert plan.status == "adjusted_units"
    as_of_their_day = [(date(2026, 1, 5), "buy", D("10"), D("150"))]
    plan = plan_fill(gap, history, "USD", Shares(as_of_their_day, []), as_of_their_day, set(), reference_value_is_read=False)
    assert plan.status == "split_missing"


def test_a_split_matched_past_the_reference_is_not_reported_missing():
    """The source splits on the reference day, the broker two days later: the
    split is recorded, so the answer is not split_missing; the reference sits
    between the two dates, in disputed units, so it confirms nothing."""
    split = [(FIRST_VALUE, D("2"))]
    quoted = unadjust_for_splits([(d, D("50")) for d in weekdays(date(2026, 5, 4), FIRST_VALUE)], split)
    history = DailyCloses("USD", quoted, split)
    trades = [(date(2026, 5, 4), "buy", D("10"), D("100"))]
    shares = Shares(trades, [(FIRST_VALUE + timedelta(days=2), 1, 2, False)])
    reference = StoredPoint(FIRST_VALUE, D("1000"), D("50"), "sync")
    gap = Gap(date(2026, 5, 4), date(2026, 5, 31), reference, date(2026, 5, 31))
    plan = plan_fill(gap, history, "USD", shares, trades, set(), reference_value_is_read=False)
    assert plan.status == "no_data"


def test_a_close_is_not_carried_across_a_split():
    """The source has no close on the split day: the Friday close is in the
    old units, so it cannot stand for the reference after the split."""
    split = [(FIRST_VALUE, D("2"))]
    quoted = unadjust_for_splits([(d, D("50")) for d in weekdays(date(2026, 5, 4), date(2026, 5, 29))], split)
    history = DailyCloses("USD", quoted, split)
    trades = [(date(2026, 5, 4), "buy", D("10"), D("100"))]
    shares = Shares(trades, [(FIRST_VALUE, 1, 2, False)])
    reference = StoredPoint(FIRST_VALUE, D("1000"), D("50"), "sync")
    gap = Gap(date(2026, 5, 4), date(2026, 5, 31), reference, date(2026, 5, 31))
    plan = plan_fill(gap, history, "USD", shares, trades, set(), reference_value_is_read=False)
    assert plan.status == "no_data"


def test_only_trades_before_a_missing_split_can_show_todays_units():
    """An unpriced buy before the split and a priced one after it: nothing
    shows the ledger is in today's units, so the split is what is missing."""
    split_day = date(2026, 3, 2)
    quoted = unadjust_for_splits([(d, D("15")) for d in weekdays(date(2026, 1, 5), FIRST_VALUE)], [(split_day, D("10"))])
    history = DailyCloses("USD", quoted, [(split_day, D("10"))])
    reference = StoredPoint(FIRST_VALUE, D("1650"), D("15"), "sync")
    gap = Gap(date(2026, 1, 5), date(2026, 5, 31), reference, date(2026, 5, 31))
    trades = [(date(2026, 1, 5), "buy", D("10"), None), (date(2026, 4, 6), "buy", D("10"), D("15"))]
    plan = plan_fill(gap, history, "USD", Shares(trades, []), trades, set(), reference_value_is_read=False)
    assert plan.status == "split_missing"


def test_a_ledger_split_matches_the_nearest_source_split():
    """Two source splits five days apart, the first before the first buy: the
    ledger's split on the second day is that one, not the earlier one."""
    splits = [(date(2026, 3, 6), D("2")), (date(2026, 3, 11), D("2"))]
    quoted = unadjust_for_splits([(d, D("25")) for d in weekdays(date(2026, 3, 2), FIRST_VALUE)], splits)
    history = DailyCloses("USD", quoted, splits)
    trades = [(date(2026, 3, 9), "buy", D("10"), D("50"))]
    shares = Shares(trades, [(date(2026, 3, 11), 1, 2, False)])
    reference = StoredPoint(FIRST_VALUE, D("500"), D("25"), "sync")
    gap = Gap(date(2026, 3, 9), date(2026, 5, 31), reference, date(2026, 5, 31))
    assert plan_fill(gap, history, "USD", shares, trades, set(), reference_value_is_read=False).status == "filled"


def test_todays_units_are_judged_by_the_splits_the_ledger_lacks():
    """The March split is recorded, the April one is not, and the January buy
    was entered in April's units: recording April's split would double it."""
    splits = [(date(2026, 3, 2), D("2")), (date(2026, 4, 6), D("2"))]
    quoted = unadjust_for_splits([(d, D("25")) for d in weekdays(date(2026, 1, 5), FIRST_VALUE)], splits)
    history = DailyCloses("USD", quoted, splits)
    trades = [(date(2026, 1, 5), "buy", D("20"), D("50"))]
    shares = Shares(trades, [(date(2026, 3, 2), 1, 2, False)])
    reference = StoredPoint(FIRST_VALUE, D("1000"), D("25"), "sync")
    gap = Gap(date(2026, 1, 5), date(2026, 5, 31), reference, date(2026, 5, 31))
    assert plan_fill(gap, history, "USD", shares, trades, set(), reference_value_is_read=False).status == "adjusted_units"


def test_a_reverse_split_keeps_its_exact_ratio():
    """A 1-for-25,000 reverse split the ledger lacks: its ratio is not rounded
    to nothing, so the answer is a status, not a division by zero."""
    split_day = date(2026, 3, 2)
    ratio = D(1) / D(25000)
    quoted = unadjust_for_splits([(d, D("2500")) for d in weekdays(date(2026, 1, 5), FIRST_VALUE)], [(split_day, ratio)])
    history = DailyCloses("USD", quoted, [(split_day, ratio)])
    reference = StoredPoint(FIRST_VALUE, D("2500"), D("2500"), "sync")
    gap = Gap(date(2026, 1, 5), date(2026, 5, 31), reference, date(2026, 5, 31))
    trades = [(date(2026, 1, 5), "buy", D("25000"), D("0.1"))]
    plan = plan_fill(gap, history, "USD", Shares(trades, []), trades, set(), reference_value_is_read=False)
    assert plan.status in {"split_missing", "adjusted_units"}


def test_earlier_fills_the_source_cannot_compare_make_it_no_data():
    reference = StoredPoint(FIRST_VALUE, D("1000"), D("100"), "sync")
    gap = Gap(date(2026, 5, 4), date(2026, 5, 31), reference, date(2026, 5, 24))
    trades = [(date(2026, 5, 4), "buy", D("10"), None)]
    earlier = [(d, D("100")) for d in weekdays(date(2026, 5, 25), date(2026, 5, 29))]
    sparse = DailyCloses("USD", [(date(2026, 5, 4), D("100")), (FIRST_VALUE, D("100"))])
    plan = plan_fill(gap, sparse, "USD", Shares(trades, []), trades, {d for d, _ in earlier},
                     reference_value_is_read=False, filled=earlier)
    assert plan.status == "no_data"


def test_a_symbol_in_another_currency_is_refused():
    history = DailyCloses("EUR", [(d, D("100")) for d in weekdays(date(2026, 5, 25), FIRST_VALUE)])
    assert _plan(D("100"), history).status == "currency_mismatch"


def test_closes_that_stop_well_before_the_first_value_cannot_be_checked():
    history = DailyCloses("USD", [(d, D("100")) for d in weekdays(date(2026, 4, 1), date(2026, 4, 30))])
    assert _plan(D("100"), history).status == "no_data"


# --- Market-priced holding, through the API ----------------------------------


@pytest.mark.asyncio
async def test_a_backdated_buy_is_filled_in_from_its_market_history(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, provider
):
    asset = await _market_holding(session, test_user, test_workspace, first_price=AAPL_FIRST_VALUE_CLOSE)

    gaps = (await client.get("/api/price-history/gaps", headers=auth_headers)).json()
    assert [(g["asset_id"], g["start"], g["end"], g["symbol"]) for g in gaps["gaps"]] == [
        (str(asset.id), "2026-01-05", "2026-05-31", "AAPL")
    ]

    resp = await client.post(
        f"/api/price-history/assets/{asset.id}/fill", json={"symbol": "AAPL"}, headers=auth_headers
    )
    assert resp.status_code == 200, resp.text
    filled = await _values(session, asset, "history")
    assert resp.json() == {"status": "filled", "filled": len(filled), "checked_from": None}
    assert [v.date for v in filled] == weekdays(date(2026, 1, 5), date(2026, 5, 29))
    assert all(v.amount == D(str(v.price)) * 10 and v.workspace_id == test_workspace.id for v in filled)

    # The chart now moves every trading day instead of jumping on 1 June.
    series = dict((await _load_asset_native_values(session, [asset]))[str(asset.id)])
    assert series[date(2026, 1, 5)] < series[date(2026, 3, 2)] < series[date(2026, 5, 29)]
    assert abs(series[FIRST_VALUE] - series[date(2026, 5, 29)]) < 0.02 * series[FIRST_VALUE]

    gaps = (await client.get("/api/price-history/gaps", headers=auth_headers)).json()
    assert gaps == {"gaps": [], "filled_asset_ids": [str(asset.id)], "accrual_asset_ids": []}

    # Filling again has nothing to do and stores nothing twice.
    again = await client.post(
        f"/api/price-history/assets/{asset.id}/fill", json={"symbol": "AAPL"}, headers=auth_headers
    )
    assert again.json() == {"status": "no_gap", "filled": 0, "checked_from": None}

    removed = await client.delete(f"/api/price-history/assets/{asset.id}", headers=auth_headers)
    assert removed.json() == {"removed": len(filled)}
    assert [v.source for v in await _values(session, asset)] == ["sync"]
    gaps = (await client.get("/api/price-history/gaps", headers=auth_headers)).json()
    assert [g["asset_id"] for g in gaps["gaps"]] == [str(asset.id)]


@pytest.mark.asyncio
async def test_an_earlier_buy_opens_a_new_gap_before_the_filled_values(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, provider
):
    asset = await _market_holding(session, test_user, test_workspace, first_price=AAPL_FIRST_VALUE_CLOSE)
    await client.post(f"/api/price-history/assets/{asset.id}/fill", json={"symbol": "AAPL"}, headers=auth_headers)
    session.add(AssetTransaction(
        asset_id=asset.id, workspace_id=test_workspace.id, kind="buy", quantity=D("5"), price=D("98"),
        date=date(2025, 12, 1),
    ))
    await session.commit()

    gaps = (await client.get("/api/price-history/gaps", headers=auth_headers)).json()["gaps"]
    assert [(g["start"], g["end"]) for g in gaps] == [("2025-12-01", "2026-01-04")]
    resp = await client.post(
        f"/api/price-history/assets/{asset.id}/fill", json={"symbol": "AAPL"}, headers=auth_headers
    )
    assert resp.json()["status"] == "filled"
    filled = await _values(session, asset, "history")
    assert filled[0].date == date(2025, 12, 1) and filled[0].amount == D(str(filled[0].price)) * 5
    assert len({v.date for v in filled}) == len(filled)


@pytest.mark.asyncio
async def test_a_symbol_that_misses_the_first_price_stores_nothing(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, provider
):
    asset = await _market_holding(session, test_user, test_workspace, first_price=AAPL_FIRST_VALUE_CLOSE * 2)
    resp = await client.post(
        f"/api/price-history/assets/{asset.id}/fill", json={"symbol": "AAPL"}, headers=auth_headers
    )
    assert resp.json() == {"status": "mismatch", "filled": 0, "checked_from": None}
    assert await _values(session, asset, "history") == []


@pytest.mark.asyncio
async def test_a_holding_through_rights_issues_the_source_does_not_report_is_filled_only_after_them(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    """Issue #2504 (Finnair): Yahoo lowers its closes for two rights issues it
    doesn't report as splits, and reports only a 100-to-1 reverse split. A buy
    from 2018 at the day's real price can't be checked against them, so
    nothing before the next agreeing evidence is filled, and the answer says
    so instead of blaming the trades; a click again gives the same answer."""
    split_day, first_value = date(2024, 3, 21), date(2024, 6, 3)
    quoted = [
        (d, D("0.22") if d < date(2023, 11, 1) else D("0.03") if d < split_day else D("3"))
        for d in weekdays(date(2018, 9, 24), first_value)
    ]
    set_market_price_provider(FakeHistory({"FIA1S.HE": ("EUR", quoted, [(split_day, D("0.01"))])}))
    try:
        asset = Asset(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Finnair", type="investment",
            currency="EUR", valuation_method="market_price", ticker="FIA1S.HE", source="yfinance", units=D("1"),
        )
        session.add(asset)
        await session.flush()
        session.add_all([
            AssetTransaction(asset_id=asset.id, workspace_id=test_workspace.id, kind="buy", quantity=D("100"),
                             price=D("7"), date=date(2018, 10, 1)),
            AssetTransaction(asset_id=asset.id, workspace_id=test_workspace.id, kind="split", quantity=D("0"),
                             price=D("0"), old_units=100, new_units=1, date=split_day),
            AssetValue(asset_id=asset.id, workspace_id=test_workspace.id, amount=D("3"), price=D("3"),
                       date=first_value, source="sync"),
        ])
        await session.commit()
        fill = f"/api/price-history/assets/{asset.id}/fill"
        resp = await client.post(fill, json={"symbol": "FIA1S.HE"}, headers=auth_headers)
        assert resp.json() == {"status": "trades_disagree", "filled": 0, "checked_from": first_value.isoformat()}
        assert await _values(session, asset, "history") == []

        # A buy after the last rights issue agrees with the source: the days
        # from it on are filled, at the prices quoted then.
        session.add(AssetTransaction(asset_id=asset.id, workspace_id=test_workspace.id, kind="buy",
                                     quantity=D("100"), price=D("0.03"), date=date(2023, 12, 1)))
        await session.execute(update(Asset).where(Asset.id == asset.id).values(units=D("2")))
        await session.execute(update(AssetValue).where(AssetValue.asset_id == asset.id).values(amount=D("6")))
        await session.commit()
        resp = await client.post(fill, json={"symbol": "FIA1S.HE"}, headers=auth_headers)
        body = resp.json()
        assert (body["status"], body["checked_from"]) == ("trades_disagree", "2023-12-01") and body["filled"] > 0
        prices = {v.date: v.price for v in await _values(session, asset, "history")}
        assert min(prices) == date(2023, 12, 1) and prices[date(2024, 3, 22)] == D("3")
        again = (await client.post(fill, json={"symbol": "FIA1S.HE"}, headers=auth_headers)).json()
        assert again == {"status": "trades_disagree", "filled": 0, "checked_from": "2023-12-01"}
    finally:
        set_market_price_provider(None)


@pytest.mark.asyncio
async def test_a_split_inside_the_gap_keeps_the_value_continuous(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    """A 2-for-1 on 2 Mar, recorded in the ledger and reported by the source:
    the stored prices halve on that day and the shares double, so the value
    does not move."""
    split_day = date(2026, 3, 2)
    adjusted = [(d, D("50")) for d in weekdays(date(2026, 1, 5), FIRST_VALUE)]
    quoted = unadjust_for_splits(adjusted, [(split_day, D("2"))])
    set_market_price_provider(FakeHistory({"AAPL": ("USD", quoted, [(split_day, D("2"))])}))
    try:
        asset = await _market_holding(session, test_user, test_workspace, first_price=D("50"))
        session.add(AssetTransaction(
            asset_id=asset.id, workspace_id=test_workspace.id, kind="split", quantity=D("0"), price=D("0"),
            old_units=1, new_units=2, date=split_day,
        ))
        await session.commit()
        resp = await client.post(
            f"/api/price-history/assets/{asset.id}/fill", json={"symbol": "AAPL"}, headers=auth_headers
        )
        assert resp.json()["status"] == "filled"
        series = dict((await _load_asset_native_values(session, [asset]))[str(asset.id)])
        assert series[date(2026, 2, 27)] == series[split_day] == series[FIRST_VALUE] == 1000.0
        prices = {v.date: v.price for v in await _values(session, asset, "history")}
        assert (prices[date(2026, 2, 27)], prices[split_day]) == (D("100"), D("50"))
    finally:
        set_market_price_provider(None)


@pytest.mark.asyncio
async def test_a_viewer_and_another_workspace_cannot_fill_or_remove(
    client: AsyncClient, auth_headers, viewer_auth_headers, session: AsyncSession, test_user, test_workspace, provider
):
    from app.services import workspace_service

    asset = await _market_holding(session, test_user, test_workspace, first_price=AAPL_FIRST_VALUE_CLOSE)
    session.add(AssetValue(asset_id=asset.id, workspace_id=test_workspace.id, amount=D("1000"), price=D("100"),
                           date=date(2026, 2, 2), source="history"))
    other_workspace = await workspace_service.create_workspace(session, name="Other", creator=test_user, kind="business")
    await session.commit()
    other_headers = {**auth_headers, "X-Workspace-Id": str(other_workspace.id)}
    for method, url, body in (
        ("POST", f"/api/price-history/assets/{asset.id}/fill", {"symbol": "AAPL"}),
        ("DELETE", f"/api/price-history/assets/{asset.id}", None),
    ):
        viewer = await client.request(method, url, json=body, headers=viewer_auth_headers)
        assert viewer.status_code == 403
        other = await client.request(method, url, json=body, headers=other_headers)
        assert other.status_code == 404
    assert [v.date for v in await _values(session, asset, "history")] == [date(2026, 2, 2)]
    assert provider.calls == []


# --- Synced holding ----------------------------------------------------------


@pytest.mark.asyncio
async def test_a_synced_holding_is_filled_from_the_symbol_the_user_picks(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    """A Pluggy holding with the sync's placeholder on its purchase date, its
    provider's buys and a first snapshot months later: the days in between
    follow PETR4.SA, and the placeholder and the provider's values stay."""
    set_market_price_provider(
        FakeHistory({"PETR4.SA": ("BRL", rising(date(2026, 1, 1), FIRST_VALUE, D("30"), D("0.05")))})
    )
    try:
        asset = Asset(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="PETROBRAS PN",
            type="investment", currency="BRL", valuation_method="manual", source="pluggy", external_id="h1",
            connection_id=await _connection_id(session, test_user, test_workspace),
            units=D("100"), purchase_date=date(2026, 1, 5), purchase_price=D("3000"),
            external_metadata={"type": "EQUITY", "code": "PETR4"},
        )
        session.add(asset)
        await session.flush()
        session.add_all([
            AssetValue(asset_id=asset.id, workspace_id=test_workspace.id, amount=D("3000"),
                       date=date(2026, 1, 5), source="sync"),
            AssetValue(asset_id=asset.id, workspace_id=test_workspace.id, amount=D("3500"),
                       date=FIRST_VALUE, source="sync"),
            AssetTransaction(asset_id=asset.id, workspace_id=test_workspace.id, kind="buy", quantity=D("60"),
                             price=D("30"), date=date(2026, 1, 5), source="pluggy", external_id="t1"),
            AssetTransaction(asset_id=asset.id, workspace_id=test_workspace.id, kind="buy", quantity=D("40"),
                             price=D("32"), date=date(2026, 3, 2), source="pluggy", external_id="t2"),
        ])
        await session.commit()

        gaps = (await client.get("/api/price-history/gaps", headers=auth_headers)).json()["gaps"]
        assert [(g["start"], g["query"], g["symbol"]) for g in gaps] == [("2026-01-05", "PETR4", None)]

        resp = await client.post(
            f"/api/price-history/assets/{asset.id}/fill", json={"symbol": "petr4.sa"}, headers=auth_headers
        )
        assert resp.json()["status"] == "filled", resp.text
        filled = await _values(session, asset, "history")
        # The placeholder is not this feature's to touch: its day keeps it.
        assert filled[0].date == date(2026, 1, 6)
        assert [v.source for v in await _values(session, asset) if v.date == date(2026, 1, 5)] == ["sync"]
        by_day = {v.date: v for v in filled}
        assert by_day[date(2026, 2, 27)].amount == D(str(by_day[date(2026, 2, 27)].price)) * 60
        assert by_day[date(2026, 3, 2)].amount == D(str(by_day[date(2026, 3, 2)].price)) * 100

        assert FIRST_VALUE in {v.date for v in await _values(session, asset, "sync")}
        for use_gross in (False, True):
            series = dict((await _load_asset_native_values(session, [asset], use_gross=use_gross))[str(asset.id)])
            assert series[date(2026, 2, 27)] == float(by_day[date(2026, 2, 27)].amount)
            assert series[FIRST_VALUE] == 3500.0
    finally:
        set_market_price_provider(None)


@pytest.mark.asyncio
async def test_a_provider_buy_before_the_placeholder_does_not_turn_it_into_a_value(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    """Buys on 5 Jan and 2 Mar, the placeholder (a cost, not a valuation) on
    2 Mar: once days before it are filled, it must not be read as a value."""
    set_market_price_provider(FakeHistory({"PETR4.SA": ("BRL", [(d, D("30")) for d in weekdays(date(2026, 1, 1), FIRST_VALUE)])}))
    try:
        asset = Asset(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="PETROBRAS PN",
            type="investment", currency="BRL", valuation_method="manual", source="pluggy", external_id="h1",
            connection_id=await _connection_id(session, test_user, test_workspace),
            units=D("20"), purchase_date=date(2026, 3, 2), purchase_price=D("500"),
        )
        session.add(asset)
        await session.flush()
        session.add_all([
            AssetValue(asset_id=asset.id, workspace_id=test_workspace.id, amount=D("500"), date=date(2026, 3, 2), source="sync"),
            AssetValue(asset_id=asset.id, workspace_id=test_workspace.id, amount=D("600"), date=FIRST_VALUE, source="sync"),
            AssetTransaction(asset_id=asset.id, workspace_id=test_workspace.id, kind="buy", quantity=D("10"),
                             price=D("30"), date=date(2026, 1, 5), source="pluggy", external_id="t1"),
            AssetTransaction(asset_id=asset.id, workspace_id=test_workspace.id, kind="buy", quantity=D("10"),
                             price=D("30"), date=date(2026, 3, 2), source="pluggy", external_id="t2"),
        ])
        await session.commit()
        resp = await client.post(
            f"/api/price-history/assets/{asset.id}/fill", json={"symbol": "PETR4.SA"}, headers=auth_headers
        )
        assert resp.json()["status"] == "filled", resp.text
        # The placeholder stays as it was, and is still read as one: filled-in
        # values never count when it is recognized as the holding's first value.
        on_placeholder_day = [(v.source, v.amount) for v in await _values(session, asset) if v.date == date(2026, 3, 2)]
        assert on_placeholder_day == [("sync", D("500"))]
        series = dict((await _load_asset_native_values(session, [asset], use_gross=True))[str(asset.id)])
        assert series[date(2026, 3, 2)] == 600.0
        assert series[date(2026, 2, 2)] == 300.0
    finally:
        set_market_price_provider(None)


@pytest.mark.asyncio
async def test_a_close_filled_in_for_the_purchase_day_is_not_taken_for_the_placeholder(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    """A connection that sends no purchase date leaves no placeholder: only a
    value of the holding's own is ever one, so the purchase day's close counts."""
    set_market_price_provider(
        FakeHistory({"PETR4.SA": ("BRL", [(d, D("31.50")) for d in weekdays(date(2026, 1, 1), FIRST_VALUE)])})
    )
    try:
        asset = Asset(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="PETROBRAS PN",
            type="investment", currency="BRL", valuation_method="manual", source="pluggy", external_id="h1",
            connection_id=await _connection_id(session, test_user, test_workspace),
            units=D("100"), purchase_date=date(2026, 1, 5), purchase_price=D("3000"),
        )
        session.add(asset)
        await session.flush()
        session.add_all([
            AssetValue(asset_id=asset.id, workspace_id=test_workspace.id, amount=D("3200"), date=FIRST_VALUE, source="sync"),
            AssetValue(asset_id=asset.id, workspace_id=test_workspace.id, amount=D("3200"), date=FIRST_VALUE + timedelta(days=1),
                       source="sync"),
            AssetTransaction(asset_id=asset.id, workspace_id=test_workspace.id, kind="buy", quantity=D("100"),
                             price=D("30"), date=date(2026, 1, 5), source="pluggy", external_id="t1"),
        ])
        await session.commit()
        resp = await client.post(
            f"/api/price-history/assets/{asset.id}/fill", json={"symbol": "PETR4.SA"}, headers=auth_headers
        )
        assert resp.json()["status"] == "filled", resp.text
        series = dict((await _load_asset_native_values(session, [asset]))[str(asset.id)])
        assert series[date(2026, 1, 5)] == series[date(2026, 1, 6)] == 3150.0
    finally:
        set_market_price_provider(None)


@pytest.mark.asyncio
@pytest.mark.parametrize("source,price", [("sync", None), ("sync", D("33")), ("manual", None)])
async def test_without_a_fill_the_first_value_on_the_purchase_day_is_left_out(
    session: AsyncSession, test_user, test_workspace, source, price
):
    """Whoever it is from: that day is worth what the trade paid, with or without this."""
    asset = Asset(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="PETROBRAS PN",
        type="investment", currency="BRL", valuation_method="manual", source="pluggy", external_id="h1",
        connection_id=await _connection_id(session, test_user, test_workspace),
        units=D("100"), purchase_date=date(2026, 1, 5), purchase_price=D("3000"),
    )
    session.add(asset)
    await session.flush()
    session.add_all([
        AssetValue(asset_id=asset.id, workspace_id=test_workspace.id, amount=D("3300"), price=price, date=date(2026, 1, 5), source=source),
        AssetValue(asset_id=asset.id, workspace_id=test_workspace.id, amount=D("3200"), date=FIRST_VALUE, source="sync"),
        AssetTransaction(asset_id=asset.id, workspace_id=test_workspace.id, kind="buy", quantity=D("100"),
                         price=D("30"), date=date(2026, 1, 5), source="pluggy", external_id="t1"),
    ])
    await session.commit()
    series = dict((await _load_asset_native_values(session, [asset]))[str(asset.id)])
    assert series == {date(2026, 1, 5): 3000.0, FIRST_VALUE: 3200.0}


@pytest.mark.asyncio
@pytest.mark.parametrize("source,price,counts", [
    ("sync", None, False), ("sync", D("33"), True), ("manual", None, True),
])
async def test_only_the_placeholder_is_left_out_after_filled_in_days(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, source, price, counts
):
    """A provider can date the purchase later than the first trade, and the sync
    writes its placeholder on that day, without a unit price. A balance the
    provider reported on it and a value someone enters for it count."""
    dated = date(2026, 1, 20)
    set_market_price_provider(
        FakeHistory({"PETR4.SA": ("BRL", [(d, D("31.50")) for d in weekdays(date(2026, 1, 1), FIRST_VALUE)])})
    )
    try:
        asset = Asset(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="PETROBRAS PN",
            type="investment", currency="BRL", valuation_method="manual", source="pluggy", external_id="h1",
            connection_id=await _connection_id(session, test_user, test_workspace),
            units=D("100"), purchase_date=dated, purchase_price=D("3300"),
        )
        session.add(asset)
        await session.flush()
        session.add_all([
            AssetValue(asset_id=asset.id, workspace_id=test_workspace.id, amount=D("3300"), price=price, date=dated, source=source),
            AssetValue(asset_id=asset.id, workspace_id=test_workspace.id, amount=D("3200"), price=D("32"), date=FIRST_VALUE,
                       source="sync"),
            AssetTransaction(asset_id=asset.id, workspace_id=test_workspace.id, kind="buy", quantity=D("100"),
                             price=D("30"), date=date(2026, 1, 5), source="pluggy", external_id="t1"),
        ])
        await session.commit()
        resp = await client.post(
            f"/api/price-history/assets/{asset.id}/fill", json={"symbol": "PETR4.SA"}, headers=auth_headers
        )
        assert resp.json()["status"] == "filled", resp.text
        series = dict((await _load_asset_native_values(session, [asset]))[str(asset.id)])
        assert series[dated - timedelta(days=1)] == series[dated + timedelta(days=1)] == 3150.0
        assert series.get(dated) == (3300.0 if counts else None)
    finally:
        set_market_price_provider(None)


@pytest.mark.asyncio
async def test_filled_values_follow_the_ledger_when_it_changes(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, provider
):
    """A filled-in value is a price: a buy added inside the filled days raises
    the chart from its date, and deleting the backdated buy that opened the gap
    takes the days it held off the chart and the value history."""
    asset = await _market_holding(session, test_user, test_workspace, first_price=AAPL_FIRST_VALUE_CLOSE)
    await client.post(f"/api/price-history/assets/{asset.id}/fill", json={"symbol": "AAPL"}, headers=auth_headers)
    prices = {v.date: D(str(v.price)) for v in await _values(session, asset, "history")}

    added = await client.post(
        f"/api/assets/{asset.id}/transactions",
        json={"kind": "buy", "quantity": 5, "price": 130, "date": "2026-03-02"},
        headers=auth_headers,
    )
    assert added.status_code in (200, 201), added.text
    series = dict((await _load_asset_native_values(session, [asset]))[str(asset.id)])
    assert series[date(2026, 2, 27)] == float(prices[date(2026, 2, 27)] * 10)
    assert series[date(2026, 3, 3)] == float(prices[date(2026, 3, 3)] * 15)

    opening = (await session.execute(
        select(AssetTransaction).where(AssetTransaction.asset_id == asset.id, AssetTransaction.date == date(2026, 1, 5))
    )).scalar_one()
    deleted = await client.delete(f"/api/assets/transactions/{opening.id}", headers=auth_headers)
    assert deleted.status_code == 200, deleted.text
    series = dict((await _load_asset_native_values(session, [asset]))[str(asset.id)])
    assert min(series) == date(2026, 3, 2)
    assert series[date(2026, 3, 3)] == float(prices[date(2026, 3, 3)] * 5)

    listed = (await client.get(f"/api/assets/{asset.id}/values", headers=auth_headers)).json()
    filled = [v for v in listed if v["source"] == "history"]
    assert min(v["date"] for v in filled) == "2026-03-02"
    assert {v["date"]: v["amount"] for v in filled}["2026-03-03"] == float(prices[date(2026, 3, 3)] * 5)


@pytest.mark.asyncio
async def test_ledger_holding_with_only_filled_prices_still_loads(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, provider
):
    asset = await _market_holding(session, test_user, test_workspace, first_price=AAPL_FIRST_VALUE_CLOSE)
    response = await client.post(
        f"/api/price-history/assets/{asset.id}/fill",
        json={"symbol": "AAPL"},
        headers=auth_headers,
    )
    assert response.status_code == 200, response.text
    prices = {
        value.date: value.price
        for value in await _values(session, asset)
        if value.source == "history"
    }

    await session.execute(
        delete(AssetValue).where(
            AssetValue.asset_id == asset.id,
            AssetValue.source != "history",
        )
    )
    await session.commit()

    series = dict((await _load_asset_native_values(session, [asset]))[str(asset.id)])
    january_price = prices[date(2026, 1, 5)]

    assert january_price is not None
    assert series[date(2026, 1, 5)] == float(january_price * 10)


@pytest.mark.asyncio
async def test_a_split_the_ledger_does_not_record_stores_nothing(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    """The source splits 2-for-1 on 2 Mar while 10 shares are held; the ledger
    has no split. Prices and trades agree on both sides, the split does not."""
    split_day = date(2026, 3, 2)
    quoted = unadjust_for_splits([(d, D("50")) for d in weekdays(date(2026, 1, 5), FIRST_VALUE)], [(split_day, D("2"))])
    set_market_price_provider(FakeHistory({"AAPL": ("USD", quoted, [(split_day, D("2"))])}))
    try:
        asset = await _market_holding(session, test_user, test_workspace, first_price=D("50"))
        resp = await client.post(
            f"/api/price-history/assets/{asset.id}/fill", json={"symbol": "AAPL"}, headers=auth_headers
        )
        # The one disagreement the person can fix gets its own answer.
        assert resp.json() == {"status": "split_missing", "filled": 0, "checked_from": None}
    finally:
        set_market_price_provider(None)


def test_a_ledger_split_the_source_does_not_know_is_another_instrument():
    """Two ledger splits a day apart and one source split: the source split
    matches only one of them."""
    trades = [(date(2026, 3, 2), "buy", D("10"), D("100"))]
    splits = [(date(2026, 3, 9), 1, 2, False), (date(2026, 3, 11), 1, 2, False)]
    quoted = unadjust_for_splits([(d, D("50")) for d in weekdays(date(2026, 2, 23), FIRST_VALUE)], [(date(2026, 3, 10), D("2"))])
    history = DailyCloses("USD", quoted, [(date(2026, 3, 10), D("2"))])
    reference = StoredPoint(FIRST_VALUE, D("2000"), D("50"), "sync")
    gap = Gap(date(2026, 3, 2), date(2026, 5, 31), reference, date(2026, 5, 31))
    plan = plan_fill(gap, history, "USD", Shares(trades, splits), trades, set(), reference_value_is_read=False)
    assert plan.status == "mismatch"


@pytest.mark.asyncio
async def test_a_holding_that_changes_during_the_fetch_is_fetched_again(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    """An earlier buy recorded while the first fetch is out widens the gap: the
    fill fetches the wider range instead of filling half of it."""
    asset_holder: dict[str, Asset] = {}

    async def add_earlier_buy(call: int):
        if call == 1:
            session.add(AssetTransaction(
                asset_id=asset_holder["asset"].id, workspace_id=test_workspace.id, kind="buy",
                quantity=D("5"), price=D("98"), date=date(2025, 12, 1),
            ))
            await session.commit()

    fake = FakeHistory({"AAPL": ("USD", AAPL)}, on_fetch=add_earlier_buy)
    set_market_price_provider(fake)
    try:
        asset_holder["asset"] = await _market_holding(session, test_user, test_workspace, first_price=AAPL_FIRST_VALUE_CLOSE)
        resp = await client.post(
            f"/api/price-history/assets/{asset_holder['asset'].id}/fill", json={"symbol": "AAPL"}, headers=auth_headers
        )
        assert resp.json()["status"] == "filled"
        # Each request starts a week before the gap, for a purchase on a non-trading day.
        assert [start for _, start, _ in fake.calls] == [date(2025, 12, 29), date(2025, 11, 24)]
        filled = await _values(session, asset_holder["asset"], "history")
        assert filled[0].date == date(2025, 12, 1)
    finally:
        set_market_price_provider(None)


@pytest.mark.asyncio
async def test_performance_follows_a_trade_the_provider_reports_inside_the_filled_days(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, monkeypatch
):
    """Filled-in days are prices, not provider snapshots: a buy reported later
    inside them lands on its own date as a flow, not as a gain."""
    from sqlalchemy import update

    from app.services import asset_service, portfolio_performance_service

    # A year that covers the January buy and the July value, whenever this runs.
    for module in (asset_service, portfolio_performance_service):
        monkeypatch.setattr(module, "app_today", lambda: date(2026, 7, 2))

    async def performance(asset_id):
        resp = await client.get(
            "/api/assets/performance", params={"period": "1y", "asset_ids": [str(asset_id)]}, headers=auth_headers
        )
        assert resp.status_code == 200, resp.text
        return resp.json()

    set_market_price_provider(FakeHistory({"PETR4.SA": ("BRL", [(d, D("30")) for d in weekdays(date(2026, 1, 1), FIRST_VALUE)])}))
    try:
        asset = Asset(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="PETROBRAS PN",
            type="investment", currency="BRL", valuation_method="manual", source="pluggy", external_id="h1",
            connection_id=await _connection_id(session, test_user, test_workspace),
            units=D("10"),
        )
        session.add(asset)
        await session.flush()
        session.add_all([
            AssetValue(asset_id=asset.id, workspace_id=test_workspace.id, amount=D("300"), price=D("30"),
                       date=FIRST_VALUE, source="sync"),
            AssetValue(asset_id=asset.id, workspace_id=test_workspace.id, amount=D("330"), price=D("33"),
                       date=date(2026, 7, 1), source="sync"),
            AssetTransaction(asset_id=asset.id, workspace_id=test_workspace.id, kind="buy", quantity=D("10"),
                             price=D("30"), date=date(2026, 1, 5), source="pluggy", external_id="t1"),
        ])
        await session.commit()
        resp = await client.post(
            f"/api/price-history/assets/{asset.id}/fill", json={"symbol": "PETR4.SA"}, headers=auth_headers
        )
        assert resp.json()["status"] == "filled", resp.text
        assert round((await performance(asset.id))["portfolio_return"], 2) == 10.0

        session.add(AssetTransaction(asset_id=asset.id, workspace_id=test_workspace.id, kind="buy", quantity=D("10"),
                                     price=D("30"), date=date(2026, 2, 2), source="pluggy", external_id="t2"))
        await session.execute(update(AssetValue).where(AssetValue.asset_id == asset.id, AssetValue.date == FIRST_VALUE).values(amount=D("600")))
        await session.execute(update(AssetValue).where(AssetValue.asset_id == asset.id, AssetValue.date == date(2026, 7, 1)).values(amount=D("660")))
        await session.execute(update(Asset).where(Asset.id == asset.id).values(units=D("20")))
        await session.commit()
        assert round((await performance(asset.id))["portfolio_return"], 2) == 10.0
    finally:
        set_market_price_provider(None)


@pytest.mark.asyncio
async def test_a_holding_without_a_ledger_is_not_offered(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, provider
):
    """Without trades Securo does not know how many shares were held before
    the first value: a fill would be a guess. Nor when the provider's trades
    do not add up to what it reports. A filled-in day left behind once the
    ledger is gone counts nowhere."""
    no_trades = Asset(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="PETROBRAS PN",
        type="investment", currency="BRL", valuation_method="manual", source="pluggy", external_id="h1",
        connection_id=await _connection_id(session, test_user, test_workspace),
        units=D("100"), purchase_date=date(2026, 1, 5), purchase_price=D("3000"),
    )
    partial = Asset(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="VALE ON",
        type="investment", currency="BRL", valuation_method="manual", source="pluggy", external_id="h2",
        connection_id=await _connection_id(session, test_user, test_workspace), units=D("100"),
    )
    session.add_all([no_trades, partial])
    await session.flush()
    session.add_all([
        AssetValue(asset_id=no_trades.id, workspace_id=test_workspace.id, amount=D("3000"), date=date(2026, 1, 5), source="sync"),
        AssetValue(asset_id=no_trades.id, workspace_id=test_workspace.id, amount=D("3500"), price=D("35"), date=FIRST_VALUE, source="sync"),
        AssetValue(asset_id=partial.id, workspace_id=test_workspace.id, amount=D("3500"), price=D("35"), date=FIRST_VALUE, source="sync"),
        AssetTransaction(asset_id=partial.id, workspace_id=test_workspace.id, kind="buy", quantity=D("10"),
                         price=D("30"), date=date(2026, 1, 5), source="pluggy", external_id="t1"),
    ])
    asset = await _market_holding(session, test_user, test_workspace, first_price=AAPL_FIRST_VALUE_CLOSE)
    gaps = (await client.get("/api/price-history/gaps", headers=auth_headers)).json()["gaps"]
    assert [g["asset_id"] for g in gaps] == [str(asset.id)]

    resp = await client.post(f"/api/price-history/assets/{asset.id}/fill", json={"symbol": "AAPL"}, headers=auth_headers)
    assert resp.json()["status"] == "filled", resp.text
    stored = [(v.date, v.price) for v in await _values(session, asset, "history")]
    assert stored
    opening = (await session.execute(select(AssetTransaction).where(AssetTransaction.asset_id == asset.id))).scalar_one()
    assert (await client.delete(f"/api/assets/transactions/{opening.id}", headers=auth_headers)).status_code == 200
    await session.refresh(asset)
    # The rows stay, to be removed by hand; only the readers leave them out.
    assert [(v.date, v.price) for v in await _values(session, asset, "history")] == stored
    series = (await _load_asset_native_values(session, [asset]))[str(asset.id)]
    assert [d for d, _ in series if d < FIRST_VALUE] == []
    listed = (await client.get(f"/api/assets/{asset.id}/values", headers=auth_headers)).json()
    assert [v for v in listed if v["source"] == "history"] == []


@pytest.mark.asyncio
async def test_a_close_the_price_column_cannot_hold_is_left_out(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, provider
):
    """Absurd closes among good ones: those days are skipped, the rest stored.
    One share, so the day's amount would fit and only its price does not."""
    from sqlalchemy import update

    asset = await _market_holding(session, test_user, test_workspace, first_price=AAPL_FIRST_VALUE_CLOSE)
    await session.execute(update(AssetTransaction).where(AssetTransaction.asset_id == asset.id).values(quantity=D("1")))
    await session.execute(update(AssetValue).where(AssetValue.asset_id == asset.id).values(amount=AAPL_FIRST_VALUE_CLOSE))
    await session.execute(update(Asset).where(Asset.id == asset.id).values(units=D("1")))
    await session.commit()
    # Too large for the column, too large to even round to its scale, and so
    # small it would round to zero.
    bad = {date(2026, 3, 2): D("5e12"), date(2026, 3, 3): D("1e23"), date(2026, 3, 4): D("0.0000004")}
    provider.closes["AAPL"] = ("USD", [(d, bad.get(d, c)) for d, c in AAPL])
    resp = await client.post(f"/api/price-history/assets/{asset.id}/fill", json={"symbol": "AAPL"}, headers=auth_headers)
    assert resp.json()["status"] == "filled", resp.text
    days = {v.date for v in await _values(session, asset, "history")}
    assert not days & bad.keys() and date(2026, 3, 5) in days


@pytest.mark.asyncio
async def test_nothing_is_written_in_a_workspace_suspended_during_the_request(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, provider
):
    """Both writes take the workspace held active before the holding's lock
    (ADR 0052): a suspension that won the race answers 403 and keeps the rows."""
    from fastapi import HTTPException
    from sqlalchemy import update

    from app.core.workspace_context import WorkspaceContext
    from app.models.workspace import Workspace, WorkspaceMember
    from app.services.price_history_service import fill_from_symbol, remove_filled

    asset = await _market_holding(session, test_user, test_workspace, first_price=AAPL_FIRST_VALUE_CLOSE)
    resp = await client.post(f"/api/price-history/assets/{asset.id}/fill", json={"symbol": "AAPL"}, headers=auth_headers)
    assert resp.json()["status"] == "filled", resp.text
    filled = len(await _values(session, asset, "history"))
    unfilled = await _market_holding(session, test_user, test_workspace, first_price=AAPL_FIRST_VALUE_CLOSE)

    member = (await session.execute(
        select(WorkspaceMember).where(WorkspaceMember.workspace_id == test_workspace.id)
    )).scalars().first()
    assert member is not None
    ctx = WorkspaceContext(workspace=test_workspace, member=member, user=test_user)
    await session.execute(update(Workspace).where(Workspace.id == test_workspace.id).values(status="suspended"))
    await session.commit()
    with pytest.raises(HTTPException) as refused:
        await remove_filled(session, ctx, asset.id)
    assert refused.value.status_code == 403
    with pytest.raises(HTTPException) as refused:
        await fill_from_symbol(session, ctx, unfilled.id, "AAPL", provider)
    assert refused.value.status_code == 403
    assert len(await _values(session, asset, "history")) == filled
    assert await _values(session, unfilled, "history") == []


@pytest.mark.asyncio
async def test_a_market_priced_holding_is_filled_from_its_own_ticker(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, provider
):
    asset = await _market_holding(session, test_user, test_workspace, first_price=AAPL_FIRST_VALUE_CLOSE)
    resp = await client.post(
        f"/api/price-history/assets/{asset.id}/fill", json={"symbol": "SOMETHING.ELSE"}, headers=auth_headers
    )
    assert resp.json()["status"] == "filled"
    assert {symbol for symbol, _, _ in provider.calls} == {"AAPL"}


@pytest.mark.asyncio
async def test_a_value_reported_on_a_filled_day_wins_everywhere(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, provider
):
    """A statement entered for a day that has a filled-in value: the
    holding's chart, its value history, the portfolio series and its latest
    value all use the statement, whichever row was written first."""
    from app.services.asset_service import _get_value_as_of, get_asset_value_trend

    asset = await _market_holding(session, test_user, test_workspace, first_price=AAPL_FIRST_VALUE_CLOSE)
    resp = await client.post(f"/api/price-history/assets/{asset.id}/fill", json={"symbol": "AAPL"}, headers=auth_headers)
    assert resp.json()["status"] == "filled", resp.text
    statement_day = date(2026, 3, 31)
    session.add(AssetValue(asset_id=asset.id, workspace_id=test_workspace.id, amount=D("5000"), date=statement_day,
                           source="manual"))
    await session.commit()

    series = (await _load_asset_native_values(session, [asset]))[str(asset.id)]
    assert [v for d, v in series if d == statement_day] == [5000.0]
    trend = await get_asset_value_trend(session, asset.id, test_workspace.id)
    assert trend is not None
    assert [p["amount"] for p in trend if p["date"] == statement_day.isoformat()] == [5000.0]
    listed = (await client.get(f"/api/assets/{asset.id}/values", headers=auth_headers)).json()
    assert [(v["source"], v["amount"]) for v in listed if v["date"] == statement_day.isoformat()] == [("manual", 5000.0)]
    latest = await _get_value_as_of(session, asset.id, date(2026, 4, 15))
    assert latest is not None and latest.source == "manual"



@pytest.mark.asyncio
async def test_a_filled_day_before_the_first_buy_is_no_observation(
    client: AsyncClient, session: AsyncSession, test_user: User, test_workspace, auth_headers: dict
):
    """Filled from 5 Jan, then the buy moved to 2 Mar: the January closes stay
    on disk, but Performance observes the holding only from 2 Mar."""
    from sqlalchemy import update

    from app.services.asset_service import get_portfolio_trend
    from app.services.portfolio_performance_service import _asset_observation_starts

    set_market_price_provider(FakeHistory({"AAPL": ("USD", [(d, D("100")) for d in weekdays(date(2025, 12, 1), FIRST_VALUE)])}))
    try:
        asset = await _market_holding(session, test_user, test_workspace, first_price=D("100"))
        resp = await client.post(f"/api/price-history/assets/{asset.id}/fill", json={"symbol": "AAPL"}, headers=auth_headers)
        assert resp.json()["status"] == "filled", resp.text
        await session.execute(
            update(AssetTransaction).where(AssetTransaction.asset_id == asset.id).values(date=date(2026, 3, 2))
        )
        await session.commit()
        assert date(2026, 1, 5) in {v.date for v in await _values(session, asset, "history")}
        trend_rows = (await get_portfolio_trend(session, test_workspace.id, test_user.id, primary_currency="USD", use_gross_values=True, asset_ids=[asset.id]))["trend"]
        starts = await _asset_observation_starts(session, [asset], FIRST_VALUE, trend_rows)
        assert starts[str(asset.id)] == date(2026, 3, 2)
    finally:
        set_market_price_provider(None)


@pytest.mark.asyncio
async def test_filled_values_count_nowhere_once_the_holding_is_no_longer_valued_from_its_ledger(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    """A connected holding filled in, then its connection removed: every
    reader drops the filled-in days at once, the portfolio and Performance
    as well as the holding's own chart."""
    from sqlalchemy import update

    from app.services.asset_service import get_asset_value_trend, get_portfolio_trend
    from app.services.portfolio_performance_service import _asset_observation_starts

    set_market_price_provider(FakeHistory({"PETR4.SA": ("BRL", [(d, D("30")) for d in weekdays(date(2026, 1, 1), FIRST_VALUE)])}))
    try:
        asset = Asset(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="PETROBRAS PN",
            type="investment", currency="BRL", valuation_method="manual", source="pluggy", external_id="h1",
            connection_id=await _connection_id(session, test_user, test_workspace), units=D("10"),
        )
        session.add(asset)
        await session.flush()
        session.add_all([
            AssetValue(asset_id=asset.id, workspace_id=test_workspace.id, amount=D("300"), price=D("30"),
                       date=FIRST_VALUE, source="sync"),
            AssetTransaction(asset_id=asset.id, workspace_id=test_workspace.id, kind="buy", quantity=D("10"),
                             price=D("30"), date=date(2026, 1, 5), source="pluggy", external_id="t1"),
        ])
        await session.commit()
        resp = await client.post(f"/api/price-history/assets/{asset.id}/fill", json={"symbol": "PETR4.SA"}, headers=auth_headers)
        assert resp.json()["status"] == "filled", resp.text
        trend_rows = (await get_portfolio_trend(session, test_workspace.id, test_user.id, use_gross_values=True, asset_ids=[asset.id]))["trend"]
        starts = await _asset_observation_starts(session, [asset], FIRST_VALUE, trend_rows)
        assert starts[str(asset.id)] == date(2026, 1, 5)

        await session.execute(update(Asset).where(Asset.id == asset.id).values(connection_id=None))
        await session.commit()
        await session.refresh(asset)
        for use_gross in (False, True):
            series = (await _load_asset_native_values(session, [asset], use_gross=use_gross))[str(asset.id)]
            assert date(2026, 2, 2) not in dict(series)
        trend = await get_asset_value_trend(session, asset.id, test_workspace.id) or []
        assert "2026-02-02" not in {p["date"] for p in trend}
        trend_rows = (await get_portfolio_trend(session, test_workspace.id, test_user.id, use_gross_values=True, asset_ids=[asset.id]))["trend"]
        starts = await _asset_observation_starts(session, [asset], FIRST_VALUE, trend_rows)
        assert starts[str(asset.id)] == FIRST_VALUE
        gaps = (await client.get("/api/price-history/gaps", headers=auth_headers)).json()
        assert gaps["gaps"] == [] and gaps["filled_asset_ids"] == [str(asset.id)]
    finally:
        set_market_price_provider(None)


@pytest.mark.asyncio
async def test_a_synced_holding_priced_by_its_ticker_counts_filled_values_while_its_trades_add_up(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace
):
    """A synced holding linked to a ticker (ADR 0081) is filled from that
    ticker, and its filled-in days count only while its trades add up to the
    units the provider reports: past that, the chart is its stored values."""
    from sqlalchemy import update

    from app.services.asset_service import get_asset_value_trend

    # The day checked closes off the trade's and the stored price, so the
    # value can only have come from the ticker's history.
    closes = [(d, D("31") if d == date(2026, 2, 2) else D("30")) for d in weekdays(date(2026, 1, 1), FIRST_VALUE)]
    set_market_price_provider(FakeHistory({"PETR4.SA": ("BRL", closes)}))
    try:
        asset = Asset(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="PETROBRAS PN",
            type="investment", currency="BRL", valuation_method="market_price", ticker="PETR4.SA",
            source="pluggy", external_id="h1",
            connection_id=await _connection_id(session, test_user, test_workspace), units=D("10"),
        )
        session.add(asset)
        await session.flush()
        session.add_all([
            AssetValue(asset_id=asset.id, workspace_id=test_workspace.id, amount=D("300"), price=D("30"),
                       date=FIRST_VALUE, source="sync"),
            AssetTransaction(asset_id=asset.id, workspace_id=test_workspace.id, kind="buy", quantity=D("10"),
                             price=D("30"), date=date(2026, 1, 5), source="pluggy", external_id="t1"),
        ])
        await session.commit()
        gaps = (await client.get("/api/price-history/gaps", headers=auth_headers)).json()["gaps"]
        assert [(g["asset_id"], g["symbol"]) for g in gaps] == [(str(asset.id), "PETR4.SA")]
        resp = await client.post(f"/api/price-history/assets/{asset.id}/fill", json={"symbol": "PETR4.SA"}, headers=auth_headers)
        assert resp.json()["status"] == "filled", resp.text
        series = dict((await _load_asset_native_values(session, [asset]))[str(asset.id)])
        assert series[date(2026, 2, 2)] == 310.0

        # The provider now reports units the trades do not explain.
        await session.execute(update(Asset).where(Asset.id == asset.id).values(units=D("15")))
        await session.commit()
        await session.refresh(asset)
        series = dict((await _load_asset_native_values(session, [asset]))[str(asset.id)])
        assert date(2026, 2, 2) not in series and series[FIRST_VALUE] == 300.0
        trend = {p["date"]: p["amount"] for p in await get_asset_value_trend(session, asset.id, test_workspace.id) or []}
        assert "2026-02-02" not in trend and trend[FIRST_VALUE.isoformat()] == 300.0
        assert (await client.get("/api/price-history/gaps", headers=auth_headers)).json()["gaps"] == []
    finally:
        set_market_price_provider(None)


@pytest.mark.asyncio
async def test_a_day_sold_out_keeps_its_chart_point_but_no_filled_row(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, provider
):
    asset = await _market_holding(session, test_user, test_workspace, first_price=AAPL_FIRST_VALUE_CLOSE)
    await client.post(f"/api/price-history/assets/{asset.id}/fill", json={"symbol": "AAPL"}, headers=auth_headers)
    for kind, day in (("sell", "2026-03-02"), ("buy", "2026-03-16")):
        resp = await client.post(
            f"/api/assets/{asset.id}/transactions",
            json={"kind": kind, "quantity": 10, "price": 130, "date": day}, headers=auth_headers,
        )
        assert resp.status_code in (200, 201), resp.text
    listed = (await client.get(f"/api/assets/{asset.id}/values", headers=auth_headers)).json()
    filled_days = {v["date"] for v in listed if v["source"] == "history"}
    assert "2026-03-02" not in filled_days and "2026-03-09" not in filled_days and "2026-03-16" in filled_days
    # The chart keeps the sale's day at nothing held, and nothing above zero
    # until the buy back.
    from app.services.asset_service import get_asset_value_trend

    trend = {p["date"]: p["amount"] for p in await get_asset_value_trend(session, asset.id, test_workspace.id) or []}
    assert trend["2026-03-02"] == 0 and trend["2026-03-16"] > 0
    assert all(amount == 0 for day, amount in trend.items() if "2026-03-02" <= day < "2026-03-16")


@pytest.mark.asyncio
async def test_an_archived_holding_is_not_filled(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, provider
):
    asset = await _market_holding(session, test_user, test_workspace, first_price=AAPL_FIRST_VALUE_CLOSE)
    asset.is_archived = True
    await session.commit()
    resp = await client.post(f"/api/price-history/assets/{asset.id}/fill", json={"symbol": "AAPL"}, headers=auth_headers)
    assert resp.json() == {"status": "no_gap", "filled": 0, "checked_from": None}
    assert provider.calls == []


@pytest.mark.asyncio
async def test_synced_fixed_income_has_no_market_gap(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user, test_workspace, provider
):
    """The same connected holding with reconciled trades is offered as an
    equity and left out as fixed income: a balance has no market symbol."""
    from sqlalchemy import update

    asset = Asset(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Holding",
        type="investment", currency="USD", valuation_method="manual", source="pluggy", external_id="h1",
        connection_id=await _connection_id(session, test_user, test_workspace), units=D("10"),
        external_metadata={"type": "EQUITY"},
    )
    session.add(asset)
    await session.flush()
    session.add_all([
        AssetValue(asset_id=asset.id, workspace_id=test_workspace.id, amount=D("1100"), price=D("110"),
                   date=FIRST_VALUE, source="sync"),
        AssetTransaction(asset_id=asset.id, workspace_id=test_workspace.id, kind="buy", quantity=D("10"),
                         price=D("100"), date=date(2026, 1, 5), source="pluggy", external_id="t1"),
    ])
    await session.commit()
    gaps = (await client.get("/api/price-history/gaps", headers=auth_headers)).json()["gaps"]
    assert [g["asset_id"] for g in gaps] == [str(asset.id)]
    await session.execute(update(Asset).where(Asset.id == asset.id).values(external_metadata={"type": "FIXED_INCOME"}))
    await session.commit()
    gaps = (await client.get("/api/price-history/gaps", headers=auth_headers)).json()["gaps"]
    assert gaps == []



# --- The shared cache -------------------------------------------------------


@pytest.mark.asyncio
async def test_yahoo_history_is_cached_by_symbol_and_range(monkeypatch):
    """Two holdings of one symbol, in any workspaces, cost one request."""
    from app.providers import market_data_guard
    from app.providers.market_price import YFinanceProvider

    store: dict[str, object] = {}

    async def read(kind, key):
        return store.get(f"{kind}:{key}")

    async def write(kind, key, value, ttl):
        store[f"{kind}:{key}"] = value

    async def slot():
        return True

    requests: list[str] = []

    def history_sync(symbol, start, today):
        requests.append(symbol)
        return DailyCloses("USD", [(date(2026, 1, 5), D("100")), (date(2026, 1, 6), D("101"))])

    monkeypatch.setattr(market_data_guard, "read", read)
    monkeypatch.setattr(market_data_guard, "write", write)
    monkeypatch.setattr(market_data_guard, "take_call_slot", slot)
    monkeypatch.setattr(YFinanceProvider, "_history_sync", staticmethod(history_sync))

    yahoo = YFinanceProvider()
    first = await yahoo.get_daily_closes("aapl", date(2026, 1, 5), date(2026, 1, 5))
    second = await yahoo.get_daily_closes("AAPL", date(2026, 1, 5), date(2026, 1, 6))
    assert requests == ["AAPL"]
    assert first == DailyCloses("USD", [(date(2026, 1, 5), D("100"))])
    assert second is not None and len(second.closes) == 2
