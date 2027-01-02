"""Splits suggested from a price jump (#1355, ADR 0103).

Providers are stubs: nothing here reaches the market source. Prices and
ratios are worked out by hand in the comments, never read back from the code.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Optional

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_timezone, app_today
from app.models.asset import PROVIDER_COST_METADATA_KEY, PROVIDER_UNITS_METADATA_KEY, Asset
from app.models.asset_split_suggestion import AssetSplitSuggestion
from app.models.asset_transaction import AssetTransaction
from app.models.asset_value import AssetValue
from app.models.import_log import ImportLog
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from app.providers.market_price import DailyCloses, LatestClose, MarketPriceRateLimitedError
from app.services import asset_import_service, asset_service, asset_split_detection, asset_transaction_service
from app.services.asset_split_detection import (
    common_split,
    find_split,
    is_jump,
    same_event,
    whole_ratio,
)
from tests.test_market_price_assets import FakeMarketProvider, _quote

D = Decimal

# Set while a refresh holds the holding's row, to see the market source is
# never asked then.
_LOCKED = {"held": False}


@pytest.fixture(autouse=True)
def _track_locks(monkeypatch):
    _LOCKED["held"] = False
    hold_active = asset_service.hold_active
    reload_locked = asset_service._reload_locked

    async def hold(*args, **kwargs):
        _LOCKED["held"] = True
        return await hold_active(*args, **kwargs)

    async def reload(*args, **kwargs):
        _LOCKED["held"] = True
        return await reload_locked(*args, **kwargs)

    monkeypatch.setattr(asset_service, "hold_active", hold)
    monkeypatch.setattr(asset_service, "_reload_locked", reload)


class SplitProvider(FakeMarketProvider):
    """Quotes plus, when ``history`` is given, daily closes and splits."""

    def __init__(
        self,
        quotes,
        *,
        history: Optional[dict[str, DailyCloses]] = None,
        history_error: Optional[Exception] = None,
    ) -> None:
        super().__init__(quotes)
        self._history = history
        self._history_error = history_error
        self.history_calls: list[tuple[str, date, date, bool]] = []

    def has_daily_closes(self, symbol: str) -> bool:
        return self._history is not None or self._history_error is not None

    async def get_daily_closes(self, symbol, start, end):
        self.history_calls.append((symbol, start, end, _LOCKED["held"]))
        if self._history_error is not None:
            raise self._history_error
        return (self._history or {}).get(symbol.upper())


def today() -> date:
    return app_today()


def _day(offset: int) -> date:
    return today() + timedelta(days=offset)


def _closes(currency: str, closes: list[tuple[int, str]], splits=()) -> DailyCloses:
    """Closes by day offset from today, and splits as (offset, ratio)."""
    return DailyCloses(
        currency,
        [(_day(offset), D(price)) for offset, price in closes],
        [(_day(offset), D(ratio)) for offset, ratio in splits],
    )


async def _holding(
    session: AsyncSession,
    user: User,
    workspace: Workspace,
    *,
    name: str = "Lyxor",
    ticker: str = "LYP5.DE",
    currency: str = "EUR",
    units: str = "1.63",
    cost: str = "462",
    quoted: str = "497.92",
    quoted_days_ago: int = 1,
    bought_days_ago: Optional[int] = 60,
    asset_type: str = "stock",
    **extra,
) -> Asset:
    asset = Asset(
        id=uuid.uuid4(),
        user_id=user.id,
        workspace_id=workspace.id,
        name=name,
        type=asset_type,
        currency=currency,
        valuation_method=extra.pop("valuation_method", "market_price"),
        ticker=ticker,
        last_price=D(quoted),
        last_price_at=datetime.combine(_day(-quoted_days_ago), time(12), tzinfo=app_timezone()),
        position=0,
        **extra,
    )
    session.add(asset)
    await session.flush()
    if bought_days_ago is not None:
        session.add(
            AssetTransaction(
                asset_id=asset.id,
                workspace_id=workspace.id,
                kind="buy",
                quantity=D(units),
                price=D(cost),
                fee=D("0"),
                date=_day(-bought_days_ago),
                source="manual",
                created_at=datetime.now(timezone.utc),
            )
        )
        await session.flush()
        await asset_transaction_service.recompute_and_cache(session, asset)
    await session.commit()
    return asset


async def _refresh(session: AsyncSession, provider) -> dict[str, int]:
    return await asset_service.refresh_all_market_prices(session, market_provider=provider)


async def _suggestions(session: AsyncSession, asset: Asset) -> list[AssetSplitSuggestion]:
    result = await session.execute(
        select(AssetSplitSuggestion)
        .where(AssetSplitSuggestion.asset_id == asset.id)
        .order_by(AssetSplitSuggestion.date)
        .execution_options(populate_existing=True)
    )
    return list(result.scalars().all())


async def _ledger_splits(session: AsyncSession, asset: Asset) -> list[tuple[date, Optional[int], Optional[int]]]:
    result = await session.execute(
        select(AssetTransaction).where(
            AssetTransaction.asset_id == asset.id, AssetTransaction.kind == "split"
        )
    )
    return sorted((tx.date, tx.old_units, tx.new_units) for tx in result.scalars())


def _lyp5_provider(price: float = 5.0, **kwargs) -> SplitProvider:
    return SplitProvider({"LYP5.DE": _quote("LYP5.DE", price, "EUR")}, **kwargs)


# --------------------------------------------------------------------------
# The ratios, worked out by hand
# --------------------------------------------------------------------------


def test_a_jump_is_a_move_of_1_4_or_more_either_way():
    assert is_jump(D("100"), D("71.4"))  # 100 / 71.4 = 1.4006
    assert not is_jump(D("100"), D("72"))  # 1.3889
    assert is_jump(D("5"), D("7"))  # 7 / 5 = 1.4 exactly
    assert not is_jump(D("0"), D("5"))
    assert not is_jump(D("5"), D("0"))


def test_a_common_split_is_a_ratio_close_to_one_splits_come_in():
    assert common_split(D("99.584")) == (1, 100)  # 0.4% from 100
    assert common_split(D("2.08")) == (1, 2)  # 4% from 2, inside 5%
    assert common_split(D("2.2")) is None  # 10% from 2, outside 5%
    assert common_split(D("10.9")) == (1, 10)  # 9% from 10, inside 10%
    assert common_split(D("11.5")) is None  # 15% from 10
    assert common_split(D("2.331")) is None  # between 2 and 3
    assert common_split(D("1.5")) is None
    # The price rose: a reverse split, 10 units into 1.
    assert common_split(D("0.098039")) == (10, 1)  # 1 / 0.098039 = 10.2
    assert common_split(D("0.5")) == (2, 1)


def test_a_listed_ratio_is_a_split_only_when_it_is_a_whole_fraction():
    assert whole_ratio(D("10")) == (1, 10)
    assert whole_ratio(D("1.5")) == (2, 3)  # 3 new for 2 old
    assert whole_ratio(D("0.1")) == (10, 1)
    assert whole_ratio(D("1.3333")) == (3, 4)  # 4/3 within 0.1%
    assert whole_ratio(D("1.281")) is None  # a spin-off, 9/7 is 0.4% away
    assert whole_ratio(D("1")) is None


def test_two_splits_are_one_event_within_a_week_in_the_same_direction():
    base = date(2026, 3, 10)
    assert same_event(base, D("100"), base + timedelta(days=7), D("90"))
    assert not same_event(base, D("100"), base + timedelta(days=8), D("100"))
    assert not same_event(base, D("100"), base, D("0.01"))


def test_a_jump_to_the_same_symbol_in_another_currency_is_not_a_split():
    history = _closes("USD", [(-1, "25"), (0, "5")])
    assert (
        find_split(
            before=D("25"), before_on=_day(-1), after=D("5"), after_on=_day(0), today=_day(0),
            currency="BRL", ticker="ABC", history=history, recorded=[],
        )
        is None
    )


def test_a_drift_over_days_is_not_a_split_even_when_the_total_is_a_ratio():
    # 100 down to 40 in steps of at most 1.25: no single day moved by a split.
    history = _closes(
        "USD", [(-6, "100"), (-5, "90"), (-4, "80"), (-3, "70"), (-2, "60"), (-1, "50"), (0, "40")]
    )
    assert (
        find_split(
            before=D("100"), before_on=_day(-6), after=D("40"), after_on=_day(0), today=_day(0),
            currency="USD", ticker="ABC", history=history, recorded=[],
        )
        is None
    )


def test_a_listed_split_before_the_stored_price_counts_only_when_it_matches_the_jump():
    # Listed 3 days before the stored price, a 2-for-1 against a jump of 4
    # (100 to 25): 2 apart, over the 1.5 allowed, so the stored price is
    # taken to be after it already and the split is worked out from the closes.
    far = _closes("USD", [(-4, "100"), (-1, "100"), (0, "25")], splits=[(-4, "2")])
    found = find_split(
        before=D("100"), before_on=_day(-1), after=D("25"), after_on=_day(0), today=_day(0),
        currency="USD", ticker="ABC", history=far, recorded=[],
    )
    assert found is not None and (found.old_units, found.new_units, found.source) == (1, 4, "estimated")
    # The same 2-for-1 against a jump of 2.5 (100 to 40) is 1.25 apart: the
    # stored price may predate it, so it is the listed split.
    near = _closes("USD", [(-4, "100"), (-1, "100"), (0, "40")], splits=[(-4, "2")])
    found = find_split(
        before=D("100"), before_on=_day(-1), after=D("40"), after_on=_day(0), today=_day(0),
        currency="USD", ticker="ABC", history=near, recorded=[],
    )
    assert found is not None and (found.old_units, found.new_units, found.source) == (1, 2, "listed")
    # A listed split more than a week before the stored price is not looked at.
    early = _closes("USD", [(-12, "100"), (-1, "100"), (0, "40")], splits=[(-12, "2")])
    assert (
        find_split(
            before=D("100"), before_on=_day(-1), after=D("40"), after_on=_day(0), today=_day(0),
            currency="USD", ticker="ABC", history=early, recorded=[],
        )
        is None
    )


# --------------------------------------------------------------------------
# A refresh suggests, and nothing more
# --------------------------------------------------------------------------


async def test_a_hundredfold_drop_is_suggested_and_the_refresh_changes_no_units(
    session, test_user, test_workspace
):
    asset = await _holding(session, test_user, test_workspace)
    provider = _lyp5_provider()

    result = await _refresh(session, provider)

    assert result == {"refreshed": 1, "skipped": 0, "rate_limited": 0}
    await session.refresh(asset)
    assert asset.last_price == D("5")
    assert asset.units == D("1.63")
    # No daily closes from this provider, so nothing was asked.
    assert provider.history_calls == []
    [suggestion] = await _suggestions(session, asset)
    # 497.92 / 5.00 = 99.584, within 0.5% of 100.
    assert (suggestion.old_units, suggestion.new_units) == (1, 100)
    assert suggestion.source == "estimated"
    assert suggestion.status == "pending"
    assert suggestion.date == today()
    assert suggestion.ticker == "LYP5.DE"
    assert suggestion.price_before == D("497.92")
    assert suggestion.price_after == D("5")
    assert suggestion.workspace_id == test_workspace.id
    assert await _ledger_splits(session, asset) == []


async def test_a_listed_ten_for_one_split_is_suggested_from_the_closes(
    session, test_user, test_workspace
):
    asset = await _holding(
        session, test_user, test_workspace, name="Nvidia", ticker="NVDA", currency="USD",
        units="5", cost="1000", quoted="1208.88",
    )
    history = _closes("USD", [(-1, "1208.88"), (0, "121.79")], splits=[(0, "10")])
    provider = SplitProvider({"NVDA": _quote("NVDA", 121.79)}, history={"NVDA": history})

    await _refresh(session, provider)

    # 1208.88 / 121.79 = 9.926, the listed 10 is the closest split.
    [suggestion] = await _suggestions(session, asset)
    assert (suggestion.old_units, suggestion.new_units, suggestion.source) == (1, 10, "listed")
    assert suggestion.date == today()
    [(ticker, start, end, locked)] = provider.history_calls
    # From a week before the stored price, through today, asked before any lock.
    assert (ticker, start, end, locked) == ("NVDA", _day(-8), today(), False)


async def test_a_price_rise_is_a_reverse_split(session, test_user, test_workspace):
    asset = await _holding(
        session, test_user, test_workspace, name="Reverse", ticker="REV", currency="USD",
        units="10", cost="0.40", quoted="0.50",
    )

    await _refresh(session, SplitProvider({"REV": _quote("REV", 5.10)}))

    # 0.50 / 5.10 = 0.098, a 1-for-10: 10 old units became 1.
    [suggestion] = await _suggestions(session, asset)
    assert (suggestion.old_units, suggestion.new_units, suggestion.source) == (10, 1, "estimated")


async def test_a_listed_three_for_two_split_keeps_its_ratio(session, test_user, test_workspace):
    asset = await _holding(
        session, test_user, test_workspace, name="Acme", ticker="ACM", currency="USD",
        units="4", cost="80", quoted="90",
    )
    history = _closes("USD", [(-1, "90"), (0, "60")], splits=[(0, "1.5")])

    await _refresh(session, SplitProvider({"ACM": _quote("ACM", 60.0)}, history={"ACM": history}))

    # 90 / 60 = 1.5: 3 new units for 2 old.
    [suggestion] = await _suggestions(session, asset)
    assert (suggestion.old_units, suggestion.new_units, suggestion.source) == (2, 3, "listed")


async def test_a_listed_ratio_that_is_not_whole_is_a_spin_off_and_suggests_nothing(
    session, test_user, test_workspace
):
    asset = await _holding(
        session, test_user, test_workspace, name="Spin", ticker="SPN", currency="USD",
        units="4", cost="80", quoted="100",
    )
    history = _closes("USD", [(-1, "100"), (0, "70")], splits=[(0, "1.281")])

    await _refresh(session, SplitProvider({"SPN": _quote("SPN", 70.0)}, history={"SPN": history}))

    assert await _suggestions(session, asset) == []


async def test_a_drop_that_is_no_common_split_suggests_nothing(session, test_user, test_workspace):
    asset = await _holding(
        session, test_user, test_workspace, name="Fall", ticker="FAL", currency="USD",
        units="4", cost="100", quoted="100",
    )

    await _refresh(session, SplitProvider({"FAL": _quote("FAL", 42.9)}))

    # 100 / 42.9 = 2.33, between a 2-for-1 and a 3-for-1.
    assert await _suggestions(session, asset) == []


async def test_a_change_of_quote_currency_is_not_a_split(session, test_user, test_workspace):
    asset = await _holding(
        session, test_user, test_workspace, name="Moved", ticker="MOV", currency="BRL",
        units="4", cost="25", quoted="25",
    )
    history = _closes("USD", [(-1, "25"), (0, "5")])

    await _refresh(session, SplitProvider({"MOV": _quote("MOV", 5.0, "USD")}, history={"MOV": history}))

    assert await _suggestions(session, asset) == []


@pytest.mark.parametrize("currency, suggested", [("USD", 0), ("BRL", 1)])
async def test_a_fallback_quote_in_another_currency_is_not_a_split_when_the_lookup_fails(
    session, test_user, test_workspace, currency, suggested
):
    """The batch has no close for it, so it is quoted alone: 100 -> 20 is a
    1-for-5 in the holding's own reais, and nothing at all in dollars."""
    asset = await _holding(
        session, test_user, test_workspace, name="Moved", ticker="MOV", currency="BRL",
        units="10", cost="90", quoted="100",
    )
    provider = SplitProvider(
        {"MOV": _quote("MOV", 20.0, currency)}, history_error=MarketPriceRateLimitedError("simulated")
    )
    provider._batch_prices = {"MOV": None}

    result = await _refresh(session, provider)

    assert result["refreshed"] == 1
    assert len(await _suggestions(session, asset)) == suggested
    assert len(provider.history_calls) == suggested


async def test_a_hundredfold_move_on_a_pence_listing_is_not_trusted_unless_listed(
    session, test_user, test_workspace
):
    asset = await _holding(
        session, test_user, test_workspace, name="Vodafone", ticker="VOD.L", currency="GBP",
        units="10", cost="500", quoted="500",
    )
    quote = {"VOD.L": _quote("VOD.L", 5.0, "GBP")}

    await _refresh(session, SplitProvider(quote))
    assert await _suggestions(session, asset) == []

    # With history that lists no split, still nothing.
    plain = _closes("GBP", [(-1, "500"), (0, "5")])
    await session.refresh(asset)
    asset.last_price = D("500")
    asset.last_price_at = datetime.combine(_day(-1), time(12), tzinfo=app_timezone())
    await session.commit()
    await _refresh(session, SplitProvider(quote, history={"VOD.L": plain}))
    assert await _suggestions(session, asset) == []

    # The source listing a 100-for-1 is trusted.
    listed = _closes("GBP", [(-1, "500"), (0, "5")], splits=[(0, "100")])
    asset.last_price = D("500")
    asset.last_price_at = datetime.combine(_day(-1), time(12), tzinfo=app_timezone())
    await session.commit()
    await _refresh(session, SplitProvider(quote, history={"VOD.L": listed}))
    [suggestion] = await _suggestions(session, asset)
    assert (suggestion.old_units, suggestion.new_units, suggestion.source) == (1, 100, "listed")


async def test_without_closes_only_a_price_taken_within_a_week_is_suggested(
    session, test_user, test_workspace
):
    recent = await _holding(session, test_user, test_workspace, name="Recent", ticker="REC", quoted_days_ago=3)
    old = await _holding(session, test_user, test_workspace, name="Old", ticker="OLD", quoted_days_ago=9)
    provider = SplitProvider({"REC": _quote("REC", 5.0, "EUR"), "OLD": _quote("OLD", 5.0, "EUR")})

    await _refresh(session, provider)

    [suggestion] = await _suggestions(session, recent)
    assert suggestion.date == today() and suggestion.source == "estimated"
    # 9 days is more than the 7 within which one jump can be tied to a day.
    assert await _suggestions(session, old) == []


async def test_a_gradual_fall_with_closes_is_not_a_split(session, test_user, test_workspace):
    asset = await _holding(
        session, test_user, test_workspace, name="Drift", ticker="DRF", currency="USD",
        units="4", cost="100", quoted="100", quoted_days_ago=6,
    )
    history = _closes(
        "USD", [(-6, "100"), (-5, "90"), (-4, "80"), (-3, "70"), (-2, "60"), (-1, "50"), (0, "40")]
    )

    await _refresh(session, SplitProvider({"DRF": _quote("DRF", 40.0)}, history={"DRF": history}))

    assert await _suggestions(session, asset) == []


async def test_closes_that_lag_a_day_put_the_split_on_the_day_of_the_new_price(
    session, test_user, test_workspace
):
    asset = await _holding(session, test_user, test_workspace, quoted_days_ago=3)
    # No bar for today yet: the last one is yesterday's, still before the split.
    history = _closes("EUR", [(-3, "497.92"), (-2, "497.92"), (-1, "497.92")])

    await _refresh(session, _lyp5_provider(history={"LYP5.DE": history}))

    [suggestion] = await _suggestions(session, asset)
    assert suggestion.date == today()
    assert (suggestion.old_units, suggestion.new_units, suggestion.source) == (1, 100, "estimated")


async def test_the_split_is_dated_on_the_day_the_closes_show_it(session, test_user, test_workspace):
    asset = await _holding(session, test_user, test_workspace, quoted_days_ago=3)
    history = _closes("EUR", [(-3, "497.92"), (-2, "497.92"), (-1, "5"), (0, "5")])

    await _refresh(session, _lyp5_provider(history={"LYP5.DE": history}))

    [suggestion] = await _suggestions(session, asset)
    assert suggestion.date == _day(-1)


async def test_a_split_already_in_the_ledger_is_not_suggested_again(session, test_user, test_workspace):
    asset = await _holding(session, test_user, test_workspace)
    session.add(
        AssetTransaction(
            asset_id=asset.id, workspace_id=test_workspace.id, kind="split", quantity=D("0"),
            price=D("0"), fee=D("0"), date=_day(-1), old_units=1, new_units=100, source="manual",
            created_at=datetime.now(timezone.utc),
        )
    )
    await session.commit()

    await _refresh(session, _lyp5_provider())

    assert await _suggestions(session, asset) == []


async def test_a_dismissed_suggestion_never_comes_back(session, test_user, test_workspace):
    asset = await _holding(session, test_user, test_workspace)
    # Dismissed for a day a few days off: the same event, whatever the date.
    session.add(
        AssetSplitSuggestion(
            workspace_id=test_workspace.id, asset_id=asset.id, ticker="LYP5.DE", date=_day(-3),
            old_units=1, new_units=100, source="estimated", status="dismissed",
            price_before=D("497.92"), price_after=D("5"),
        )
    )
    await session.commit()

    await _refresh(session, _lyp5_provider())

    [only] = await _suggestions(session, asset)
    assert only.status == "dismissed" and only.date == _day(-3)


async def test_the_price_coming_back_removes_the_estimate_and_suggests_no_reverse_split(
    session, test_user, test_workspace
):
    asset = await _holding(session, test_user, test_workspace)
    await _refresh(session, _lyp5_provider(5.0))
    assert len(await _suggestions(session, asset)) == 1

    # The next quote is the old price again: 5 / 497.92 = 0.01.
    await _refresh(session, _lyp5_provider(497.92))

    assert await _suggestions(session, asset) == []
    await session.refresh(asset)
    assert asset.last_price == D("497.92")


async def test_a_listed_suggestion_survives_the_price_coming_back_without_a_reverse(
    session, test_user, test_workspace
):
    asset = await _holding(session, test_user, test_workspace)
    await _refresh(session, _lyp5_provider(history={"LYP5.DE": _closes("EUR", [(-1, "497.92"), (0, "5")], [(0, "100")])}))
    [listed] = await _suggestions(session, asset)
    assert listed.source == "listed"

    await _refresh(session, _lyp5_provider(497.92))

    [kept] = await _suggestions(session, asset)
    assert kept.id == listed.id and kept.status == "pending"


# --------------------------------------------------------------------------
# Holdings a split can't be suggested for
# --------------------------------------------------------------------------


async def test_a_synced_holding_is_never_suggested_a_split(
    session, test_user, test_workspace, test_connection
):
    asset = await _holding(session, test_user, test_workspace, connection_id=test_connection.id)

    await _refresh(session, _lyp5_provider())

    assert await _suggestions(session, asset) == []


async def test_a_manually_valued_holding_is_never_suggested_a_split(session, test_user, test_workspace):
    asset = await _holding(session, test_user, test_workspace, valuation_method="manual")

    await asset_split_detection.record_jump(session, asset, D("5"), None, None)
    await session.commit()

    assert await _suggestions(session, asset) == []


async def test_a_crypto_holding_is_never_suggested_a_split(session, test_user, test_workspace):
    asset = await _holding(
        session, test_user, test_workspace, name="Coin", ticker="COIN-USD", currency="USD",
        asset_type="crypto", quoted="500",
    )

    await _refresh(session, SplitProvider({"COIN-USD": _quote("COIN-USD", 5.0)}))

    assert await _suggestions(session, asset) == []


async def test_a_holding_with_no_trades_or_bought_after_the_split_is_left_alone(
    session, test_user, test_workspace
):
    untraded = await _holding(session, test_user, test_workspace, name="None", ticker="NON", bought_days_ago=None)
    late = await _holding(session, test_user, test_workspace, name="Late", ticker="LAT", bought_days_ago=0)
    history = {"NON": _closes("EUR", [(-1, "497.92"), (0, "5")], [(0, "100")]),
               "LAT": _closes("EUR", [(-1, "497.92"), (0, "5")], [(0, "100")])}
    provider = SplitProvider(
        {"NON": _quote("NON", 5.0, "EUR"), "LAT": _quote("LAT", 5.0, "EUR")}, history=history
    )

    await _refresh(session, provider)

    # Nothing was held before the split day, so there was nothing to split.
    assert await _suggestions(session, untraded) == []
    assert await _suggestions(session, late) == []
    # And the source was not asked about the one with no trades at all.
    assert [call[0] for call in provider.history_calls] == ["LAT"]


# --------------------------------------------------------------------------
# What the market source is asked, and when
# --------------------------------------------------------------------------


async def test_the_market_source_is_not_asked_without_a_jump(session, test_user, test_workspace):
    asset = await _holding(session, test_user, test_workspace)
    provider = _lyp5_provider(500.0, history={})

    await _refresh(session, provider)

    # 497.92 to 500.00 is 0.4%.
    assert provider.history_calls == []
    assert await _suggestions(session, asset) == []


async def test_two_holdings_of_one_ticker_ask_once_and_each_gets_its_suggestion(
    session, test_user, test_workspace
):
    first = await _holding(session, test_user, test_workspace, name="First")
    second = await _holding(session, test_user, test_workspace, name="Second", quoted_days_ago=2)
    history = _closes("EUR", [(-2, "497.92"), (-1, "497.92"), (0, "5")], [(0, "100")])
    provider = _lyp5_provider(history={"LYP5.DE": history})

    await _refresh(session, provider)

    [(_, start, _end, locked)] = provider.history_calls
    # From the earlier of the two stored prices, a week back.
    assert start == _day(-9) and locked is False
    assert len(await _suggestions(session, first)) == 1
    assert len(await _suggestions(session, second)) == 1


async def test_a_rate_limited_lookup_does_not_fail_the_refresh(session, test_user, test_workspace):
    asset = await _holding(session, test_user, test_workspace)
    provider = _lyp5_provider(history_error=MarketPriceRateLimitedError("simulated"))

    result = await _refresh(session, provider)

    assert result == {"refreshed": 1, "skipped": 0, "rate_limited": 0}
    await session.refresh(asset)
    assert asset.last_price == D("5")
    # The price was taken a day ago, so it is still estimated without closes.
    [suggestion] = await _suggestions(session, asset)
    assert suggestion.source == "estimated"


async def test_a_failing_lookup_does_not_fail_the_refresh(session, test_user, test_workspace):
    asset = await _holding(session, test_user, test_workspace)

    result = await _refresh(session, _lyp5_provider(history_error=RuntimeError("boom")))

    assert result["refreshed"] == 1
    await session.refresh(asset)
    assert asset.last_price == D("5")


# --------------------------------------------------------------------------
# The single-holding refresh
# --------------------------------------------------------------------------


async def test_refreshing_one_holding_suggests_too_and_asks_before_the_lock(
    session, test_user, test_workspace
):
    asset = await _holding(session, test_user, test_workspace)
    history = _closes("EUR", [(-1, "497.92"), (0, "5")], [(0, "100")])
    provider = _lyp5_provider(history={"LYP5.DE": history})

    assert await asset_service.refresh_market_price_asset(session, asset, market_provider=provider)
    await session.commit()

    [suggestion] = await _suggestions(session, asset)
    assert (suggestion.old_units, suggestion.new_units, suggestion.source) == (1, 100, "listed")
    [(_, _, _, locked)] = provider.history_calls
    assert locked is False
    assert asset.last_price == D("5")


async def test_refreshing_one_holding_in_another_currency_than_the_quote_suggests_nothing(
    session, test_user, test_workspace
):
    asset = await _holding(session, test_user, test_workspace)
    provider = SplitProvider({"LYP5.DE": _quote("LYP5.DE", 5.0, "USD")})

    assert await asset_service.refresh_market_price_asset(session, asset, market_provider=provider)
    await session.commit()

    assert await _suggestions(session, asset) == []


async def test_a_rate_limited_lookup_does_not_fail_refreshing_one_holding(
    session, test_user, test_workspace
):
    asset = await _holding(session, test_user, test_workspace)
    provider = _lyp5_provider(history_error=MarketPriceRateLimitedError("simulated"))

    assert await asset_service.refresh_market_price_asset(session, asset, market_provider=provider)
    await session.commit()

    assert asset.last_price == D("5")


# --------------------------------------------------------------------------
# The routes
# --------------------------------------------------------------------------


async def _suggested(session, user, workspace, **kwargs) -> tuple[Asset, AssetSplitSuggestion]:
    """LYP5, 1.63 units bought at 462, after a refresh that saw 497.92 -> 5.00."""
    asset = await _holding(session, user, workspace, **kwargs)
    await _refresh(session, _lyp5_provider())
    [suggestion] = await _suggestions(session, asset)
    return asset, suggestion


async def test_the_list_shows_the_holding_before_and_after(
    client: AsyncClient, session, auth_headers, test_user, test_workspace
):
    asset, suggestion = await _suggested(session, test_user, test_workspace)

    response = await client.get("/api/assets/split-suggestions", headers=auth_headers)

    assert response.status_code == 200
    # 1.63 units at 462 cost 753.06; times 100 the units are 163 and the
    # average 753.06 / 163 = 4.62. Nothing is stored for the preview.
    assert response.json() == [
        {
            "id": str(suggestion.id),
            "asset_id": str(asset.id),
            "date": today().isoformat(),
            "old_units": 1,
            "new_units": 100,
            "source": "estimated",
            "price_before": 497.92,
            "price_after": 5.0,
            "units_before": 1.63,
            "units_after": 163.0,
            "average_price_before": 462.0,
            "average_price_after": 4.62,
        }
    ]
    assert await _ledger_splits(session, asset) == []


async def test_a_reverse_split_preview_divides_the_units(
    client: AsyncClient, session, auth_headers, test_user, test_workspace
):
    await _holding(
        session, test_user, test_workspace, name="Reverse", ticker="REV", currency="USD",
        units="10", cost="0.40", quoted="0.50",
    )
    await _refresh(session, SplitProvider({"REV": _quote("REV", 5.10)}))

    [item] = (await client.get("/api/assets/split-suggestions", headers=auth_headers)).json()

    # 10 units at 0.40 cost 4.00; 10 into 1 leaves 1 unit at 4.00.
    assert (item["units_before"], item["units_after"]) == (10.0, 1.0)
    assert (item["average_price_before"], item["average_price_after"]) == (0.4, 4.0)


async def test_accepting_records_the_split_and_scales_the_position(
    client: AsyncClient, session, auth_headers, test_user, test_workspace
):
    asset, suggestion = await _suggested(session, test_user, test_workspace)

    response = await client.post(
        f"/api/assets/split-suggestions/{suggestion.id}/accept", headers=auth_headers
    )

    assert response.status_code == 201, response.text
    body = response.json()
    assert body["units"] == 163.0
    assert body["average_price"] == 4.62
    assert await _ledger_splits(session, asset) == [(today(), 1, 100)]
    await session.refresh(suggestion)
    assert suggestion.status == "accepted" and suggestion.resolved_at is not None
    assert (await client.get("/api/assets/split-suggestions", headers=auth_headers)).json() == []


async def test_accepting_with_another_ratio_and_date_records_those(
    client: AsyncClient, session, auth_headers, test_user, test_workspace
):
    asset, suggestion = await _suggested(session, test_user, test_workspace)

    response = await client.post(
        f"/api/assets/split-suggestions/{suggestion.id}/accept",
        headers=auth_headers,
        json={"old_units": 1, "new_units": 50, "date": _day(-1).isoformat()},
    )

    assert response.status_code == 201, response.text
    # 1.63 * 50 = 81.5 units, 753.06 / 81.5 = 9.24.
    assert response.json()["units"] == 81.5
    assert response.json()["average_price"] == 9.24
    assert await _ledger_splits(session, asset) == [(_day(-1), 1, 50)]


async def test_accepting_needs_both_units_or_neither(
    client: AsyncClient, session, auth_headers, test_user, test_workspace
):
    _, suggestion = await _suggested(session, test_user, test_workspace)

    response = await client.post(
        f"/api/assets/split-suggestions/{suggestion.id}/accept",
        headers=auth_headers,
        json={"new_units": 50},
    )

    assert response.status_code == 422


async def test_a_split_the_ledger_refuses_leaves_the_suggestion_pending(
    client: AsyncClient, session, auth_headers, test_user, test_workspace
):
    asset, suggestion = await _suggested(session, test_user, test_workspace)

    response = await client.post(
        f"/api/assets/split-suggestions/{suggestion.id}/accept",
        headers=auth_headers,
        json={"old_units": 1, "new_units": 50, "date": _day(3).isoformat()},
    )

    # A split can't be dated in the future.
    assert response.status_code == 422
    await session.refresh(suggestion)
    assert suggestion.status == "pending" and suggestion.resolved_at is None
    assert await _ledger_splits(session, asset) == []
    assert len((await client.get("/api/assets/split-suggestions", headers=auth_headers)).json()) == 1


async def test_a_suggestion_answered_twice_is_refused(
    client: AsyncClient, session, auth_headers, test_user, test_workspace
):
    asset, suggestion = await _suggested(session, test_user, test_workspace)
    url = f"/api/assets/split-suggestions/{suggestion.id}"
    assert (await client.post(f"{url}/accept", headers=auth_headers)).status_code == 201

    again = await client.post(f"{url}/accept", headers=auth_headers)
    dismiss = await client.post(f"{url}/dismiss", headers=auth_headers)

    assert again.status_code == 409
    assert again.json()["detail"] == "This split suggestion was already answered."
    assert dismiss.status_code == 409
    # The split was recorded once.
    assert await _ledger_splits(session, asset) == [(today(), 1, 100)]


async def test_dismissing_hides_it_for_good(
    client: AsyncClient, session, auth_headers, test_user, test_workspace
):
    asset, suggestion = await _suggested(session, test_user, test_workspace)
    url = f"/api/assets/split-suggestions/{suggestion.id}"

    first = await client.post(f"{url}/dismiss", headers=auth_headers)
    second = await client.post(f"{url}/dismiss", headers=auth_headers)
    accept = await client.post(f"{url}/accept", headers=auth_headers)

    assert first.status_code == 204 and second.status_code == 204
    # A dismissed one is answered: it can't be accepted any more.
    assert accept.status_code == 409
    assert (await client.get("/api/assets/split-suggestions", headers=auth_headers)).json() == []
    await session.refresh(suggestion)
    assert suggestion.status == "dismissed" and suggestion.resolved_at is not None
    # And another refresh with the same jump does not bring it back.
    asset.last_price = D("497.92")
    asset.last_price_at = datetime.combine(_day(-1), time(12), tzinfo=app_timezone())
    await session.commit()
    await _refresh(session, _lyp5_provider())
    assert [s.status for s in await _suggestions(session, asset)] == ["dismissed"]


async def test_a_viewer_sees_suggestions_but_cannot_answer_them(
    client: AsyncClient, session, auth_headers, viewer_auth_headers, test_user, test_workspace
):
    _, suggestion = await _suggested(session, test_user, test_workspace)
    url = f"/api/assets/split-suggestions/{suggestion.id}"

    assert (await client.get("/api/assets/split-suggestions", headers=viewer_auth_headers)).status_code == 200
    assert (await client.post(f"{url}/accept", headers=viewer_auth_headers)).status_code == 403
    assert (await client.post(f"{url}/dismiss", headers=viewer_auth_headers)).status_code == 403
    await session.refresh(suggestion)
    assert suggestion.status == "pending"


async def test_another_workspace_cannot_see_or_answer_a_suggestion(
    client: AsyncClient, session, auth_headers, test_user, test_workspace
):
    asset, suggestion = await _suggested(session, test_user, test_workspace)
    other = Workspace(
        id=uuid.uuid4(), name="Other", kind="personal", created_by_user_id=test_user.id,
        default_currency="EUR",
    )
    session.add(other)
    await session.flush()
    session.add(WorkspaceMember(id=uuid.uuid4(), workspace_id=other.id, user_id=test_user.id, role="owner"))
    await session.commit()
    headers = {**auth_headers, "X-Workspace-Id": str(other.id)}
    url = f"/api/assets/split-suggestions/{suggestion.id}"

    assert (await client.get("/api/assets/split-suggestions", headers=headers)).json() == []
    assert (await client.post(f"{url}/accept", headers=headers)).status_code == 404
    assert (await client.post(f"{url}/dismiss", headers=headers)).status_code == 404
    await session.refresh(suggestion)
    assert suggestion.status == "pending"
    assert await _ledger_splits(session, asset) == []


async def test_an_unknown_suggestion_is_not_found(client: AsyncClient, auth_headers):
    url = f"/api/assets/split-suggestions/{uuid.uuid4()}"

    assert (await client.post(f"{url}/accept", headers=auth_headers)).status_code == 404
    assert (await client.post(f"{url}/dismiss", headers=auth_headers)).status_code == 404


async def test_a_holding_linked_to_another_ticker_loses_its_suggestion_from_the_list(
    client: AsyncClient, session, auth_headers, test_user, test_workspace
):
    asset, suggestion = await _suggested(session, test_user, test_workspace)
    asset.ticker = "OTHER"
    await session.commit()

    assert (await client.get("/api/assets/split-suggestions", headers=auth_headers)).json() == []
    response = await client.post(
        f"/api/assets/split-suggestions/{suggestion.id}/accept", headers=auth_headers
    )
    assert response.status_code == 404


async def test_a_suggestion_of_the_ticker_it_had_does_not_correct_the_new_ones_prices(
    client: AsyncClient, session, auth_headers, test_user, test_workspace
):
    """Suggested on LYP5, 497.92 -> 5.00. The holding then becomes NEW, quoted
    at 400 after its own 2-for-1 of the same day."""
    asset, suggestion = await _suggested(session, test_user, test_workspace)
    asset.ticker = "NEW"
    asset.last_price = D("400")
    [stored] = (await session.execute(select(AssetValue).where(AssetValue.asset_id == asset.id))).scalars()
    stored.price = D("400")
    await session.commit()

    response = await client.post(
        f"/api/assets/{asset.id}/transactions",
        headers=auth_headers,
        json={"kind": "split", "date": today().isoformat(), "old_units": 1, "new_units": 2},
    )

    assert response.status_code == 201, response.text
    await session.refresh(asset)
    await session.refresh(stored)
    # 400 is nearer 497.92 than 5, but it was never LYP5's price: not 200.
    assert asset.last_price == D("400")
    assert stored.price == D("400")
    # The ledger has a split of those days, so going back to LYP5 must not
    # offer it a second time.
    await session.refresh(suggestion)
    assert suggestion.status == "accepted"


async def test_a_day_stored_under_the_ticker_it_had_is_still_corrected(
    client: AsyncClient, session, auth_headers, test_user, test_workspace
):
    """Yesterday's split, seen today, with yesterday stored before the open.
    The ticker is renamed before the split is recorded by hand."""
    asset = await _holding(session, test_user, test_workspace)
    await _store(session, asset, (-1, "497.92", "811.6096"))
    history = {"LYP5.DE": _closes("EUR", [(-2, "497.92"), (-1, "5.00")])}
    await _refresh(session, DatedProvider({"LYP5.DE": LatestClose(D("5.00"), None)}, history=history))
    asset.ticker = "RENAMED.DE"
    await session.commit()

    response = await client.post(
        f"/api/assets/{asset.id}/transactions",
        headers=auth_headers,
        json={"kind": "split", "date": _day(-1).isoformat(), "old_units": 1, "new_units": 100},
    )

    assert response.status_code == 201, response.text
    trend = await _trend(session, asset, test_workspace)
    # 163 x 4.9792 and 163 x 5.00, not 163 x 497.92 = 81160.96.
    assert trend[_day(-1)] == 811.61
    assert trend[today()] == 815.00


async def test_a_suggestion_of_the_ticker_it_had_does_not_hold_back_the_new_ones(
    client: AsyncClient, session, auth_headers, test_user, test_workspace
):
    asset, old = await _suggested(session, test_user, test_workspace)
    asset.ticker = "NVDA"
    asset.last_price = D("1200")
    asset.last_price_at = datetime.combine(_day(-1), time(12), tzinfo=app_timezone())
    await session.commit()

    # 1200 / 120 = 10, on the day LYP5's suggestion has.
    await _refresh(session, SplitProvider({"NVDA": _quote("NVDA", 120.0, "EUR")}))

    by_ticker = {s.ticker: s for s in await _suggestions(session, asset)}
    assert set(by_ticker) == {"LYP5.DE", "NVDA"}
    new = by_ticker["NVDA"]
    assert new.date == by_ticker["LYP5.DE"].date == today()
    assert (new.old_units, new.new_units, new.status) == (1, 10, "pending")
    listed = (await client.get("/api/assets/split-suggestions", headers=auth_headers)).json()
    assert [s["id"] for s in listed] == [str(new.id)]


async def test_recording_the_split_by_hand_answers_the_suggestion(
    client: AsyncClient, session, auth_headers, test_user, test_workspace
):
    asset, suggestion = await _suggested(session, test_user, test_workspace)

    response = await client.post(
        f"/api/assets/{asset.id}/transactions",
        headers=auth_headers,
        json={"kind": "split", "date": _day(-1).isoformat(), "old_units": 1, "new_units": 100},
    )

    assert response.status_code == 201, response.text
    # A day off and the same direction is the same split.
    await session.refresh(suggestion)
    assert suggestion.status == "accepted" and suggestion.resolved_at is not None
    assert (await client.get("/api/assets/split-suggestions", headers=auth_headers)).json() == []


async def _connect(session, asset: Asset, connection, *, cost: Optional[str] = None) -> None:
    """The holding linked to a bank connection after the suggestion was made."""
    asset.connection_id = connection.id
    if cost is not None:
        asset.external_metadata = {PROVIDER_COST_METADATA_KEY: cost, PROVIDER_UNITS_METADATA_KEY: str(asset.units)}
    await session.commit()


async def test_a_split_by_hand_on_a_holding_connected_since_is_refused_and_answers_nothing(
    client: AsyncClient, session, auth_headers, test_user, test_workspace, test_connection
):
    """Its units are the provider's, which already reflect the split."""
    asset, suggestion = await _suggested(session, test_user, test_workspace)
    await _connect(session, asset, test_connection)

    response = await client.post(
        f"/api/assets/{asset.id}/transactions",
        headers=auth_headers,
        json={"kind": "split", "date": today().isoformat(), "old_units": 1, "new_units": 100},
    )

    assert response.status_code == 422, response.text
    assert await _ledger_splits(session, asset) == []
    await session.refresh(suggestion)
    assert (suggestion.status, suggestion.split_id) == ("pending", None)


@pytest.mark.parametrize("cost", [None, "700.00"])
async def test_a_trade_by_hand_on_a_synced_holding_settles_the_split_its_ledger_has(
    client: AsyncClient, session, auth_headers, test_user, test_workspace, test_connection, cost
):
    """The replay settles suggestions whichever cost the holding ends up with:
    the ledger's, or the provider's when the trades cover other units."""
    asset, suggestion = await _suggested(session, test_user, test_workspace)
    asset.units = D("163")
    # A quote from before the open of the split's day, still per old unit.
    asset.last_price = D("497.92")
    split = AssetTransaction(
        asset_id=asset.id,
        workspace_id=test_workspace.id,
        kind="split",
        quantity=D("0"),
        price=D("0"),
        fee=D("0"),
        date=today(),
        old_units=1,
        new_units=100,
        source="manual",
    )
    session.add(split)
    await _connect(session, asset, test_connection, cost=cost)

    response = await client.post(
        f"/api/assets/{asset.id}/transactions",
        headers=auth_headers,
        json={"kind": "buy", "date": _day(-30).isoformat(), "quantity": 1, "price": 470},
    )

    assert response.status_code == 201, response.text
    await session.refresh(suggestion)
    assert (suggestion.status, suggestion.split_id) == ("accepted", split.id)
    await session.refresh(asset)
    assert asset.units == D("163")
    # The ledger holds 263 units, bought for 1.63 x 462 + 470 = 1223.06.
    assert asset.purchase_price == D(cost or "1223.06")
    # The quote is corrected before today's value takes it: 163 x 4.9792.
    value = await session.scalar(
        select(AssetValue).where(AssetValue.asset_id == asset.id, AssetValue.date == today())
    )
    assert value is not None and round(value.amount, 2) == D("811.61")


async def test_deleting_a_split_of_a_holding_connected_since_reopens_the_suggestion(
    client: AsyncClient, session, auth_headers, test_user, test_workspace, test_connection
):
    asset, suggestion = await _suggested(session, test_user, test_workspace)
    response = await client.post(f"/api/assets/split-suggestions/{suggestion.id}/accept", headers=auth_headers)
    assert response.status_code == 201, response.text
    await session.refresh(suggestion)
    split_id = suggestion.split_id
    await session.refresh(asset)
    await _connect(session, asset, test_connection)

    response = await client.delete(f"/api/assets/transactions/{split_id}", headers=auth_headers)

    assert response.status_code == 200, response.text
    await session.refresh(suggestion)
    assert (suggestion.status, suggestion.split_id) == ("pending", None)
    await session.refresh(asset)
    assert asset.units == D("163")
    # Not offered while the units are the provider's.
    assert (await client.get("/api/assets/split-suggestions", headers=auth_headers)).json() == []


async def test_a_split_the_other_way_does_not_answer_the_suggestion(
    client: AsyncClient, session, auth_headers, test_user, test_workspace
):
    asset, suggestion = await _suggested(session, test_user, test_workspace)

    response = await client.post(
        f"/api/assets/{asset.id}/transactions",
        headers=auth_headers,
        json={"kind": "split", "date": today().isoformat(), "old_units": 10, "new_units": 1},
    )

    assert response.status_code == 201, response.text
    await session.refresh(suggestion)
    assert suggestion.status == "pending"


# --------------------------------------------------------------------------
# Refreshes at another hour than the market's
# --------------------------------------------------------------------------


class DatedProvider(SplitProvider):
    """A split provider whose latest closes carry their own trading day."""

    def __init__(self, closes: dict[str, LatestClose], **kwargs) -> None:
        super().__init__({}, **kwargs)
        self._closes = closes

    async def get_latest_closes(self, symbols):
        return {s.upper(): self._closes.get(s.upper()) for s in symbols}


async def _store(session: AsyncSession, asset: Asset, *rows: tuple[int, str, str]) -> None:
    """The refresh's own daily values: (days from today, price, amount)."""
    for offset, price, amount in rows:
        session.add(
            AssetValue(asset_id=asset.id, date=_day(offset), price=D(price), amount=D(amount), source="sync")
        )
    await session.commit()


async def _trend(session: AsyncSession, asset: Asset, workspace: Workspace) -> dict[date, float]:
    points = await asset_service.get_asset_value_trend(session, asset.id, workspace.id)
    assert points is not None
    return {date.fromisoformat(str(p["date"])): round(p["amount"], 2) for p in points}


@pytest.mark.parametrize("by_hand", [False, True])
@pytest.mark.parametrize("dated, split_day", [(True, 815.00), (False, 811.61)], ids=["dated", "undated"])
async def test_a_day_stored_before_the_open_on_the_split_day_is_not_multiplied(
    client: AsyncClient, session, auth_headers, test_user, test_workspace, by_hand, dated, split_day
):
    """The split is yesterday's, and yesterday is stored at the day before's
    close, 497.92. A close that says its day replaces it with yesterday's own
    (ADR 0104); one that doesn't leaves it to be corrected with the split."""
    asset = await _holding(session, test_user, test_workspace)
    await _store(session, asset, (-2, "497.92", "811.6096"), (-1, "497.92", "811.6096"))
    history = {"LYP5.DE": _closes("EUR", [(-2, "497.92"), (-1, "5.00")])}
    provider = DatedProvider({"LYP5.DE": LatestClose(D("5.00"), _day(-1) if dated else None)}, history=history)

    await _refresh(session, provider)

    [suggestion] = await _suggestions(session, asset)
    assert suggestion.date == _day(-1)
    if by_hand:
        response = await client.post(
            f"/api/assets/{asset.id}/transactions",
            headers=auth_headers,
            json={"kind": "split", "date": _day(-1).isoformat(), "old_units": 1, "new_units": 100},
        )
    else:
        response = await client.post(
            f"/api/assets/split-suggestions/{suggestion.id}/accept", headers=auth_headers
        )
    assert response.status_code == 201, response.text

    trend = await _trend(session, asset, test_workspace)
    # 1.63 x 497.92; 163 x 5.00, or 163 x 4.9792 when corrected; 163 x 5.00.
    assert trend[_day(-2)] == 811.61
    assert trend[_day(-1)] == split_day
    assert trend[today()] == 815.00


async def test_a_refused_split_leaves_the_stored_prices_alone(
    client: AsyncClient, session, auth_headers, test_user, test_workspace
):
    asset, suggestion = await _suggested(session, test_user, test_workspace)
    asset_id, suggestion_id = asset.id, suggestion.id
    await _store(session, asset, (-1, "497.92", "811.6096"))

    response = await client.post(
        f"/api/assets/split-suggestions/{suggestion_id}/accept",
        headers=auth_headers,
        # Before the first buy: the ledger refuses it.
        json={"old_units": 1, "new_units": 100, "date": _day(-90).isoformat()},
    )

    assert response.status_code == 422
    price = await session.scalar(
        select(AssetValue.price).where(AssetValue.asset_id == asset_id, AssetValue.date == _day(-1))
    )
    assert price == D("497.92")


async def test_a_split_listed_for_today_is_found_before_the_market_opens(
    session, test_user, test_workspace
):
    """The latest close is yesterday's, already divided by today's split:
    1208.88 / 10 = 120.888."""
    asset = await _holding(
        session, test_user, test_workspace, ticker="NVDA", currency="USD", units="10", cost="900", quoted="1208.88"
    )
    history = {"NVDA": _closes("USD", [(-2, "1200.00"), (-1, "1208.88")], [(0, "10")])}
    provider = DatedProvider({"NVDA": LatestClose(D("120.888"), _day(-1))}, history=history)

    await _refresh(session, provider)

    [suggestion] = await _suggestions(session, asset)
    assert (suggestion.date, suggestion.old_units, suggestion.new_units, suggestion.source) == (
        today(), 1, 10, "listed",
    )


def _divided_close() -> LatestClose:
    """Yesterday's 1208.88, already divided by the 10-for-1 the source lists for today."""
    return LatestClose(D("120.888"), _day(-1), split_on=today())


async def _nvda(session, user, workspace, **extra) -> Asset:
    """10 units, with yesterday stored at its own close: 10 x 1208.88."""
    asset = await _holding(
        session, user, workspace, ticker="NVDA", currency="USD", units="10", cost="900", quoted="1208.88",
        last_price_on=_day(-1), **extra,
    )
    await _store(session, asset, (-1, "1208.88", "12088.80"))
    return asset


@pytest.mark.parametrize("one_holding", [False, True])
async def test_a_close_already_divided_by_todays_split_leaves_its_own_day_alone(
    client: AsyncClient, session, auth_headers, test_user, test_workspace, one_holding
):
    asset = await _nvda(session, test_user, test_workspace)
    history = {"NVDA": _closes("USD", [(-1, "1208.88")], [(0, "10")])}
    quote = _quote("NVDA", 120.888, "USD").model_copy(update={"price_on": _day(-1), "split_on": today()})
    provider = DatedProvider({} if one_holding else {"NVDA": _divided_close()}, history=history)
    provider._quotes = {"NVDA": quote}

    for _ in range(2):
        # The second run before the open changes nothing.
        if one_holding:
            assert await asset_service.refresh_market_price_asset(session, asset, market_provider=provider)
            await session.commit()
        else:
            await _refresh(session, provider)
        trend = await _trend(session, asset, test_workspace)
        # 10 x 1208.88, not 10 x 120.888; today waits for the split.
        assert (trend[_day(-1)], trend[today()]) == (12088.80, 1208.88)

    [suggestion] = await _suggestions(session, asset)
    assert (suggestion.date, suggestion.new_units, suggestion.source) == (today(), 10, "listed")
    response = await client.post(f"/api/assets/split-suggestions/{suggestion.id}/accept", headers=auth_headers)
    assert response.status_code == 201, response.text
    # 100 x 120.888, in the holding's own figure and in both days of its chart.
    assert round(response.json()["current_value"], 2) == 12088.80
    trend = await _trend(session, asset, test_workspace)
    assert (trend[_day(-1)], trend[today()]) == (12088.80, 12088.80)
    stored_today = await session.scalar(
        select(AssetValue.amount).where(AssetValue.asset_id == asset.id, AssetValue.date == today())
    )
    assert round(stored_today, 2) == D("12088.80")


async def test_a_divided_close_does_not_touch_the_past_of_a_holding_without_suggestions(
    session, test_user, test_workspace
):
    """A holding with no trades is never suggested a split, and its closes are never looked up."""
    asset = await _nvda(session, test_user, test_workspace, bought_days_ago=None)
    asset.units = D("10")
    await session.commit()
    provider = DatedProvider({"NVDA": _divided_close()})

    await _refresh(session, provider)

    prices = dict(
        (await session.execute(select(AssetValue.date, AssetValue.price).where(AssetValue.asset_id == asset.id)))
        .tuples().all()
    )
    assert prices == {_day(-1): D("1208.88"), today(): D("120.888")}


async def test_a_recorded_split_still_waits_for_its_own_days_close(session, test_user, test_workspace):
    """The source says the close is divided, and may be wrong: with the split
    in the ledger, a mistake would be worth ten times too much."""
    asset = await _nvda(session, test_user, test_workspace)
    session.add(
        AssetTransaction(
            asset_id=asset.id, workspace_id=test_workspace.id, kind="split", quantity=D(0), price=D(0), fee=D(0),
            date=today(), old_units=1, new_units=10, source="manual", created_at=datetime.now(timezone.utc),
        )
    )
    await session.commit()

    assert (await _refresh(session, DatedProvider({"NVDA": _divided_close()})))["skipped"] == 1


@pytest.mark.parametrize("one_holding", [False, True])
async def test_an_older_close_is_neither_stored_nor_looked_into(
    session, test_user, test_workspace, one_holding
):
    """The source drops a day it had given: going back to 1208.88 is no reverse split."""
    asset = await _holding(
        session, test_user, test_workspace, ticker="NVDA", currency="USD", units="100", quoted="120.888",
        last_price_on=_day(-1),
    )
    provider = DatedProvider(
        {"NVDA": LatestClose(D("1208.88"), _day(-2))}, history={"NVDA": _closes("USD", [(-2, "1208.88")])}
    )

    if one_holding:
        quote = _quote("NVDA", 1208.88, "USD").model_copy(update={"price_on": _day(-2)})
        provider._quotes = {"NVDA": quote}
        assert await asset_service.refresh_market_price_asset(session, asset, market_provider=provider)
        await session.commit()
    else:
        assert (await _refresh(session, provider))["skipped"] == 1

    assert asset.last_price == D("120.888")
    assert provider.history_calls == []
    assert await _suggestions(session, asset) == []


async def test_an_exchange_a_day_ahead_gets_its_split_dated_today(session, test_user, test_workspace):
    """Tokyo already trades tomorrow at the new price; today's close is the old one."""
    asset = await _holding(
        session, test_user, test_workspace, ticker="7203.T", currency="JPY", units="10", cost="9000", quoted="10000"
    )
    history = {"7203.T": _closes("JPY", [(-1, "10000"), (0, "10000")])}
    provider = DatedProvider({"7203.T": LatestClose(D("2000"), _day(1))}, history=history)

    await _refresh(session, provider)

    [suggestion] = await _suggestions(session, asset)
    assert (suggestion.date, suggestion.old_units, suggestion.new_units) == (today(), 1, 5)


async def test_an_older_close_does_not_withdraw_the_suggestion(session, test_user, test_workspace):
    asset, _ = await _suggested(session, test_user, test_workspace)
    provider = DatedProvider(
        {"LYP5.DE": LatestClose(D("497.92"), _day(-1))}, history={"LYP5.DE": _closes("EUR", [(-1, "497.92")])}
    )

    await _refresh(session, provider)

    [suggestion] = await _suggestions(session, asset)
    assert suggestion.status == "pending"


def test_a_price_that_is_not_a_number_is_not_a_jump():
    assert not is_jump(D("NaN"), D("5"))
    assert not is_jump(D("5"), D("NaN"))
    assert not is_jump(D("5"), D("Infinity"))


async def test_a_suggestion_with_nothing_left_to_split_is_not_listed(
    client: AsyncClient, session, auth_headers, test_user, test_workspace
):
    asset, _ = await _suggested(session, test_user, test_workspace)

    response = await client.post(
        f"/api/assets/{asset.id}/transactions",
        headers=auth_headers,
        json={"kind": "sell", "date": _day(-5).isoformat(), "quantity": 1.63, "price": 490},
    )

    assert response.status_code == 201, response.text
    assert (await client.get("/api/assets/split-suggestions", headers=auth_headers)).json() == []


async def test_a_split_dated_too_early_leaves_the_days_before_the_suggestion_alone(
    client: AsyncClient, session, auth_headers, test_user, test_workspace
):
    asset, suggestion = await _suggested(session, test_user, test_workspace)
    await _store(session, asset, (-3, "497.92", "811.6096"), (-2, "497.92", "811.6096"))

    response = await client.post(
        f"/api/assets/split-suggestions/{suggestion.id}/accept",
        headers=auth_headers,
        json={"date": _day(-20).isoformat()},
    )
    assert response.status_code == 201, response.text
    # The mistake is corrected: deleted, and recorded again on the right day.
    [split_id] = await session.scalars(
        select(AssetTransaction.id).where(AssetTransaction.asset_id == asset.id, AssetTransaction.kind == "split")
    )
    response = await client.delete(f"/api/assets/transactions/{split_id}", headers=auth_headers)
    assert response.status_code == 200, response.text
    response = await client.post(
        f"/api/assets/{asset.id}/transactions",
        headers=auth_headers,
        json={"kind": "split", "date": today().isoformat(), "old_units": 1, "new_units": 100},
    )
    assert response.status_code == 201, response.text

    trend = await _trend(session, asset, test_workspace)
    # 1.63 x 497.92 on both days, not 1.63 x 4.98.
    assert trend[_day(-3)] == trend[_day(-2)] == 811.61


async def test_confirming_after_an_older_close_came_back_keeps_the_value(
    client: AsyncClient, session, auth_headers, test_user, test_workspace
):
    asset, suggestion = await _suggested(session, test_user, test_workspace)
    await _refresh(
        session,
        DatedProvider(
            {"LYP5.DE": LatestClose(D("497.92"), _day(-1))}, history={"LYP5.DE": _closes("EUR", [(-1, "497.92")])}
        ),
    )

    response = await client.post(f"/api/assets/split-suggestions/{suggestion.id}/accept", headers=auth_headers)

    assert response.status_code == 201, response.text
    # 163 x 4.9792, not 163 x 497.92.
    assert round(response.json()["current_value"], 2) == 811.61


async def test_a_dismissed_suggestion_is_settled_by_the_split_recorded_by_hand(
    client: AsyncClient, session, auth_headers, test_user, test_workspace
):
    asset, suggestion = await _suggested(session, test_user, test_workspace)
    await client.post(f"/api/assets/split-suggestions/{suggestion.id}/dismiss", headers=auth_headers)

    response = await client.post(
        f"/api/assets/{asset.id}/transactions",
        headers=auth_headers,
        json={"kind": "split", "date": today().isoformat(), "old_units": 1, "new_units": 100},
    )

    assert response.status_code == 201, response.text
    await session.refresh(suggestion)
    assert suggestion.status == "accepted"


@pytest.mark.parametrize("answered_by", ["import", "confirm", "hand"])
async def test_taking_the_split_back_restores_the_prices_and_the_suggestion(
    client: AsyncClient, session, auth_headers, test_user, test_workspace, answered_by
):
    asset = await _holding(session, test_user, test_workspace)
    await _store(session, asset, (-2, "497.92", "811.6096"), (-1, "497.92", "811.6096"))
    history = {"LYP5.DE": _closes("EUR", [(-2, "497.92"), (-1, "5.00")])}
    provider = DatedProvider({"LYP5.DE": LatestClose(D("5.00"), None)}, history=history)
    await _refresh(session, provider)
    [suggestion] = await _suggestions(session, asset)
    before = await _trend(session, asset, test_workspace)
    split = {"kind": "split", "date": _day(-1).isoformat(), "old_units": 1, "new_units": 100}

    # Twice: answered again after being taken back, it is corrected again.
    for _ in range(2):
        if answered_by == "import":
            csv = f"ticker,date,quantity,price,kind,currency,old_units,new_units\nLYP5.DE,{_day(-1)},,,split,EUR,1,100\n"
            orders = asset_import_service.parse_orders_csv(csv.encode())[0]
            await asset_import_service.import_orders(
                session, test_workspace.id, test_user.id, orders, market_provider=provider
            )
        elif answered_by == "confirm":
            response = await client.post(
                f"/api/assets/split-suggestions/{suggestion.id}/accept", headers=auth_headers
            )
            assert response.status_code == 201, response.text
        else:
            response = await client.post(f"/api/assets/{asset.id}/transactions", headers=auth_headers, json=split)
            assert response.status_code == 201, response.text
        [suggestion] = await _suggestions(session, asset)
        assert suggestion.status == "accepted"
        # 163 x 4.9792.
        assert (await _trend(session, asset, test_workspace))[_day(-1)] == 811.61

        if answered_by == "import":
            [log] = await session.scalars(select(ImportLog))
            await asset_import_service.undo_import(session, test_workspace.id, log)
        else:
            [split_id] = await session.scalars(
                select(AssetTransaction.id).where(
                    AssetTransaction.asset_id == asset.id, AssetTransaction.kind == "split"
                )
            )
            response = await client.delete(f"/api/assets/transactions/{split_id}", headers=auth_headers)
            assert response.status_code == 200, response.text

        # 1.63 x 497.92, not 1.63 x 4.9792.
        after = await _trend(session, asset, test_workspace)
        assert after == before and after[_day(-1)] == 811.61
        [suggestion] = await _suggestions(session, asset)
        assert (suggestion.status, suggestion.resolved_at, suggestion.split_id) == ("pending", None, None)


async def test_taking_the_split_back_leaves_a_dismissed_suggestion_dismissed(
    client: AsyncClient, session, auth_headers, test_user, test_workspace
):
    asset, suggestion = await _suggested(session, test_user, test_workspace)
    await client.post(f"/api/assets/split-suggestions/{suggestion.id}/dismiss", headers=auth_headers)
    await session.refresh(suggestion)
    dismissed_at = suggestion.resolved_at
    await client.post(
        f"/api/assets/{asset.id}/transactions",
        headers=auth_headers,
        json={"kind": "split", "date": today().isoformat(), "old_units": 1, "new_units": 100},
    )
    [split_id] = await session.scalars(
        select(AssetTransaction.id).where(AssetTransaction.asset_id == asset.id, AssetTransaction.kind == "split")
    )

    response = await client.delete(f"/api/assets/transactions/{split_id}", headers=auth_headers)

    assert response.status_code == 200, response.text
    [suggestion] = await _suggestions(session, asset)
    assert suggestion.status == "dismissed"
    assert dismissed_at is not None and suggestion.resolved_at is not None
    assert suggestion.resolved_at.replace(tzinfo=None) == dismissed_at.replace(tzinfo=None)


async def test_editing_the_split_far_from_the_suggestion_keeps_it_answered(
    client: AsyncClient, session, auth_headers, test_user, test_workspace
):
    asset, suggestion = await _suggested(session, test_user, test_workspace)
    await client.post(f"/api/assets/split-suggestions/{suggestion.id}/accept", headers=auth_headers)
    [split_id] = await session.scalars(
        select(AssetTransaction.id).where(AssetTransaction.asset_id == asset.id, AssetTransaction.kind == "split")
    )

    response = await client.patch(
        f"/api/assets/transactions/{split_id}", headers=auth_headers, json={"date": _day(-20).isoformat()}
    )

    assert response.status_code == 200, response.text
    [suggestion] = await _suggestions(session, asset)
    assert suggestion.status == "accepted"


async def test_a_price_written_again_since_the_split_is_kept_when_it_is_taken_back(
    client: AsyncClient, session, auth_headers, test_user, test_workspace
):
    asset, suggestion = await _suggested(session, test_user, test_workspace)
    await _refresh(
        session,
        DatedProvider(
            {"LYP5.DE": LatestClose(D("497.92"), _day(-1))}, history={"LYP5.DE": _closes("EUR", [(-1, "497.92")])}
        ),
    )
    await client.post(f"/api/assets/split-suggestions/{suggestion.id}/accept", headers=auth_headers)
    await _refresh(session, _lyp5_provider(5.1))
    [split_id] = await session.scalars(
        select(AssetTransaction.id).where(AssetTransaction.asset_id == asset.id, AssetTransaction.kind == "split")
    )

    response = await client.delete(f"/api/assets/transactions/{split_id}", headers=auth_headers)

    assert response.status_code == 200, response.text
    # 1.63 x 5.10.
    assert round(response.json()["current_value"], 2) == 8.31


async def _before_the_open(client, session, auth_headers, user, workspace) -> tuple[Asset, uuid.UUID]:
    """The split is yesterday's, confirmed, and yesterday's row held 497.92,
    which a price with no day of its own left there."""
    asset = await _holding(session, user, workspace)
    await _store(session, asset, (-2, "497.92", "811.6096"), (-1, "497.92", "811.6096"))
    history = {"LYP5.DE": _closes("EUR", [(-2, "497.92"), (-1, "5.00")])}
    await _refresh(session, DatedProvider({"LYP5.DE": LatestClose(D("5.00"), None)}, history=history))
    [suggestion] = await _suggestions(session, asset)
    response = await client.post(f"/api/assets/split-suggestions/{suggestion.id}/accept", headers=auth_headers)
    assert response.status_code == 201, response.text
    return asset, await _split_id(session, asset)


async def _split_id(session: AsyncSession, asset: Asset) -> uuid.UUID:
    [split_id] = await session.scalars(
        select(AssetTransaction.id).where(AssetTransaction.asset_id == asset.id, AssetTransaction.kind == "split")
    )
    return split_id


@pytest.mark.parametrize(
    "edit",
    [
        {"old_units": 1, "new_units": 50},
        # Recorded backwards: nothing to correct, the day is its 0.0163 units.
        {"old_units": 100, "new_units": 1},
        {"date": today().isoformat()},
    ],
    ids=["ratio", "reversed", "date"],
)
async def test_editing_the_split_corrects_the_day_again(
    client: AsyncClient, session, auth_headers, test_user, test_workspace, edit
):
    asset, split_id = await _before_the_open(client, session, auth_headers, test_user, test_workspace)

    response = await client.patch(f"/api/assets/transactions/{split_id}", headers=auth_headers, json=edit)

    assert response.status_code == 200, response.text
    trend = await _trend(session, asset, test_workspace)
    # 81.5 x 9.9584 and 1.63 x 497.92 are both 811.61; 0.0163 x 497.92 is 8.12.
    assert trend[_day(-1)] == (8.12 if edit.get("old_units") == 100 else 811.61)

    # And back: the first correction again, not one on top of the other.
    back = {"date": _day(-1).isoformat(), "old_units": 1, "new_units": 100}
    response = await client.patch(f"/api/assets/transactions/{split_id}", headers=auth_headers, json=back)
    assert response.status_code == 200, response.text
    assert (await _trend(session, asset, test_workspace))[_day(-1)] == 811.61
    response = await client.delete(f"/api/assets/transactions/{split_id}", headers=auth_headers)
    assert response.status_code == 200, response.text
    assert (await _trend(session, asset, test_workspace))[_day(-1)] == 811.61


async def test_two_prices_stored_on_one_day_both_come_back(session, test_user, test_workspace):
    asset = await _holding(session, test_user, test_workspace)
    # Next to the day's own row, as a value typed by hand that a refresh took over.
    await _store(session, asset, (0, "510.00", "831.3"))
    await _refresh(session, _lyp5_provider())
    rows = list(
        await session.scalars(select(AssetValue).where(AssetValue.asset_id == asset.id, AssetValue.date == today()))
    )
    for row, price in zip(rows, ("497.92", "510.00"), strict=True):
        row.price = D(price)
    await session.commit()
    [suggestion] = await _suggestions(session, asset)

    await asset_split_detection.rescale_old_prices(session, asset, suggestion, today(), D(100))
    assert sorted(D(str(r.price)) for r in rows) == [D("4.9792"), D("5.1")]
    await asset_split_detection._reopen(session, asset, suggestion)

    assert sorted(D(str(r.price)) for r in rows) == [D("497.92"), D("510.00")]


async def test_the_same_price_quoted_again_since_the_split_is_kept_when_it_is_taken_back(
    client: AsyncClient, session, auth_headers, test_user, test_workspace
):
    asset, suggestion = await _suggested(session, test_user, test_workspace)
    await _refresh(
        session,
        DatedProvider(
            {"LYP5.DE": LatestClose(D("500"), _day(-1))}, history={"LYP5.DE": _closes("EUR", [(-1, "500")])}
        ),
    )
    await client.post(f"/api/assets/split-suggestions/{suggestion.id}/accept", headers=auth_headers)
    await session.refresh(asset)
    assert D(str(asset.last_price)) == D("5")
    await _refresh(session, _lyp5_provider(5.0))

    response = await client.delete(
        f"/api/assets/transactions/{await _split_id(session, asset)}", headers=auth_headers
    )

    assert response.status_code == 200, response.text
    # 1.63 x 5.00.
    assert round(response.json()["current_value"], 2) == 8.15
