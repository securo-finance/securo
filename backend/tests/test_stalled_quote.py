"""A synced holding whose market quote stopped moving is worth what its broker says.

Yahoo keeps answering the last close of a listing nobody trades, with volume 0,
for months. Units times that close can be far from the value the broker reports
(ADR 0107). These run the real Yahoo provider over canned daily rows, so the
rows, the cache and the three writers (sync, sweep, single refresh) are covered
together.
"""

from __future__ import annotations

import uuid
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from itertools import permutations
from typing import Any, Literal, Optional
from unittest.mock import patch

import pandas as pd
import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import redis as redis_core
from app.core.app_clock import app_today
from app.models.asset import (
    PROVIDER_UNIT_VALUE_METADATA_KEY,
    STALLED_QUOTE_METADATA_KEY,
    Asset,
)
from app.models.asset_split_suggestion import AssetSplitSuggestion
from app.models.asset_value import AssetValue
from app.models.bank_connection import BankConnection
from app.models.user import User
from app.providers.base import HoldingData, HoldingTradeData
from app.providers.market_price import (
    _CLOSE_CACHE_KIND,
    _QUOTE_CACHE_KIND,
    QuoteActivity,
    YFinanceProvider,
    set_market_price_provider,
)
from app.services import asset_service, stalled_quote
from app.services.connection_service import _sync_holdings
from tests.test_sync_holdings import (  # noqa: F401 - autouse fixture
    _MockProvider,
    _register_mock_provider,
)

SYMBOL = "XPIN11.SA"
UNITS = Decimal("10")
# (close, volume) per session, oldest first; the last one is yesterday's.
Rows = list[tuple[Optional[float], Optional[float]]]

LAST_TRADE: Rows = [(61.5, 900), (62.04, 1200)]
STALLED: Rows = LAST_TRADE + [(62.04, 0)] * 6


def _utc_today() -> date:
    return datetime.now(timezone.utc).date()


def _frame(rows: Rows, *, today: Optional[tuple[Optional[float], Optional[float]]] = None) -> pd.DataFrame:
    days = [_utc_today() - timedelta(days=len(rows) - i) for i in range(len(rows))]
    if today is not None:
        days, rows = [*days, _utc_today()], [*rows, today]
    return pd.DataFrame(
        {"Close": [r[0] for r in rows], "Volume": [r[1] for r in rows]},
        index=pd.DatetimeIndex([pd.Timestamp(d) for d in days]),
        dtype=float,
    )


class _Yahoo:
    """yfinance's two entry points over one frame of daily rows per symbol."""

    def __init__(self) -> None:
        self.frames: dict[str, pd.DataFrame] = {}
        self.currency = "BRL"
        self.downloads = 0
        # What a single quote answers, when it isn't the last row's close.
        self.last_price: Optional[float] = None

    def download(self, tickers: list[str], **_: Any) -> pd.DataFrame:
        self.downloads += 1
        return pd.concat({s: self.frames[s] for s in tickers if s in self.frames}, axis=1)

    def ticker(self, symbol: str) -> Any:
        yahoo = self

        class _Fast(dict):
            def _get_1y_prices(self) -> pd.DataFrame:
                return yahoo.frames[symbol]

        class _Ticker:
            info = {"longName": symbol}
            fast_info = _Fast(
                lastPrice=yahoo.last_price or float(yahoo.frames[symbol]["Close"].dropna().iloc[-1]),
                currency=yahoo.currency,
                quoteType="EQUITY",
                exchange="SAO",
            )

        return _Ticker()


@pytest.fixture
def yahoo():
    fake = _Yahoo()
    fake.frames[SYMBOL] = _frame(STALLED)
    set_market_price_provider(YFinanceProvider())
    with patch("yfinance.download", fake.download), patch("yfinance.Ticker", fake.ticker):
        yield fake
    set_market_price_provider(None)


@pytest_asyncio.fixture
async def conn(session: AsyncSession, test_user: User) -> BankConnection:
    connection = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        provider="mock",
        external_id="item-stalled",
        institution_name="Mock Broker",
        credentials={"item_id": "item-stalled"},
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    session.add(connection)
    await session.commit()
    await session.refresh(connection)
    return connection


def _holding(
    unit: str = "28.45",
    *,
    age: Optional[int] = 5,
    quantity: Optional[Decimal] = UNITS,
    currency: str = "BRL",
    metadata: Optional[dict] = None,
) -> HoldingData:
    return HoldingData(
        external_id="inv-1",
        name="Listed fund",
        currency=currency,
        current_value=Decimal(unit) * UNITS,
        quantity=quantity,
        ticker=SYMBOL,
        ticker_quotable=True,
        value_date=None if age is None else app_today() - timedelta(days=age),
        metadata={"status": "ACTIVE", **(metadata or {})},
    )


class _World:
    def __init__(self, session: AsyncSession, user: User, conn: BankConnection) -> None:
        self.session, self.user, self.conn = session, user, conn

    async def sync(self, holding: Optional[HoldingData] = None) -> None:
        if holding is not None:
            _MockProvider._holdings = [holding]
        assert self.conn.credentials is not None
        await _sync_holdings(self.session, self.user.id, self.conn, self.conn.credentials)
        await self.session.commit()

    async def _expire_quotes(self) -> None:
        """Quotes are cached for minutes; each step here is a later run."""
        redis = await redis_core.get_redis()
        for symbol in (SYMBOL, "OLD.L"):
            for kind in (_CLOSE_CACHE_KIND, _QUOTE_CACHE_KIND):
                await redis.delete(f"market:yahoo:{kind}:{symbol}")

    async def sweep(self) -> None:
        await self._expire_quotes()
        assert (await asset_service.refresh_all_market_prices(self.session))["refreshed"] == 1

    async def refresh(self) -> None:
        await self._expire_quotes()
        assert await asset_service.refresh_market_price_asset(self.session, await self.asset())
        await self.session.commit()

    async def asset(self) -> Asset:
        return (
            await self.session.execute(
                select(Asset).where(Asset.user_id == self.user.id).execution_options(populate_existing=True)
            )
        ).scalar_one()

    async def price(self) -> Decimal:
        """The price in use, checked to be the one behind every figure shown."""
        asset = await self.asset()
        point = (
            await self.session.execute(
                select(AssetValue).where(AssetValue.asset_id == asset.id, AssetValue.date == app_today())
            )
        ).scalar_one()
        read = await asset_service.get_asset(self.session, asset.id, asset.workspace_id)
        price, units = Decimal(str(asset.last_price)), Decimal(str(asset.units))
        assert read is not None and read.current_value is not None
        assert Decimal(str(point.price)) == price
        assert Decimal(str(point.amount)) == price * units
        assert Decimal(str(read.current_value)) == price * units
        assert asset.ticker == SYMBOL and asset.valuation_method == "market_price"
        return price

    async def notice(self):
        asset = await self.asset()
        read = await asset_service.get_asset(self.session, asset.id, asset.workspace_id)
        assert read is not None
        return read.stalled_quote


@pytest.fixture
def world(session: AsyncSession, test_user: User, conn: BankConnection, yahoo: _Yahoo) -> _World:
    return _World(session, test_user, conn)


BROKER, QUOTE = Decimal("28.45"), Decimal("62.04")


@pytest.mark.asyncio
async def test_a_first_link_with_a_stalled_quote_takes_the_brokers_value(world: _World):
    await world.sync(_holding())
    assert await world.price() == BROKER


@pytest.mark.asyncio
@pytest.mark.parametrize("order", [("sync", "sweep", "refresh"), ("refresh", "sync", "sweep"), ("sweep", "refresh", "sync")])
async def test_the_writers_agree_in_any_order(world: _World, yahoo: _Yahoo, order: tuple[str, ...]):
    # Linked while it still traded, then the quote stalls.
    yahoo.frames[SYMBOL] = _frame(LAST_TRADE * 4)
    await world.sync(_holding())
    assert await world.price() == QUOTE

    yahoo.frames[SYMBOL] = _frame(STALLED)
    first = order[0]
    if first == "sync":
        # A sync asks Yahoo nothing about a linked holding, so it can't know yet.
        await world.sync()
        assert await world.price() == QUOTE
        order = order[1:]
    for step in order:
        await getattr(world, step)()
        assert await world.price() == BROKER, step


# Daily rows are 32-bit floats, while a single quote is the exact price.
ROW_CLOSE = 62.040000915527344


@pytest.mark.asyncio
@pytest.mark.parametrize("order", [("sweep", "refresh"), ("refresh", "sweep")])
@pytest.mark.parametrize("case", ["old broker value", "gap below a tenth"])
async def test_yahoos_two_answers_are_the_same_quote(world: _World, yahoo: _Yahoo, order: tuple[str, ...], case: str):
    yahoo.frames[SYMBOL] = _frame([(61.5, 900), (ROW_CLOSE, 1200)] + [(ROW_CLOSE, 0)] * 6)
    yahoo.last_price = 62.04
    await world.sync(_holding())
    if case == "old broker value":
        await world.sync(_holding(age=9))
        expected = BROKER
    else:
        await world.sync(_holding("60.00", age=1))
        expected = Decimal("60.00")
    for step in order * 2:
        await getattr(world, step)()
        assert await world.price() == expected, step
        assert await world.notice() is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["sweep", "refresh"])
async def test_todays_exact_price_is_not_a_move(world: _World, yahoo: _Yahoo, step: str):
    yahoo.frames[SYMBOL] = _frame([(61.5, 900), (ROW_CLOSE, 1200)] + [(ROW_CLOSE, 0)] * 6, today=(62.04, 0))
    await world.sync(_holding())
    await getattr(world, step)()
    assert await world.price() == BROKER


@pytest.mark.asyncio
@pytest.mark.parametrize(("live", "expected"), [(63.0, Decimal("63")), (62.04, BROKER)], ids=["moved", "same"])
async def test_a_live_price_ahead_of_the_daily_rows_is_a_move(world: _World, yahoo: _Yahoo, live, expected):
    """Today's row can still be empty while the single quote already has a price."""
    await world.sync(_holding())
    yahoo.frames[SYMBOL] = _frame(STALLED, today=(None, None))
    yahoo.last_price = live
    await world.refresh()
    assert await world.price() == expected
    await world.sync()
    assert await world.price() == expected
    # The daily refresh agrees once the day's row has its close.
    yahoo.frames[SYMBOL] = _frame(STALLED, today=(live, 0))
    for step in ("sweep", "sync", "refresh"):
        await getattr(world, step)()
        assert await world.price() == expected, step


@pytest.mark.asyncio
async def test_a_cent_is_a_move(world: _World, yahoo: _Yahoo):
    await world.sync(_holding())
    yahoo.frames[SYMBOL] = _frame(STALLED, today=(62.05, 0))
    await world.sweep()
    assert await world.price() == Decimal("62.05")


@pytest.mark.asyncio
async def test_a_sync_does_not_bring_back_a_stall_the_market_ended(world: _World):
    """A refresh commits while the sync waits on its provider, holding an older copy."""
    await world.sync(_holding())
    stale = await world.asset()
    metadata = {k: v for k, v in (stale.external_metadata or {}).items() if k != STALLED_QUOTE_METADATA_KEY}
    await world.session.execute(
        update(Asset)
        .where(Asset.id == stale.id)
        .values(external_metadata=metadata, last_price=Decimal("62.5"))
        .execution_options(synchronize_session=False)
    )
    assert STALLED_QUOTE_METADATA_KEY in (stale.external_metadata or {})
    await world.sync(_holding(age=1))
    assert await world.price() == Decimal("62.5")
    assert await world.notice() is None


@pytest.mark.parametrize("units", ["0.00000001", "1E-40"])
def test_a_unit_value_the_price_column_cannot_hold_is_left_out(units: str):
    assert stalled_quote.unit_value_entry(Decimal("1000000"), Decimal(units), "BRL", app_today()) is None


@pytest.mark.asyncio
async def test_a_sync_with_a_fresh_broker_value_switches_without_asking_the_market(world: _World, yahoo: _Yahoo):
    await world.sync(_holding(age=30))
    await world.sweep()
    assert await world.price() == QUOTE
    asked = yahoo.downloads

    await world.sync(_holding(age=1))
    assert await world.price() == BROKER
    assert yahoo.downloads == asked


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rows", "today"),
    [
        (LAST_TRADE * 4, None),
        ([(62.0 + i / 100, 0) for i in range(8)], None),
        (LAST_TRADE + [(62.04, None)] * 6, None),
        (LAST_TRADE + [(62.04, 0)] * 5 + [(62.04, None)], None),
        # yfinance turns a volume Yahoo left out into 0, for every session.
        ([(61.5, 0)] + [(62.04, 0)] * 7, None),
        # Four complete sessions and today's, still open.
        (LAST_TRADE + [(62.04, 0)] * 4, (62.04, 0)),
        # Fewer sessions than the rule needs.
        ([(62.04, 0)] * 4, None),
        # Stalled for days, and trading again right now.
        (STALLED, (62.04, 300)),
        (STALLED, (62.5, 0)),
    ],
    ids=[
        "trades", "price moves without volume", "no volume reported", "one volume missing",
        "never any volume",
        "today is not a complete session", "too few sessions", "trades today", "moves today",
    ],
)
async def test_a_quote_that_is_not_stalled_stays(world: _World, yahoo: _Yahoo, rows: Rows, today):
    yahoo.frames[SYMBOL] = _frame(rows, today=today)
    await world.sync(_holding())
    quoted = Decimal(str(yahoo.frames[SYMBOL]["Close"].iloc[-1]))
    for step in ("sweep", "refresh", "sync"):
        assert await world.price() == quoted
        await getattr(world, step)()
    assert await world.price() == quoted
    assert await world.notice() is None


@pytest.mark.asyncio
async def test_a_cached_answer_says_the_same(world: _World, yahoo: _Yahoo):
    """One request per ticker, and the cache keeps what it said about the sessions."""
    provider = YFinanceProvider()
    closes = [(await provider.get_latest_closes([SYMBOL]))[SYMBOL] for _ in range(2)]
    quotes = [await provider.get_quote(SYMBOL) for _ in range(2)]
    assert yahoo.downloads == 1
    since = _utc_today() - timedelta(days=7)
    assert [a.activity.stalled_since for a in (*closes, *quotes) if a is not None] == [since] * 4
    assert quotes[0] is not None and "activity" not in quotes[0].model_dump()


@pytest.mark.asyncio
async def test_days_without_a_session_do_not_count(world: _World, yahoo: _Yahoo):
    """A batch lines its symbols up on one calendar, so another market's days are empty rows."""
    empty: Rows = [(None, None)]
    yahoo.frames[SYMBOL] = _frame(LAST_TRADE + [(62.04, 0)] * 2 + empty * 2 + [(62.04, 0)] * 3 + empty)
    await world.sync(_holding())
    await world.sweep()
    assert await world.price() == BROKER


@pytest.mark.asyncio
@pytest.mark.parametrize(("unit", "expected"), [("56.41", QUOTE), ("56.40", Decimal("56.40")), ("68.93", QUOTE), ("68.94", Decimal("68.94"))])
async def test_only_a_gap_of_a_tenth_switches(world: _World, unit: str, expected: Decimal):
    """62.04 and 56.40 are exactly a tenth of 56.40 apart: the gap is measured on the broker's value."""
    await world.sync(_holding(unit))
    assert await world.price() == expected


@pytest.mark.parametrize("answers", [("61.599998", "61.60"), ("61.60", "61.599998")])
def test_the_order_of_two_equal_answers_does_not_decide(answers):
    """61.60 is exactly a tenth above 56.00; its 32-bit twin falls just short."""
    today = app_today()
    entry = stalled_quote.unit_value_entry(Decimal("560"), Decimal("10"), "BRL", today)
    asset = Asset(
        currency="BRL",
        connection_id=uuid.uuid4(),
        valuation_method="market_price",
        external_metadata={PROVIDER_UNIT_VALUE_METADATA_KEY: entry},
    )
    stalled = QuoteActivity(stalled_since=today - timedelta(days=9))
    price = None
    for answer in answers:
        price = stalled_quote.price_in_use(asset, Decimal(answer), stalled)
    assert price == Decimal("56")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "holding",
    [
        _holding(age=None),
        _holding(age=8),
        _holding(age=-30),
        _holding("0"),
        _holding(quantity=None),
    ],
    ids=["undated", "eight days old", "dated in the future", "zero", "no quantity"],
)
async def test_an_unusable_broker_value_does_not_switch(world: _World, holding: HoldingData):
    # The quantity is known from an earlier sync, made while the listing traded.
    await world.sync(_holding(str(QUOTE)))
    await world.sync(holding)
    await world.sweep()
    assert await world.price() == QUOTE
    assert await world.notice() is None


@pytest.mark.asyncio
async def test_a_broker_value_a_week_old_still_counts(world: _World):
    await world.sync(_holding(age=7))
    assert await world.price() == BROKER


@pytest.mark.asyncio
async def test_a_broker_value_in_another_currency_does_not_switch(world: _World):
    await world.sync(_holding(str(QUOTE)))
    await world.sync(_holding(currency="USD"))
    await world.sweep()
    assert await world.price() == QUOTE


@pytest.mark.asyncio
async def test_a_payload_cannot_forge_the_marker(world: _World, yahoo: _Yahoo):
    yahoo.frames[SYMBOL] = _frame(LAST_TRADE * 4)
    from app.models import asset as model

    forged = {
        model.STALLED_QUOTE_METADATA_KEY: {"quote": "62.04", "since": "2026-01-01", "price": "1", "value_date": "2026-01-01"},
        model.PROVIDER_UNIT_VALUE_METADATA_KEY: {"price": "1", "currency": "BRL", "on": app_today().isoformat()},
    }
    await world.sync(_holding(age=None, metadata=forged))
    await world.sync()
    assert await world.price() == QUOTE
    assert model.STALLED_QUOTE_METADATA_KEY not in ((await world.asset()).external_metadata or {})
    assert model.PROVIDER_UNIT_VALUE_METADATA_KEY not in ((await world.asset()).external_metadata or {})


@pytest.mark.asyncio
@pytest.mark.parametrize("today", [(62.04, 50), (40.0, 0), (30.0, 700)], ids=["a trade", "a move", "both"])
@pytest.mark.parametrize("step", ["sweep", "refresh"])
async def test_the_market_is_back_when_it_trades_or_moves(world: _World, yahoo: _Yahoo, step: str, today):
    await world.sync(_holding())
    yahoo.frames[SYMBOL] = _frame(STALLED, today=today)
    await getattr(world, step)()
    assert await world.price() == Decimal(str(today[0]))
    assert await world.notice() is None
    # And a sync later the same day keeps it.
    await world.sync()
    assert await world.price() == Decimal(str(today[0]))


@pytest.mark.asyncio
async def test_getting_close_to_the_quote_does_not_switch_back(world: _World):
    await world.sync(_holding())
    for unit in ("60.00", "50.00", "62.00"):
        await world.sync(_holding(unit, age=1))
        assert await world.price() == Decimal(unit)
        await world.sweep()
        await world.refresh()
        assert await world.price() == Decimal(unit)


@pytest.mark.asyncio
async def test_an_ageing_broker_value_keeps_its_last_figure_and_date(world: _World):
    await world.sync(_holding(age=2))
    dated = app_today() - timedelta(days=2)
    # The broker stops updating: undated, then an old one.
    for holding in (_holding("31.00", age=None), _holding("20.00", age=40)):
        await world.sync(holding)
        await world.sweep()
        assert await world.price() == BROKER
        notice = await world.notice()
        assert notice is not None and notice.value_date == dated


@pytest.mark.asyncio
async def test_a_quote_with_no_volume_leaves_a_switched_holding_alone(world: _World, yahoo: _Yahoo):
    await world.sync(_holding())
    yahoo.frames[SYMBOL] = _frame(LAST_TRADE + [(62.04, None)] * 6)
    await world.sweep()
    await world.refresh()
    assert await world.price() == BROKER


@pytest.mark.asyncio
async def test_new_units_are_valued_at_the_brokers_price(world: _World):
    await world.sync(_holding())
    twice = _holding()
    twice.quantity, twice.current_value = UNITS * 2, BROKER * UNITS * 2
    await world.sync(twice)
    assert await world.price() == BROKER
    assert (await world.asset()).units == UNITS * 2


@pytest.mark.asyncio
async def test_the_notice_says_since_when_and_as_of_when(world: _World):
    await world.sync(_holding())
    for step in ("sweep", "refresh"):
        notice = await world.notice()
        assert notice is not None
        assert notice.since == _utc_today() - timedelta(days=7)
        assert notice.value_date == app_today() - timedelta(days=5)
        await getattr(world, step)()


@pytest.mark.asyncio
async def test_switching_is_never_taken_for_a_split(world: _World, yahoo: _Yahoo):
    yahoo.frames[SYMBOL] = _frame(LAST_TRADE * 4)
    half = _holding("31.02")
    await world.sync(half)
    yahoo.frames[SYMBOL] = _frame(STALLED)
    await world.sweep()
    assert await world.price() == Decimal("31.02")
    # Cut from its bank, the holding becomes one splits are looked for in.
    asset = await world.asset()
    asset.connection_id = None
    await world.session.commit()
    yahoo.frames[SYMBOL] = _frame(STALLED, today=(62.04, 900))
    await world.sweep()
    assert (await world.asset()).last_price == QUOTE
    assert (await world.session.execute(select(AssetSplitSuggestion))).first() is None


@pytest.mark.asyncio
async def test_a_holding_cut_from_its_bank_does_not_jump_back(world: _World):
    await world.sync(_holding())
    asset = await world.asset()
    asset.connection_id = None
    await world.session.commit()
    await world.sweep()
    assert await world.price() == BROKER


@pytest.mark.asyncio
async def test_a_manual_holding_follows_the_quote(world: _World):
    world.session.add(
        Asset(
            user_id=world.user.id, workspace_id=world.conn.workspace_id, name="By hand", type="stock",
            currency="BRL", units=UNITS, ticker=SYMBOL, valuation_method="market_price",
        )
    )
    await world.session.commit()
    await world.sweep()
    assert await world.price() == QUOTE
    await world.refresh()
    assert await world.price() == QUOTE
    assert not (await world.asset()).external_metadata


@pytest.mark.asyncio
async def test_unlinking_and_linking_by_hand(client: AsyncClient, auth_headers, world: _World, yahoo: _Yahoo):
    await world.sync(_holding())
    asset = await world.asset()
    url = f"/api/assets/{asset.id}/link-ticker"

    assert (await client.delete(url, headers=auth_headers)).status_code == 200
    assert await world.notice() is None

    linked = await client.post(url, headers=auth_headers, json={"ticker": SYMBOL})
    assert linked.status_code == 200, linked.text
    assert linked.json()["current_value"] == float(BROKER * UNITS)
    assert await world.price() == BROKER

    # Another listing starts from its own quote.
    yahoo.frames["LIVE11.SA"] = _frame([(30.0, 500), (30.5, 400)] * 4)
    other = await client.post(url, headers=auth_headers, json={"ticker": "LIVE11.SA"})
    assert other.json()["last_price"] == 30.5
    assert other.json()["stalled_quote"] is None


@pytest.mark.asyncio
async def test_a_holding_synced_before_this_existed_links_at_the_brokers_value(world: _World):
    """Its snapshot has the value and its date, but not the unit value yet."""
    from app.models.asset import PROVIDER_UNIT_VALUE_METADATA_KEY

    hidden = _holding()
    hidden.ticker_quotable = False
    await world.sync(hidden)
    asset = await world.asset()
    asset.external_metadata = {
        k: v for k, v in (asset.external_metadata or {}).items() if k != PROVIDER_UNIT_VALUE_METADATA_KEY
    }
    await world.session.commit()
    await asset_service.link_market_ticker(world.session, asset, SYMBOL)
    await world.session.commit()
    assert await world.price() == BROKER


@pytest.mark.asyncio
async def test_a_first_link_never_divides_a_value_by_older_units(world: _World):
    """The last report has a value and its date but no quantity: the one kept
    from an earlier report doesn't belong to that value."""
    for holding in (_holding(), _holding("40.00", age=1, quantity=None)):
        holding.ticker_quotable = False
        await world.sync(holding)
    asset = await world.asset()
    await asset_service.link_market_ticker(world.session, asset, SYMBOL)
    await world.session.commit()
    assert await world.price() == QUOTE
    assert await world.notice() is None


@pytest.mark.asyncio
async def test_the_totals_and_the_chart_show_the_same_value(client: AsyncClient, auth_headers, world: _World):
    await world.sync(_holding())
    await world.sweep()
    asset = await world.asset()
    expected = float(BROKER * UNITS)

    listed = (await client.get("/api/assets", headers=auth_headers)).json()
    assert [a["current_value"] for a in listed] == [expected]
    assert listed[0]["stalled_quote"]["value_date"] == (app_today() - timedelta(days=5)).isoformat()
    trend = (await client.get("/api/assets/portfolio-trend", headers=auth_headers)).json()
    assert trend["total"] == expected
    history = (await client.get(f"/api/assets/{asset.id}/value-trend", headers=auth_headers)).json()
    assert history[-1]["amount"] == expected


@pytest.mark.asyncio
async def test_a_pence_quote_is_compared_in_pounds(world: _World, yahoo: _Yahoo):
    yahoo.currency = "GBp"
    yahoo.frames["OLD.L"] = _frame([(6150.0, 900), (6204.0, 1200)] + [(6204.0, 0)] * 6)
    holding = _holding(currency="GBP")
    holding.ticker = "OLD.L"
    await world.sync(holding)
    asset = await world.asset()
    assert asset.last_price == BROKER
    await world.sweep()
    assert (await world.asset()).last_price == BROKER
    await world.sync(_holding("61.00", age=1, currency="GBP"))
    await world.refresh()
    assert (await world.asset()).last_price == Decimal("61.00")


async def _priced_since(world: _World, points: dict[int, Decimal]) -> None:
    """The holding was linked ten days ago, with these stored prices by days ago."""
    asset = await world.asset()
    asset.market_priced_since = app_today() - timedelta(days=10)
    for days_ago, price in points.items():
        world.session.add(
            AssetValue(
                asset_id=asset.id,
                workspace_id=asset.workspace_id,
                amount=price * UNITS,
                price=price,
                date=app_today() - timedelta(days=days_ago),
                source="sync",
            )
        )
    await world.session.commit()


async def _prices_by_day(world: _World) -> dict[int, Decimal]:
    rows = await world.session.execute(
        select(AssetValue).where(AssetValue.asset_id == (await world.asset()).id).execution_options(populate_existing=True)
    )
    stored = {(app_today() - v.date).days: v for v in rows.scalars()}
    assert all(v.price is not None and v.amount == v.price * UNITS for v in stored.values())
    return {day: Decimal(str(v.price)) for day, v in stored.items()}


@pytest.mark.asyncio
@pytest.mark.parametrize("order", [("sync", "sweep", "refresh"), ("refresh", "sync", "sweep"), ("sweep", "refresh", "sync")])
async def test_every_writer_stores_the_brokers_value_today(world: _World, yahoo: _Yahoo, order: tuple[str, ...]):
    """Never on the trading day of the quote it replaces (ADR 0104)."""
    yahoo.frames[SYMBOL] = _frame(LAST_TRADE * 4)
    await world.sync(_holding())
    await _priced_since(world, {1: QUOTE})
    quoted_on = _utc_today() - timedelta(days=1)

    yahoo.frames[SYMBOL] = _frame(STALLED)
    for step in order:
        await getattr(world, step)()
    assert await _prices_by_day(world) == {1: QUOTE, 0: BROKER}
    assert (await world.asset()).last_price_on == quoted_on


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["sweep", "refresh"])
async def test_the_market_comes_back_on_its_own_day(world: _World, yahoo: _Yahoo, step: str):
    """It traded two days ago: that day and the ones after it take the close."""
    await world.sync(_holding())
    older = Decimal("27.900000")
    await _priced_since(world, {4: BROKER, 2: BROKER, 1: older})
    asset = await world.asset()
    asset.last_price_on = _utc_today() - timedelta(days=4)
    await world.session.commit()

    yahoo.frames[SYMBOL] = _frame(STALLED + [(63.0, 500), (None, None)])
    await getattr(world, step)()
    back = Decimal("63")
    assert await _prices_by_day(world) == {4: BROKER, 2: back, 1: back, 0: back}
    # A sync after it says the same.
    await world.sync()
    assert await _prices_by_day(world) == {4: BROKER, 2: back, 1: back, 0: back}


# --- Trades typed by hand on the same holding (ADR 0101) ---

BANKS_COST = Decimal("250")


def _with_cost(**changes: Any) -> HoldingData:
    return replace(_holding(), purchase_price=BANKS_COST, purchase_date=date(2025, 6, 1), **changes)


async def _buy(client: AsyncClient, auth_headers, asset: Asset, quantity: int) -> None:
    resp = await client.post(
        f"/api/assets/{asset.id}/transactions",
        headers=auth_headers,
        json={"kind": "buy", "quantity": quantity, "price": 20, "date": "2026-01-02"},
    )
    assert resp.status_code == 201, resp.text


# The whole position typed by hand sets the cost; a part of it leaves the bank's.
LEDGERS = pytest.mark.parametrize(
    ("bought", "cost", "average"), [(10, Decimal("200"), 20.0), (4, BANKS_COST, None)], ids=["whole", "part"]
)


@pytest.mark.asyncio
@LEDGERS
@pytest.mark.parametrize("order", list(permutations(("buy", "sync", "sweep", "refresh"))), ids="-".join)
async def test_the_gain_is_the_brokers_value_over_the_ledgers_cost(
    client: AsyncClient, auth_headers, world: _World, yahoo: _Yahoo, order, bought: int, cost: Decimal, average
):
    yahoo.frames[SYMBOL] = _frame(LAST_TRADE * 4)
    await world.sync(_with_cost())
    await _priced_since(world, {1: QUOTE})
    yahoo.frames[SYMBOL] = _frame(STALLED)

    asked = typed = False
    for step in order:
        if step == "buy":
            await _buy(client, auth_headers, await world.asset(), bought)
            typed = True
        else:
            await getattr(world, step)()
            asked = asked or step != "sync"
        price = await world.price()
        assert price == (BROKER if asked else QUOTE), step
        asset = await world.asset()
        read = (await client.get(f"/api/assets/{asset.id}", headers=auth_headers)).json()
        now_cost = cost if typed else BANKS_COST
        assert asset.units == UNITS
        assert Decimal(str(read["purchase_price"])) == now_cost, step
        assert Decimal(str(read["gain_loss"])) == price * UNITS - now_cost, step
        assert read["average_price"] == (average if typed else None), step
    assert await world.notice() is not None
    rows = await world.session.scalars(select(AssetValue).where(AssetValue.asset_id == (await world.asset()).id))
    points = {point.date: (point.amount, point.price) for point in rows}
    # The bank's cost stands on its purchase day, as an amount with no price,
    # unless the ledger sets the cost.
    banks_day = {} if cost != BANKS_COST else {date(2025, 6, 1): (BANKS_COST, None)}
    assert points == banks_day | {
        app_today() - timedelta(days=1): (QUOTE * UNITS, QUOTE),
        app_today(): (BROKER * UNITS, BROKER),
    }


@pytest.mark.asyncio
@LEDGERS
async def test_the_market_coming_back_keeps_the_ledgers_cost(
    client: AsyncClient, auth_headers, world: _World, yahoo: _Yahoo, bought: int, cost: Decimal, average
):
    await world.sync(_with_cost())
    await _buy(client, auth_headers, await world.asset(), bought)
    yahoo.frames[SYMBOL] = _frame(STALLED, today=(63.0, 500))
    for step in ("sweep", "sync", "refresh"):
        await getattr(world, step)()
        assert await world.price() == Decimal("63")
        assert (await world.asset()).purchase_price == cost
    assert await world.notice() is None


@pytest.mark.asyncio
@LEDGERS
@pytest.mark.parametrize("order", list(permutations(("sync", "sweep", "refresh"))), ids="-".join)
async def test_a_confirmed_sale_of_a_holding_at_the_brokers_value(
    client: AsyncClient, auth_headers, world: _World, order, bought: int, cost: Decimal, average
):
    """Its gain is the amount received over the cost, whatever runs afterwards."""
    await world.sync(_with_cost())
    asset = await world.asset()
    url = f"/api/assets/{asset.id}"
    await _buy(client, auth_headers, asset, bought)

    # The bank stops reporting a balance and says nothing that proves a sale:
    # the last value, the broker's, stands until the person settles it.
    await world.sync(_with_cost(current_value=Decimal("0"), is_withdrawn=True, withdrawal_needs_proof=True))
    read = (await client.get(url, headers=auth_headers)).json()
    assert read["is_sold"] is False
    assert Decimal(str(read["current_value"])) == BROKER * UNITS

    sale = await client.patch(
        url, headers=auth_headers, json={"sell_date": app_today().isoformat(), "sell_price": 300}
    )
    assert sale.status_code == 200, sale.text

    async def check(step: str) -> None:
        read = (await client.get(url, headers=auth_headers)).json()
        assert read["is_sold"] is True, step
        figures = (read["sold_cost"], read["sale_proceeds"], read["realized_gain"])
        assert figures == (float(cost), 300, float(300 - cost)), step
        assert read["stalled_quote"] is None, step

    await check("sale")
    for step in order:
        if step == "sync":
            await world.sync()
        elif step == "sweep":
            await world._expire_quotes()
            await asset_service.refresh_all_market_prices(world.session)
        else:
            await world._expire_quotes()
            await asset_service.refresh_market_price_asset(world.session, await world.asset())
            await world.session.commit()
        await check(step)


@pytest.mark.asyncio
async def test_a_position_bought_again_takes_the_brokers_new_value(world: _World):
    """The sync reopens it from its trades, after the step that prices it."""

    def trade(kind: Literal["buy", "sell"], day: date) -> HoldingTradeData:
        return HoldingTradeData(
            external_id=f"{kind}-{day}", kind=kind, date=day, quantity=UNITS, price=Decimal("25")
        )

    trades = [trade("buy", date(2026, 1, 2))]
    await world.sync(replace(_holding(), trades=trades))
    assert await world.price() == BROKER

    trades = [*trades, trade("sell", date(2026, 2, 2))]
    await world.sync(replace(_holding(), current_value=Decimal("0"), is_withdrawn=True, trades=trades))
    assert (await world.asset()).sell_date == date(2026, 2, 2)

    trades = [*trades, trade("buy", date(2026, 3, 2))]
    await world.sync(replace(_holding("31.00", age=1), trades=trades))
    assert (await world.asset()).sell_date is None
    assert await world.price() == Decimal("31.00")
