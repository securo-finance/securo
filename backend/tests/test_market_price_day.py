"""A market price is stored on the trading day it is from (ADR 0104, issue #2675)."""

import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from typing import Optional
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pandas as pd
import pytest
from sqlalchemy import select

from app.core.app_clock import app_today, use_resolved_timezone
from app.models.asset import UNCONFIRMED_WITHDRAWAL_METADATA_KEY, Asset
from app.models.asset_transaction import AssetTransaction
from app.models.asset_value import MARKET_HISTORY_SOURCE, AssetValue
from app.models.workspace import Workspace
from app.providers.market_price import (
    CompositeMarketPriceProvider,
    LatestClose,
    MarketPriceProvider,
    YFinanceProvider,
    _close_from_cache,
    _close_to_cache,
    _dated_close,
)
from app.schemas.asset import AssetBuyCreate, AssetCreate, AssetUpdate, MarketSymbolMatch, MarketSymbolQuote
from app.services import asset_import_service, asset_service, asset_transaction_service
from app.services.asset_group_service import _latest_value_amount
from app.services.asset_service import refresh_all_market_prices, refresh_market_price_asset

TICKER = "ACME"


class Feed(MarketPriceProvider):
    """A batch that dates its closes, and quotes that may carry their day."""

    def __init__(self, close: Optional[LatestClose] = None, quote: Optional[MarketSymbolQuote] = None) -> None:
        self.close = close
        self.quote = quote

    async def search(self, query: str, limit: int = 20) -> list[MarketSymbolMatch]:
        return []

    async def get_quote(self, symbol: str) -> Optional[MarketSymbolQuote]:
        return self.quote

    async def get_latest_closes(self, symbols: list[str]) -> dict[str, Optional[LatestClose]]:
        return {s.upper(): self.close for s in symbols}


def close(price: str, on: Optional[date]) -> Feed:
    return Feed(LatestClose(Decimal(price), on))


def quote(price: float, on: Optional[date]) -> Feed:
    return Feed(quote=MarketSymbolQuote(symbol=TICKER, currency="USD", price=price, price_on=on))


def ago(days: int) -> date:
    return app_today() - timedelta(days=days)


@pytest.fixture
async def holding(session, test_user, test_workspace) -> Asset:
    """10 units, bought a month ago and last priced two days ago at 100."""
    asset = Asset(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Acme", type="stock",
        currency="USD", valuation_method="market_price", ticker=TICKER, units=Decimal("10"),
        last_price=Decimal("100"), last_price_at=datetime.now(timezone.utc) - timedelta(days=2),
        source="yfinance",
    )
    session.add(asset)
    await session.flush()
    trade(session, asset, "buy", ago(30), "10")
    value(session, asset, ago(2), "1000", "100")
    await session.commit()
    return asset


def trade(session, asset, kind, on, quantity="0", price="100", old=None, new=None) -> None:
    session.add(AssetTransaction(
        asset_id=asset.id, workspace_id=asset.workspace_id, kind=kind, quantity=Decimal(quantity),
        price=Decimal(price), fee=Decimal("0"), date=on, source="manual", old_units=old, new_units=new,
    ))


def value(session, asset, on, amount, price: Optional[str], source="sync", gross=None) -> None:
    session.add(AssetValue(
        asset_id=asset.id, workspace_id=asset.workspace_id, date=on, amount=Decimal(amount),
        price=Decimal(price) if price is not None else None, source=source,
        gross_amount=Decimal(gross) if gross is not None else None,
    ))


async def stored(session, asset) -> dict[date, tuple[float, Optional[float]]]:
    """{day: (amount, price)} for every reported value; a day stored twice fails."""
    rows = (await session.execute(
        select(AssetValue.date, AssetValue.amount, AssetValue.price)
        .where(AssetValue.asset_id == asset.id, AssetValue.source != MARKET_HISTORY_SOURCE)
        .order_by(AssetValue.date)
    )).all()
    assert len({d for d, _, _ in rows}) == len(rows)
    return {d: (float(a), float(p) if p is not None else None) for d, a, p in rows}


async def sweep(session, feed) -> None:
    result = await refresh_all_market_prices(session, market_provider=feed)
    assert result == {"refreshed": 1, "skipped": 0, "rate_limited": 0}


async def without_trades(session, asset) -> None:
    for tx in (await session.execute(
        select(AssetTransaction).where(AssetTransaction.asset_id == asset.id)
    )).scalars():
        await session.delete(tx)
    await session.commit()


@pytest.mark.asyncio
async def test_a_close_from_yesterday_is_stored_under_yesterday(session, holding):
    await sweep(session, close("110", ago(1)))

    assert await stored(session, holding) == {ago(2): (1000, 100), ago(1): (1100, 110)}
    await session.refresh(holding)
    # What the holding is worth now still follows the latest price known.
    assert holding.last_price == Decimal("110")


@pytest.mark.asyncio
async def test_a_close_from_today_is_stored_under_today(session, holding):
    await sweep(session, close("110", app_today()))

    assert await stored(session, holding) == {ago(2): (1000, 100), app_today(): (1100, 110)}


@pytest.mark.asyncio
async def test_a_final_close_replaces_the_price_taken_during_its_day(session, holding):
    value(session, holding, ago(1), "1050", "105")
    await session.commit()

    await sweep(session, close("110", ago(1)))

    assert await stored(session, holding) == {ago(2): (1000, 100), ago(1): (1100, 110)}


@pytest.mark.asyncio
async def test_running_twice_before_the_open_changes_nothing(session, holding):
    await sweep(session, close("110", ago(1)))
    first = await stored(session, holding)
    await sweep(session, close("110", ago(1)))

    assert await stored(session, holding) == first


@pytest.mark.asyncio
async def test_a_weekend_keeps_fridays_close_on_friday(session, holding):
    # Two closed days after the last session, as on a Sunday or a long holiday.
    await sweep(session, close("101", ago(2)))

    assert await stored(session, holding) == {ago(2): (1010, 101)}


@pytest.mark.asyncio
async def test_a_day_after_the_close_that_already_has_a_price_carries_it(session, holding):
    # A trade today stored today at the last price known. The market has no
    # price for today yet, so today is worth the close, at today's units.
    trade(session, holding, "buy", app_today(), "5")
    holding.units = Decimal("15")
    value(session, holding, app_today(), "1500", "100")
    await session.commit()

    await sweep(session, close("110", ago(1)))

    assert await stored(session, holding) == {
        ago(2): (1000, 100), ago(1): (1100, 110), app_today(): (1650, 110),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("kind, units", [("buy", "15"), ("sell", "5")])
async def test_an_earlier_day_keeps_the_units_held_on_it(session, holding, kind, units):
    trade(session, holding, kind, app_today(), "5")
    holding.units = Decimal(units)
    await session.commit()

    await sweep(session, close("110", ago(1)))

    assert (await stored(session, holding))[ago(1)] == (1100, 110)


@pytest.mark.asyncio
async def test_a_trade_on_the_closes_own_day_counts(session, holding):
    trade(session, holding, "buy", ago(1), "5")
    holding.units = Decimal("15")
    await session.commit()

    await sweep(session, close("110", ago(1)))

    assert (await stored(session, holding))[ago(1)] == (1650, 110)


@pytest.mark.asyncio
async def test_a_close_after_a_split_uses_the_units_after_it(session, holding):
    trade(session, holding, "split", ago(1), old=1, new=2)
    trade(session, holding, "buy", app_today(), "1", "55")
    holding.units = Decimal("21")
    await session.commit()

    await sweep(session, close("55", ago(1)))

    # Today differs by the units bought since: it needs a value of its own.
    assert await stored(session, holding) == {ago(2): (1000, 100), ago(1): (1100, 55), app_today(): (1155, 55)}


@pytest.mark.asyncio
async def test_a_close_from_before_a_split_today_is_still_skipped(session, holding):
    trade(session, holding, "split", app_today(), old=1, new=2)
    holding.units = Decimal("20")
    await session.commit()

    result = await refresh_all_market_prices(session, market_provider=close("110", ago(1)))

    assert result["skipped"] == 1
    assert await stored(session, holding) == {ago(2): (1000, 100)}


@pytest.mark.asyncio
async def test_nothing_is_stored_on_a_day_before_the_first_buy(session, test_user, test_workspace):
    asset = Asset(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="New", type="stock",
        currency="USD", valuation_method="market_price", ticker=TICKER, units=Decimal("10"),
    )
    session.add(asset)
    await session.flush()
    trade(session, asset, "buy", app_today(), "10")
    await session.commit()

    await sweep(session, close("110", ago(1)))

    # The day it was bought carries the last close: every holding has a value.
    assert await stored(session, asset) == {app_today(): (1100, 110)}


@pytest.mark.asyncio
async def test_a_price_from_long_ago_does_not_rewrite_the_days_since(session, holding):
    # A symbol that stopped trading, or a holding just linked to one that had.
    await sweep(session, close("7", ago(60)))

    assert await stored(session, holding) == {ago(2): (1000, 100), app_today(): (70, 7)}


@pytest.mark.asyncio
async def test_a_day_valued_by_hand_is_left_alone(session, holding):
    value(session, holding, ago(1), "1234", None, source="manual")
    await session.commit()

    await sweep(session, close("110", ago(1)))

    # Today is stored too, so totals show what the holding is worth now.
    assert await stored(session, holding) == {
        ago(2): (1000, 100), ago(1): (1234, None), app_today(): (1100, 110),
    }


@pytest.mark.asyncio
async def test_without_trades_the_day_is_stored_when_the_units_have_not_changed(session, holding):
    await without_trades(session, holding)

    await sweep(session, close("110", ago(1)))

    assert await stored(session, holding) == {ago(2): (1000, 100), ago(1): (1100, 110)}


@pytest.mark.asyncio
async def test_without_trades_a_stored_day_keeps_its_own_units(session, holding):
    await without_trades(session, holding)
    value(session, holding, ago(1), "1050", "105")
    value(session, holding, app_today(), "2100", "105")
    holding.units = Decimal("20")
    await session.commit()

    await sweep(session, close("110", ago(1)))

    assert await stored(session, holding) == {
        ago(2): (1000, 100), ago(1): (1100, 110), app_today(): (2200, 110),
    }


@pytest.mark.asyncio
async def test_without_trades_a_change_of_units_leaves_the_missing_day_out(session, holding):
    await without_trades(session, holding)
    value(session, holding, app_today(), "2000", "100")
    holding.units = Decimal("20")
    await session.commit()

    await sweep(session, close("110", ago(1)))

    # Nothing says whether yesterday held 10 or 20.
    assert await stored(session, holding) == {ago(2): (1000, 100), app_today(): (2200, 110)}


@pytest.mark.asyncio
async def test_without_trades_units_that_changed_and_came_back_leave_the_missing_day_out(session, holding):
    await without_trades(session, holding)
    for point in (await session.execute(
        select(AssetValue).where(AssetValue.asset_id == holding.id)
    )).scalars():
        point.date = ago(3)
    value(session, holding, ago(1), "2000", "100")
    value(session, holding, app_today(), "1000", "100")
    await session.commit()

    await sweep(session, close("110", ago(2)))

    # 10, then 20, then 10 again: nothing says which the missing day held.
    assert ago(2) not in await stored(session, holding)


async def _synced(session, asset, user) -> None:
    from app.models.bank_connection import BankConnection

    connection = BankConnection(
        id=uuid.uuid4(), user_id=user.id, workspace_id=asset.workspace_id, provider="pluggy",
        external_id=str(uuid.uuid4()), institution_name="Bank", credentials={}, status="active",
    )
    session.add(connection)
    await session.flush()
    asset.connection_id = connection.id
    asset.source = "pluggy"
    await session.commit()


@pytest.mark.asyncio
async def test_a_synced_holding_keeps_the_units_its_provider_reported(session, holding, test_user):
    await without_trades(session, holding)
    await _synced(session, holding, test_user)
    value(session, holding, ago(1), "1000", "100")
    value(session, holding, app_today(), "2000", "100")
    holding.units = Decimal("20")
    await session.commit()

    await sweep(session, close("110", ago(1)))

    assert await stored(session, holding) == {
        ago(2): (1000, 100), ago(1): (1100, 110), app_today(): (2200, 110),
    }


@pytest.mark.asyncio
async def test_a_value_its_provider_reported_is_not_repriced(session, holding, test_user):
    # Linked to a ticker today: yesterday is the bank's own balance.
    await without_trades(session, holding)
    await _synced(session, holding, test_user)
    value(session, holding, ago(1), "990", "99", gross="1000")
    value(session, holding, app_today(), "1000", "100")
    await session.commit()

    await sweep(session, close("110", ago(1)))

    assert await stored(session, holding) == {
        ago(2): (1000, 100), ago(1): (990, 99), app_today(): (1100, 110),
    }


@pytest.mark.asyncio
async def test_the_calendar_is_the_workspaces_not_the_instances(session, holding, test_workspace):
    # Kiritimati (+14) and Midway (-11) are always on different days.
    workspace = await session.get(Workspace, test_workspace.id)
    workspace.timezone = "Pacific/Midway"
    await session.commit()
    behind = datetime.now(ZoneInfo("Pacific/Midway")).date()

    with use_resolved_timezone(ZoneInfo("Pacific/Kiritimati")):
        # The market's day has not come yet for this person: it is the price
        # of their today, never a value dated ahead.
        await sweep(session, close("110", app_today()))

    days = await stored(session, holding)
    assert max(days) == behind
    assert days[behind] == (1100, 110)


@pytest.mark.asyncio
async def test_a_person_ahead_of_the_exchange_gets_the_close_on_its_day(session, holding, test_workspace):
    workspace = await session.get(Workspace, test_workspace.id)
    workspace.timezone = "Pacific/Kiritimati"
    await session.commit()
    ahead = datetime.now(ZoneInfo("Pacific/Kiritimati")).date()

    with use_resolved_timezone(ZoneInfo("Pacific/Midway")):
        on = app_today()
        await sweep(session, close("110", on))

    days = await stored(session, holding)
    assert days[on] == (1100, 110)
    assert ahead not in days


@pytest.mark.asyncio
async def test_a_split_dated_in_the_workspaces_today_holds_back_an_older_close(session, holding, test_workspace):
    workspace = await session.get(Workspace, test_workspace.id)
    workspace.timezone = "Pacific/Kiritimati"
    ahead = datetime.now(ZoneInfo("Pacific/Kiritimati")).date()
    trade(session, holding, "split", ahead, old=1, new=2)
    holding.units = Decimal("20")
    await session.commit()

    with use_resolved_timezone(ZoneInfo("Pacific/Midway")):
        result = await refresh_all_market_prices(session, market_provider=close("110", app_today()))

    assert result["skipped"] == 1


@pytest.mark.asyncio
async def test_the_fallback_quote_is_stored_on_its_day(session, holding):
    await sweep(session, quote(110, ago(1)))

    assert await stored(session, holding) == {ago(2): (1000, 100), ago(1): (1100, 110)}


@pytest.mark.asyncio
async def test_a_quote_that_does_not_say_its_day_is_todays(session, holding):
    await sweep(session, quote(110, None))

    assert await stored(session, holding) == {ago(2): (1000, 100), app_today(): (1100, 110)}


@pytest.mark.asyncio
async def test_refreshing_one_holding_stores_the_quote_on_its_day(session, holding):
    assert await refresh_market_price_asset(session, holding, market_provider=quote(110, ago(1)))
    await session.commit()

    assert await stored(session, holding) == {ago(2): (1000, 100), ago(1): (1100, 110)}


@pytest.mark.asyncio
async def test_refreshing_one_holding_skips_a_quote_from_before_its_split(session, holding):
    trade(session, holding, "split", app_today(), old=1, new=2)
    holding.units = Decimal("20")
    holding.last_price_at = datetime.now(timezone.utc) + timedelta(days=1)
    await session.commit()

    assert not await refresh_market_price_asset(session, holding, market_provider=quote(110, ago(1)))
    assert await stored(session, holding) == {ago(2): (1000, 100)}


@pytest.mark.asyncio
async def test_the_charts_move_on_the_closes_day(session, holding, test_user, test_workspace):
    trade(session, holding, "buy", app_today(), "10", "110")
    holding.units = Decimal("20")
    await session.commit()
    await sweep(session, close("110", ago(1)))

    points = await asset_service.get_asset_value_trend(session, holding.id, test_workspace.id)
    assert points is not None
    chart = {p["date"]: p["amount"] for p in points}
    assert chart[ago(2).isoformat()] == 1000
    assert chart[ago(1).isoformat()] == 1100
    assert chart[app_today().isoformat()] == 2200


@pytest.mark.asyncio
async def test_the_portfolio_chart_still_reaches_today(session, holding, test_user, test_workspace):
    await sweep(session, close("110", ago(1)))

    trend = await asset_service.get_portfolio_trend(
        session, test_workspace.id, primary_currency="USD", until=app_today(),
    )

    assert [(row["date"], row["_total"]) for row in trend["trend"]][-2:] == [
        (ago(1).isoformat(), 1100.0), (app_today().isoformat(), 1100.0),
    ]


@pytest.mark.asyncio
async def test_a_portfolio_with_one_day_of_values_keeps_that_single_point(session, holding, test_workspace):
    await without_trades(session, holding)
    trend = await asset_service.get_portfolio_trend(
        session, test_workspace.id, primary_currency="USD", until=app_today(),
    )

    assert [row["date"] for row in trend["trend"]] == [ago(2).isoformat()]


@pytest.mark.asyncio
async def test_a_tesouro_price_is_dated_by_its_own_day():
    prices = SimpleNamespace(price_date=date(2026, 3, 5), pu_base=Decimal("15000"))

    class Bonds:
        async def get_quotes_by_symbol(self, symbols):
            return {s: prices for s in symbols}

    with patch("app.providers.tesouro_direto.get_tesouro_direto_provider", lambda: Bonds()):
        closes = await CompositeMarketPriceProvider(Feed()).get_latest_closes(["TD:ABC12345:2029-03-01"])

    assert closes["TD:ABC12345:2029-03-01"] == LatestClose(Decimal("15000"), date(2026, 3, 5))


def _frame(*closes: Optional[float]) -> pd.DataFrame:
    """Daily rows ending on 2026-03-05, exchange-local; None is a row with no close yet."""
    days = pd.date_range(end="2026-03-05", periods=len(closes), tz="America/New_York")
    return pd.DataFrame({"Close": [float("nan") if c is None else c for c in closes]}, index=days)


@pytest.mark.parametrize(
    ("last_price", "frame", "expected"),
    [
        (110.0, _frame(100.0, 110.0), "2026-03-05"),
        # A fund before today's price is out: it is still yesterday's.
        (100.0, _frame(100.0000024, None), "2026-03-04"),
        # A price no daily row explains.
        (110.0, _frame(100.0, None), None),
        # A cent on a high price is a move, not float noise.
        (10000.01, _frame(10000.0, None), None),
        # So is the last decimal place of a very low one.
        (0.000005, _frame(0.000004, None), None),
        (110.0, _frame(), None),
        (110.0, None, None),
        # The previous close stands in for a missing price: its day is unknown.
        (None, _frame(100.0, None), None),
    ],
)
def test_a_quote_reads_its_day_from_the_row_of_its_price(last_price, frame, expected):
    class FastInfo(dict):
        def _get_1y_prices(self):
            if frame is None:
                raise RuntimeError("no rows")
            return frame

    class Ticker:
        fast_info = FastInfo(lastPrice=last_price, previousClose=100.0, currency="USD")

        def __init__(self, symbol):
            pass

    with patch("yfinance.Ticker", Ticker):
        payload = YFinanceProvider._price_sync(TICKER)

    assert payload is not None
    assert payload["price"] == (last_price or 100.0)
    assert payload["price_on"] == expected


@pytest.mark.parametrize(
    ("ratios", "split_on"),
    [
        # Listed for a day with no close yet: the last close is already divided by it.
        ((0, 0, 10), date(2026, 3, 5)),
        # The last close is the split day's own.
        ((0, 10, 0), None),
        ((0, 0, 0), None),
    ],
)
def test_a_price_says_when_a_later_split_already_divided_it(ratios, split_on):
    frame = _frame(1200.0, 120.888, None).assign(**{"Stock Splits": [float(r) for r in ratios]})
    fast_info = SimpleNamespace(_get_1y_prices=lambda: frame)
    expected = LatestClose(Decimal("120.888"), date(2026, 3, 4), split_on)

    assert _dated_close(fast_info, 120.888) == expected
    assert _close_from_cache(_close_to_cache(expected)) == expected
    with patch("yfinance.download", return_value=pd.concat({TICKER: frame}, axis=1)) as download:
        assert YFinanceProvider._download_closes_sync([TICKER]) == ({TICKER: expected}, False)
    # Without it the splits column is left out of the answer.
    assert download.call_args.kwargs["actions"] is True


def test_the_installed_yfinance_still_has_the_rows_a_quote_is_dated_by():
    # Read from a private method: an upgrade that drops it would silently
    # turn every quote into one with no day.
    from yfinance.scrapers.quote import FastInfo

    assert callable(FastInfo._get_1y_prices)


@pytest.mark.asyncio
async def test_an_older_close_never_replaces_a_newer_one(session, holding):
    # A source can drop a day it had already given.
    await sweep(session, close("110", ago(1)))
    fetched_at = holding.last_price_at

    result = await refresh_all_market_prices(session, market_provider=close("100", ago(3)))

    assert result == {"refreshed": 0, "skipped": 1, "rate_limited": 0}
    assert await stored(session, holding) == {ago(2): (1000, 100), ago(1): (1100, 110)}
    await session.refresh(holding)
    assert (holding.last_price, holding.last_price_on) == (Decimal("110"), ago(1))
    assert holding.last_price_at.replace(tzinfo=None) == fetched_at.replace(tzinfo=None)


@pytest.mark.asyncio
async def test_a_day_between_keeps_its_price_when_the_last_ones_day_is_unknown(session, holding):
    # As on the first run after an upgrade.
    value(session, holding, ago(1), "1200", "120")
    await session.commit()

    # The first run records the day; the second must not take yesterday's
    # close for a carried price.
    for _ in range(2):
        await sweep(session, close("110", ago(2)))

        assert await stored(session, holding) == {
            ago(2): (1100, 110), ago(1): (1200, 120), app_today(): (1100, 110),
        }


@pytest.mark.asyncio
async def test_a_day_at_the_last_price_keeps_it_when_that_prices_day_is_unknown(session, holding):
    value(session, holding, ago(1), "1000", "100")
    await session.commit()

    await sweep(session, close("110", ago(2)))

    assert await stored(session, holding) == {
        ago(2): (1100, 110), ago(1): (1000, 100), app_today(): (1100, 110),
    }


@pytest.mark.asyncio
async def test_a_price_with_no_day_is_kept_on_the_day_it_was_stored(session, holding):
    # Two days ago closed at 110. Yesterday a quote of 111 didn't say its day,
    # and today the source still gives the older close.
    holding.last_price, holding.last_price_on = Decimal("111"), ago(2)
    value(session, holding, ago(1), "1110", "111")
    await session.commit()

    await sweep(session, close("110", ago(2)))

    assert (await stored(session, holding))[ago(1)] == (1110, 111)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("price", "units_now", "expected"),
    [
        # The bank reported the 10-for-1 split of yesterday today, or no split at all.
        ("10", "100", (1000, 10)),
        ("10", "10", (100, 10)),
        # 10-for-1 the other way round.
        ("1000", "1", (1000, 1000)),
        # A real move, and a small trade today that is not yesterday's.
        ("70", "10.5", (700, 70)),
        ("150", "9", (1500, 150)),
    ],
)
async def test_a_split_its_bank_reports_a_day_late_keeps_the_days_value(
    session, holding, test_user, price, units_now, expected
):
    await without_trades(session, holding)
    await _synced(session, holding, test_user)
    value(session, holding, ago(1), "1000", "100")
    holding.units = Decimal(units_now)
    await session.commit()

    await sweep(session, close(price, ago(1)))

    assert (await stored(session, holding))[ago(1)] == expected


@pytest.mark.asyncio
async def test_a_first_day_with_nothing_stored_before_it_takes_the_final_close(session, holding):
    # First stored yesterday, a closed day, at a price taken the day before.
    for row in await session.scalars(select(AssetValue).where(AssetValue.asset_id == holding.id)):
        row.date = ago(1)
    holding.last_price_on = ago(2)
    await session.commit()

    await sweep(session, close("110", ago(2)))

    assert (await stored(session, holding))[ago(1)] == (1100, 110)


@pytest.mark.asyncio
@pytest.mark.parametrize("way", ["create", "buy", "import"])
async def test_a_new_holding_remembers_the_day_of_its_first_price(session, test_user, test_workspace, way):
    # Added on a split's morning: the price is in the units from today on.
    feed = quote(100, ago(1))
    assert feed.quote is not None
    feed.quote = feed.quote.model_copy(update={"split_on": app_today()})
    if way == "create":
        await asset_service.create_asset(
            session, test_workspace.id, test_user.id,
            AssetCreate(name="Acme", type="stock", currency="USD", valuation_method="market_price", ticker=TICKER,
                        units=10),
            market_provider=feed,
        )
    elif way == "buy":
        await asset_transaction_service.buy_into_holding(
            session, test_workspace.id, test_user.id,
            AssetBuyCreate(ticker=TICKER, quantity=10, price=100, date=app_today()),
            market_provider=feed,
        )
    else:
        csv = f"ticker,date,quantity,price,kind,currency\n{TICKER},{app_today()},10,100,buy,USD\n"
        await asset_import_service.import_orders(
            session, test_workspace.id, test_user.id, asset_import_service.parse_orders_csv(csv.encode())[0],
            market_provider=feed,
        )

    [created] = await session.scalars(select(Asset))
    assert created.last_price_on == app_today()


@pytest.mark.asyncio
async def test_a_day_between_carries_the_newer_close(session, holding):
    # Friday's price was known when Saturday got a value; Friday's final close follows.
    holding.last_price_on = ago(2)
    value(session, holding, ago(1), "1000", "100")
    await session.commit()

    await sweep(session, close("110", ago(2)))

    assert await stored(session, holding) == {ago(2): (1100, 110), ago(1): (1100, 110)}


@pytest.mark.asyncio
async def test_the_provider_keeps_the_days_before_the_holding_was_linked(session, holding, test_user):
    await without_trades(session, holding)
    await _synced(session, holding, test_user)
    value(session, holding, ago(1), "990", "99")
    holding.market_priced_since = app_today()
    value(session, holding, app_today(), "1000", "100")
    await session.commit()

    await sweep(session, close("110", ago(1)))

    assert await stored(session, holding) == {
        ago(2): (1000, 100), ago(1): (990, 99), app_today(): (1100, 110),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("units, yesterday", [("15", (1100, 110)), ("17", (1000, 100))])
async def test_a_synced_holding_uses_its_trades_only_when_they_add_up(
    session, holding, test_user, units, yesterday
):
    await _synced(session, holding, test_user)
    trade(session, holding, "buy", app_today(), "5")
    holding.units = Decimal(units)
    await session.commit()

    await sweep(session, close("110", ago(1)))

    days = await stored(session, holding)
    assert days.get(ago(1), days[ago(2)]) == yesterday
    assert days[app_today()] == (float(units) * 110, 110)


@pytest.mark.asyncio
async def test_a_split_the_trades_do_not_explain_leaves_the_day_alone(session, holding, test_user):
    # The bank's 10 units may be from before or after the split.
    await _synced(session, holding, test_user)
    trade(session, holding, "split", ago(1), old=1, new=2)
    value(session, holding, ago(1), "1000", "100")
    await session.commit()

    await sweep(session, close("55", ago(1)))

    assert (await stored(session, holding))[ago(1)] == (1000, 100)


@pytest.mark.asyncio
@pytest.mark.parametrize("age, day", [(14, 14), (15, 0)])
async def test_how_old_a_close_may_be(session, holding, age, day):
    await sweep(session, close("110", ago(age)))

    assert (await stored(session, holding))[ago(day)] == (1100, 110)


@pytest.mark.asyncio
async def test_a_tiny_price_still_notices_a_change_of_units(session, holding):
    await without_trades(session, holding)
    for row in (await session.execute(select(AssetValue).where(AssetValue.asset_id == holding.id))).scalars():
        row.amount, row.price = Decimal("400"), Decimal("0.000004")
    holding.units = Decimal("120000000")
    await session.commit()

    await sweep(session, close("0.000005", ago(1)))

    assert await stored(session, holding) == {ago(2): (400, 0.000004), app_today(): (600, 0.000005)}


@pytest.mark.asyncio
async def test_every_total_agrees_after_a_trade_and_a_day_valued_by_hand(session, holding, test_workspace):
    value(session, holding, ago(1), "1234", None, source="manual")
    await session.commit()
    await sweep(session, close("110", ago(1)))

    trend = await asset_service.get_portfolio_trend(
        session, test_workspace.id, primary_currency="USD", until=app_today(),
    )
    listed = await asset_service.get_asset(session, holding.id, test_workspace.id)
    assert listed is not None
    assert trend["total"] == listed.current_value == 1100
    assert await _latest_value_amount(session, holding.id) == 1100


@pytest.mark.asyncio
async def test_a_sold_portfolios_chart_ends_on_the_sale(session, holding, test_workspace):
    holding.sell_date, holding.sell_price = ago(1), Decimal("1100")
    await session.commit()

    trend = await asset_service.get_portfolio_trend(
        session, test_workspace.id, primary_currency="USD", until=app_today(),
    )

    assert trend["trend"][-1]["date"] == ago(1).isoformat()


@pytest.mark.asyncio
async def test_a_new_ticker_forgets_the_day_of_the_old_ones_price(session, holding, test_workspace, test_user):
    holding.last_price_on = app_today()
    await session.commit()

    await asset_service.update_asset(
        session, holding.id, test_workspace.id, test_user.id, AssetUpdate(ticker="OTHER"),
    )

    await session.refresh(holding)
    assert holding.last_price_on is None


@pytest.mark.asyncio
async def test_a_quote_with_no_day_does_not_let_an_older_close_in(session, holding):
    await sweep(session, close("110", ago(1)))
    assert await refresh_market_price_asset(session, holding, market_provider=quote(111, None))
    await session.commit()

    result = await refresh_all_market_prices(session, market_provider=close("100", ago(2)))

    assert result["skipped"] == 1
    assert await stored(session, holding) == {
        ago(2): (1000, 100), ago(1): (1100, 110), app_today(): (1110, 111),
    }


@pytest.mark.asyncio
async def test_refreshing_a_holding_that_has_a_newer_price_is_no_failure(session, holding):
    await sweep(session, close("110", app_today()))

    assert await refresh_market_price_asset(session, holding, market_provider=quote(100, ago(1)))
    await session.commit()

    assert await stored(session, holding) == {ago(2): (1000, 100), app_today(): (1100, 110)}


@pytest.mark.asyncio
@pytest.mark.parametrize("way", ["all", "one"])
async def test_the_close_before_a_split_never_replaces_the_split_days_own(session, holding, way):
    # The two refreshes cache their prices apart, so one can still have the
    # close from before the open after the other stored today's price.
    await sweep(session, close("110", app_today()))
    before = LatestClose(Decimal("100"), ago(1), split_on=app_today())

    if way == "all":
        await refresh_all_market_prices(session, market_provider=Feed(before))
    else:
        feed = quote(100, ago(1))
        assert feed.quote is not None
        feed.quote = feed.quote.model_copy(update={"split_on": app_today()})
        assert await refresh_market_price_asset(session, holding, market_provider=feed) is True

    assert (await stored(session, holding))[app_today()] == (1100, 110)
    assert holding.last_price == Decimal("110")


@pytest.mark.asyncio
async def test_the_same_close_before_a_split_can_be_stored_again(session, holding):
    # The stored price is rounded to 6 decimals, the source's is not.
    before = Feed(LatestClose(Decimal("100.123456789"), ago(1), split_on=app_today()))
    await sweep(session, before)
    await session.refresh(holding)

    await sweep(session, before)

    assert float(holding.last_price) == pytest.approx(100.123457)


@pytest.mark.asyncio
async def test_the_split_days_own_close_replaces_the_one_before_it(session, holding):
    await sweep(session, Feed(LatestClose(Decimal("100"), ago(1), split_on=app_today())))
    await sweep(session, close("110", app_today()))

    assert (await stored(session, holding))[app_today()] == (1100, 110)
    assert holding.last_price == Decimal("110")


@pytest.mark.asyncio
@pytest.mark.parametrize("dated", [True, False])
async def test_a_quote_from_before_a_split_is_no_failure_once_the_split_day_has_a_price(session, holding, dated):
    trade(session, holding, "split", app_today(), old=1, new=2)
    holding.units = Decimal("20")
    await session.commit()
    await sweep(session, close("55", app_today()))

    # A quote with no day asks for the latest close's.
    feed = quote(110, ago(1) if dated else None)
    feed.close = LatestClose(Decimal("110"), ago(1))
    assert await refresh_market_price_asset(session, holding, market_provider=feed) is True

    assert (await stored(session, holding))[app_today()] == (1100, 55)


@pytest.mark.asyncio
async def test_linking_a_ticker_records_its_days_and_unlinking_clears_them(session, holding, test_user):
    await _synced(session, holding, test_user)
    # Another symbol's price, from a later day than the new one's.
    holding.last_price_on = app_today()

    await asset_service.link_market_ticker(session, holding, "OTHER", market_provider=quote(100, ago(1)))
    assert (holding.last_price_on, holding.market_priced_since) == (ago(1), app_today())

    await asset_service.unlink_market_ticker(session, holding)
    assert (holding.last_price_on, holding.market_priced_since) == (None, None)


@pytest.mark.asyncio
async def test_a_ticker_linked_to_an_unconfirmed_withdrawal_takes_its_closes_later(session, holding, test_user):
    await _synced(session, holding, test_user)
    # The previous symbol's price is from a later day than the new one's.
    holding.last_price_on = app_today()
    holding.external_metadata = {UNCONFIRMED_WITHDRAWAL_METADATA_KEY: True}
    await session.commit()

    await asset_service.link_market_ticker(session, holding, "OTHER", market_provider=quote(80, ago(1)))
    # The quote waits for the bank (ADR 0106), and so does its day.
    assert holding.last_price == Decimal("100")
    assert (holding.last_price_on, holding.market_priced_since) == (None, app_today())

    holding.external_metadata = None
    await session.commit()
    await sweep(session, close("80", ago(1)))
    assert (holding.last_price, holding.last_price_on) == (Decimal("80"), ago(1))


@pytest.mark.asyncio
async def test_a_withdrawal_marked_during_the_lookup_is_not_reported_as_refreshed(session, holding):
    trade(session, holding, "split", app_today(), old=1, new=2)
    holding.units = Decimal("20")
    await session.commit()
    await sweep(session, close("55", app_today()))

    class Withdrawn(Feed):
        async def get_quote(self, symbol: str) -> Optional[MarketSymbolQuote]:
            holding.external_metadata = {UNCONFIRMED_WITHDRAWAL_METADATA_KEY: True}
            await session.commit()
            return self.quote

    feed = Withdrawn(quote=quote(110, ago(1)).quote)
    assert await refresh_market_price_asset(session, holding, market_provider=feed) is False
