"""DatedRateBook resolves a long date range from one series read per currency."""

import uuid
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import delete, event
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.models.asset import Asset
from app.models.asset_value import AssetValue
from app.models.fx_rate import FxRate
from app.providers.openexchangerates import FxProviderNotConfigured, FxProviderQuotaExceeded
from app.services import fx_rate_service
from app.services.asset_service import get_portfolio_trend
from app.services.fx_rate_service import DatedRateBook, get_rate


def _rate(currency: str, day: date, value: str) -> FxRate:
    return FxRate(
        base_currency="USD", quote_currency=currency, date=day, rate=Decimal(value), source="test"
    )


@pytest.mark.asyncio
async def test_book_matches_get_rate_on_every_date(session: AsyncSession, clean_db):
    start = date(2020, 1, 10)
    # Gaps on purpose: BRL weekly, EUR only in two months, nothing for JPY.
    session.add_all(
        [_rate("BRL", start + timedelta(days=7 * i), f"5.{i:02d}") for i in range(20)]
        + [_rate("EUR", date(2020, 2, 3), "0.90"), _rate("EUR", date(2020, 3, 16), "0.93")]
    )
    await session.commit()

    book = DatedRateBook(session, allow_fetch=False)
    pairs = [("USD", "BRL"), ("BRL", "USD"), ("EUR", "BRL"), ("brl", "eur"), ("JPY", "BRL")]
    for offset in range(-15, 170, 3):
        day = start + timedelta(days=offset)
        for source, quote in pairs:
            expected = await get_rate(session, source, quote, day, allow_fetch=False)
            assert await book.rate(source, quote, day) == expected, (source, quote, day)


@pytest.mark.asyncio
async def test_book_reads_a_future_date_at_todays_rate(session: AsyncSession, clean_db):
    # The in-memory database is shared by the whole run: without clean_db a
    # rate an earlier test committed for today breaks the inserts below.
    # "Today" is the book's own, so a host date in another zone can't split them.
    today = app_today()
    session.add_all([_rate("BRL", today - timedelta(days=3), "5.10"), _rate("BRL", today, "5.20")])
    await session.commit()

    book = DatedRateBook(session, allow_fetch=False)
    assert await book.rate("USD", "BRL", today + timedelta(days=30)) == Decimal("5.20")


@pytest.mark.asyncio
async def test_portfolio_trend_reads_fx_rates_once_per_currency(
    session: AsyncSession, test_user, test_workspace
):
    start = date.today() - timedelta(days=400)
    session.add_all(_rate("BRL", start + timedelta(days=i), "5.00") for i in range(401))
    asset = Asset(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="ETF", type="investment", currency="USD", valuation_method="manual",
    )
    session.add(asset)
    await session.flush()
    session.add_all(
        AssetValue(asset_id=asset.id, amount=Decimal(100 + i), date=start + timedelta(days=i))
        for i in range(0, 400, 5)
    )
    await session.commit()

    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    engine = session.bind.sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        trend = await get_portfolio_trend(session, test_workspace.id, primary_currency="BRL")
    finally:
        event.remove(engine, "before_cursor_execute", record)

    assert len(trend["trend"]) == 80
    assert trend["trend"][0]["_total"] == 500.0
    fx_reads = [s for s in statements if "fx_rates" in s.lower()]
    # has_rate for the currency plus one series read, not two or more per date.
    assert len(fx_reads) <= 3, f"{len(fx_reads)} fx_rates statements for one trend"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "attempts"),
    [
        (FxProviderNotConfigured("not configured"), 1),
        (FxProviderQuotaExceeded("quota exceeded"), 1),
        # A failed call blocks its own date only; a few in a row stop the rest.
        (RuntimeError("provider down"), 3),
    ],
)
async def test_trend_stops_fetching_once_the_provider_gives_nothing(
    session: AsyncSession, test_user, test_workspace, failure, attempts
):
    """Only this month's rates stored and no provider: older months are unsampled.

    Each of those dates used to try the provider again (a settings read and
    the whole get_rate chain per date). A few attempts at most are enough.
    """
    today = date.today()
    session.add_all(_rate("BRL", today - timedelta(days=i), "5.00") for i in range(3))
    start = today - timedelta(days=400)
    asset = Asset(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="ETF", type="investment", currency="USD", valuation_method="manual",
    )
    session.add(asset)
    await session.flush()
    session.add_all(
        AssetValue(asset_id=asset.id, amount=Decimal(100 + i), date=start + timedelta(days=i))
        for i in range(0, 400, 5)
    )
    await session.commit()

    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    not_configured = AsyncMock(side_effect=failure)
    engine = session.bind.sync_engine
    with patch("app.services.fx_rate_service.OpenExchangeRatesProvider") as provider_class:
        provider_class.return_value.fetch_historical = not_configured
        provider_class.return_value.fetch_latest = not_configured
        event.listen(engine, "before_cursor_execute", record)
        try:
            trend = await get_portfolio_trend(session, test_workspace.id, primary_currency="BRL")
        finally:
            event.remove(engine, "before_cursor_execute", record)

    assert len(trend["trend"]) == 80
    # The closest stored rate, as get_rate gives it with no provider.
    assert trend["trend"][0]["_total"] == 500.0
    assert not_configured.await_count == attempts
    fx_reads = [s for s in statements if "fx_rates" in s.lower()]
    settings_reads = [s for s in statements if "app_settings" in s.lower()]
    assert len(fx_reads) <= 4 + 8 * attempts, f"{len(fx_reads)} fx_rates statements for one trend"
    assert len(settings_reads) <= 2 + attempts, f"{len(settings_reads)} app_settings reads for one trend"


@pytest.mark.asyncio
async def test_one_failed_date_does_not_stop_later_dates(
    session: AsyncSession, clean_db, monkeypatch
):
    """A fetch that fails for one day leaves the next days free to fetch.

    The failure is remembered for its own date only, as in get_rate: the day
    after it must not keep the old stored rate when the provider has recovered.
    """
    today = app_today()
    session.add(_rate("EUR", today - timedelta(days=90), "0.80"))
    await session.commit()
    failed, recovered = today - timedelta(days=5), today - timedelta(days=4)
    asked: list[date] = []

    async def sync(db, target):
        asked.append(target)
        if target == failed:
            raise ValueError("Exchange-rate provider request failed")
        db.add(_rate("EUR", target, "0.90"))
        await db.flush()
        return 1

    monkeypatch.setattr(fx_rate_service, "sync_rates", sync)
    book = DatedRateBook(session)
    assert await book.rate("USD", "EUR", failed) == Decimal("0.80")
    assert await book.rate("USD", "EUR", recovered) == Decimal("0.90")
    # The failed day itself is not asked again, for any pair.
    await book.rate("EUR", "USD", failed)
    assert asked == [failed, recovered]


@pytest.mark.asyncio
async def test_failures_in_a_row_stop_the_book_and_a_success_starts_over(
    session: AsyncSession, clean_db, monkeypatch
):
    """Each failed call can wait out the provider's timeout, so a provider that
    is down must not be tried once per day of a long range."""
    today = app_today()
    session.add(_rate("EUR", today - timedelta(days=90), "0.80"))
    await session.commit()
    days = [today - timedelta(days=d) for d in range(20, -1, -1)]
    asked: list[date] = []

    async def sync(db, target):
        asked.append(target)
        if target != days[2]:
            raise ValueError("Exchange-rate provider request failed")
        db.add(_rate("EUR", target, "0.90"))
        await db.flush()
        return 1

    monkeypatch.setattr(fx_rate_service, "sync_rates", sync)
    book = DatedRateBook(session)
    rates = [await book.rate("USD", "EUR", day) for day in days]

    # Two failures, the one that worked, then three in a row.
    assert asked == days[:6]
    assert rates == [Decimal("0.80")] * 2 + [Decimal("0.90")] * 19


@pytest.mark.asyncio
@pytest.mark.parametrize("stored_on_fetched_day", [False, True])
async def test_a_fetch_refreshes_every_currency_already_loaded(
    session: AsyncSession, clean_db, monkeypatch, stored_on_fetched_day
):
    """One fetch stores the whole day, so it can add or replace the rate of a
    currency the book read before. The later days must use the new one, as
    get_rate does."""
    # Older than 31 days, where a month with a rate is not fetched again.
    first = (app_today() - timedelta(days=100)).replace(day=1)
    fetched, after = first + timedelta(days=1), first + timedelta(days=2)
    session.add(_rate("EUR", fetched if stored_on_fetched_day else first, "0.80"))
    await session.commit()
    asked: list[date] = []

    async def sync(db, target):
        asked.append(target)
        await db.execute(
            delete(FxRate).where(FxRate.date == target, FxRate.quote_currency == "EUR")
        )
        db.add_all([_rate("EUR", target, "0.90"), _rate("BRL", target, "6")])
        await db.flush()
        return 2

    monkeypatch.setattr(fx_rate_service, "sync_rates", sync)
    book = DatedRateBook(session)
    assert await book.rate("USD", "EUR", fetched) == Decimal("0.80")
    assert await book.rate("USD", "BRL", fetched) == Decimal("6")
    assert asked == [fetched]
    for day in (fetched, after):
        expected = await get_rate(session, "USD", "EUR", day)
        assert expected == Decimal("0.90")
        assert await book.rate("USD", "EUR", day) == expected, day
    assert asked == [fetched]


@pytest.mark.asyncio
async def test_failures_count_on_days_that_have_another_currency(
    session: AsyncSession, clean_db, monkeypatch
):
    """A day with a stored BRL rate still failed when EUR was asked for."""
    days = [app_today() - timedelta(days=d) for d in range(20, -1, -1)]
    session.add(_rate("EUR", days[0] - timedelta(days=90), "0.80"))
    session.add_all(_rate("BRL", day, "5") for day in days)
    await session.commit()
    down = AsyncMock(side_effect=ValueError("Exchange-rate provider request failed"))
    monkeypatch.setattr(fx_rate_service, "sync_rates", down)

    book = DatedRateBook(session)
    for day in days:
        assert await book.rate("USD", "EUR", day) == Decimal("0.80")
    assert down.await_count == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("pair", [("EUR", "BRL"), ("BRL", "EUR")])
async def test_the_pair_that_fetched_uses_only_the_new_rates(
    session: AsyncSession, clean_db, monkeypatch, pair
):
    """The day had EUR but not BRL, and the fetch replaced EUR too: the rate must
    not mix the old EUR with the new BRL."""
    day = app_today() - timedelta(days=3)
    session.add(_rate("EUR", day, "0.80"))
    await session.commit()
    asked: list[date] = []

    async def sync(db, target):
        asked.append(target)
        await db.execute(delete(FxRate).where(FxRate.date == target))
        db.add_all([_rate("EUR", target, "0.90"), _rate("BRL", target, "6")])
        await db.flush()
        return 2

    monkeypatch.setattr(fx_rate_service, "sync_rates", sync)
    book = DatedRateBook(session)
    rates = [await book.rate(*pair, day) for _ in range(2)]

    assert asked == [day]
    assert rates == [await get_rate(session, *pair, day)] * 2
