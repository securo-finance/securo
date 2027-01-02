"""Splits a price refresh suggests for a holding (ADR 0103).

A split moves a market price by a whole ratio overnight, and a holding whose
ledger has no split then shows its units at the new price: a 100-for-1 split
turns 1.63 units at 497.92 into 1.63 units at 5.00. Nothing here applies
anything. A refresh that sees a price move by 1.4x or more asks the market
source for that symbol's daily closes and splits, and a split it can account
for is stored as a suggestion the person confirms, edits or dismisses.

The first half is pure: the ratios and the choice of a split. The second half
reads and writes the holding's suggestions; it runs with the holding's row
locked and never calls the market source (``fetch_history`` is called before
the lock).

R below is a split's ratio, `new_units / old_units`, which is also the price
before over the price after: 100 for a 1-for-100 split, 0.1 for a reverse
1-for-10.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from fractions import Fraction
from typing import Optional, Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_timezone, app_today
from app.models.asset import ASSET_PRICE_DECIMALS, Asset
from app.models.asset_split_suggestion import AssetSplitSuggestion
from app.models.asset_transaction import AssetTransaction
from app.models.asset_value import AssetValue
from app.providers.market_price import _MINOR_UNIT_SUFFIXES, DailyCloses, MarketPriceProvider
from app.services import stalled_quote

logger = logging.getLogger(__name__)

# A price must move by at least this factor for a split to be looked for.
MIN_JUMP = Decimal("1.4")
# Ratios real splits come in. Anything else (a 2.33 drop) is a move, not a split.
COMMON_FACTORS = (2, 3, 4, 5, 10, 20, 25, 50, 100, 1000)
# How far an observed factor may be from a common one: 5% for the small
# ratios, which a market move can come close to, 10% from 10 on.
_TOLERANCE_SMALL = Decimal("0.05")
_TOLERANCE_LARGE = Decimal("0.10")
# Two events this close, in the same direction, are the same split: a broker
# books it on another day than the ex-date.
MATCH_DAYS = 7
# A listed split dated before the stored price may already be in that price,
# unless its ratio is still close to the move that was seen.
_LISTED_BEFORE_TOLERANCE = Decimal("1.5")
# How close a day's own move must be to the whole move, to be where it happened.
_DAY_TOLERANCE = Decimal("1.25")
# A reverse jump this soon after one, to the price from before it, is the
# price coming back, not a reverse split.
SLIP_DAYS = 30
_SLIP_TOLERANCE = Decimal("0.10")
# A listed ratio is whole when it is a fraction of small numbers this closely.
_WHOLE_DENOMINATOR = 10
_WHOLE_TOLERANCE = Decimal("0.001")
# Currencies whose quotes Yahoo may give in the minor unit.
_MINOR_UNIT_CURRENCY_CODES = ("GBP", "ZAR", "ILS")


@dataclass(frozen=True)
class Found:
    date: date
    old_units: int
    new_units: int
    source: str  # 'listed' or 'estimated'


# --------------------------------------------------------------------------
# Pure part
# --------------------------------------------------------------------------


def _factor(ratio: Decimal) -> Decimal:
    """How many times the price moved, whichever way: 1 or more."""
    return ratio if ratio >= 1 else 1 / ratio


def _apart(a: Decimal, b: Decimal) -> Decimal:
    """How far two ratios are from each other, as a factor: 1 or more."""
    return max(a / b, b / a)


def _direction(ratio: Decimal) -> int:
    return (ratio > 1) - (ratio < 1)


def is_jump(before: Decimal, after: Decimal) -> bool:
    """Whether the price moved enough for a split to be looked for."""
    # NaN can't be compared: one bad quote would end the whole sweep.
    if not (before.is_finite() and after.is_finite()):
        return False
    return before > 0 and after > 0 and _apart(before, after) >= MIN_JUMP


def common_split(ratio: Decimal) -> Optional[tuple[int, int]]:
    """The common split a price ratio is close to, as (old_units, new_units)."""
    if ratio <= 0:
        return None
    factor = _factor(ratio)
    nearest = min(COMMON_FACTORS, key=lambda c: abs(factor / c - 1))
    tolerance = _TOLERANCE_SMALL if nearest < 10 else _TOLERANCE_LARGE
    if abs(factor / nearest - 1) > tolerance:
        return None
    return (1, nearest) if ratio >= 1 else (nearest, 1)


def whole_ratio(ratio: Decimal) -> Optional[tuple[int, int]]:
    """A ratio the source lists as a fraction of small whole numbers.

    Yahoo lists spin-offs as ratios like 1.281; those are not splits.
    """
    if ratio <= 0:
        return None
    factor = _factor(ratio)
    fraction = Fraction(factor).limit_denominator(_WHOLE_DENOMINATOR)
    if fraction.numerator == fraction.denominator:
        return None
    if abs(Decimal(fraction.numerator) / Decimal(fraction.denominator) / factor - 1) > _WHOLE_TOLERANCE:
        return None
    if ratio >= 1:
        return fraction.denominator, fraction.numerator
    return fraction.numerator, fraction.denominator


def same_event(day_a: date, ratio_a: Decimal, day_b: date, ratio_b: Decimal) -> bool:
    """Whether two splits are one: a week apart at most, in the same direction."""
    return (
        abs((day_a - day_b).days) <= MATCH_DAYS
        and _direction(ratio_a) != 0
        and _direction(ratio_a) == _direction(ratio_b)
    )


def find_split(
    *,
    before: Decimal,
    before_on: date,
    after: Decimal,
    after_on: date,
    today: date,
    currency: str,
    ticker: str,
    history: Optional[DailyCloses],
    recorded: Sequence[tuple[date, Decimal]],
) -> Optional[Found]:
    """The split that explains a price going from ``before`` (seen on
    ``before_on``) to ``after`` (on ``after_on``), if any.

    ``after_on`` is the new close's own day. It can be before ``today``: until
    the market opens on a split's day, the latest close is the day before's,
    already divided by a split the source lists for today. It can also be
    after it, on an exchange a calendar day ahead. ``recorded`` are the
    ledger's splits as (day, ratio).
    """
    if not is_jump(before, after):
        return None
    if history is not None and history.currency != currency:
        # Quoted in another currency now: that moves a price by any factor.
        return None
    observed = before / after
    window_start = before_on - timedelta(days=MATCH_DAYS)

    if history is not None:
        listed = [
            (day, ratio)
            for day, ratio in history.splits
            if ratio > 0
            and window_start <= day <= max(after_on, today)
            and _direction(ratio) == _direction(observed)
            and not any(same_event(day, ratio, d, r) for d, r in recorded)
            # The stored price may already be after a split that long ago.
            and (day > before_on or _apart(ratio, observed) <= _LISTED_BEFORE_TOLERANCE)
        ]
        if listed:
            day, ratio = min(listed, key=lambda item: _apart(item[1], observed))
            whole = whole_ratio(ratio)
            return Found(day, whole[0], whole[1], "listed") if whole else None
        series = [(d, p) for d, p in history.closes if window_start <= d <= after_on]
        if not series or series[-1][0] < after_on or is_jump(series[-1][1], after):
            # The daily bar lags behind the price in hand.
            series.append((after_on, after))
        candidate: Optional[tuple[date, tuple[int, int]]] = None
        for (_, previous), (day, current) in reversed(list(zip(series, series[1:]))):
            if not is_jump(previous, current):
                continue
            ratio = previous / current
            split = common_split(ratio)
            if (
                split is not None
                and _direction(ratio) == _direction(observed)
                and _apart(ratio, observed) <= _DAY_TOLERANCE
            ):
                candidate = (day, split)
                break
        if candidate is None:
            # A drift over days, or a stored price that was not this symbol's.
            return None
        day, split = candidate
    else:
        if (after_on - before_on).days > MATCH_DAYS:
            return None
        found = common_split(observed)
        if found is None:
            return None
        day, split = after_on, found

    if any(same_event(day, observed, d, r) for d, r in recorded):
        return None
    if max(split) // min(split) == 100 and (
        ticker.upper().endswith(_MINOR_UNIT_SUFFIXES) or currency in _MINOR_UNIT_CURRENCY_CODES
    ):
        # A pence-for-pounds slip looks the same: only a listed split is trusted.
        return None
    return Found(day, split[0], split[1], "estimated")


# --------------------------------------------------------------------------
# Reading and recording
# --------------------------------------------------------------------------


def _basic(asset: Asset) -> bool:
    return bool(
        asset.valuation_method == "market_price"
        and asset.connection_id is None
        and asset.ticker
        and asset.type != "crypto"
        and asset.units is not None
        and asset.units > 0
        and asset.last_price is not None
        and asset.last_price > 0
        and asset.last_price_at is not None
        # A broker's value in place of a stalled quote (ADR 0107) is no quote:
        # the market coming back from it is not a split.
        and stalled_quote.in_use(asset) is None
    )


def eligible(asset: Asset, provider: MarketPriceProvider) -> bool:
    """Whether a split can be suggested for this holding at all."""
    return _basic(asset) and provider.has_daily_closes(asset.ticker or "")


def quoted_on(asset: Asset) -> Optional[date]:
    """The day the stored price was taken, in the app's calendar."""
    at = asset.last_price_at
    if at is None:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return at.astimezone(app_timezone()).date()


async def fetch_history(
    provider: MarketPriceProvider, ticker: str, before_on: date, today: date
) -> Optional[DailyCloses]:
    """The symbol's closes and splits from a week before the stored price.

    Never raises: a refresh goes on without it, a rate limit included.
    """
    try:
        return await provider.get_daily_closes(ticker, before_on - timedelta(days=MATCH_DAYS), today)
    except Exception as e:
        logger.warning("Split lookup failed for %s: %s", ticker, e)
        return None


def _ratio(old_units: int, new_units: int) -> Decimal:
    return Decimal(new_units) / Decimal(old_units)


def _price(value: Decimal) -> Decimal:
    return value.quantize(Decimal(1).scaleb(-ASSET_PRICE_DECIMALS), rounding=ROUND_HALF_UP)


async def record_jump(
    session: AsyncSession,
    asset: Asset,
    new_price: Decimal,
    new_on: Optional[date],
    history: Optional[DailyCloses],
) -> None:
    """Suggest a split if ``new_price`` is a jump from the holding's stored one.

    Called with the holding's row locked, before the refresh overwrites its
    price. It only reads and writes this holding's suggestions.
    """
    # Not imported at the top: that service imports this one.
    from app.services import asset_transaction_service

    if not _basic(asset):
        return
    today = app_today()
    after_on = new_on or today
    before_on = quoted_on(asset)
    before = Decimal(str(asset.last_price))
    after = Decimal(str(new_price))
    if before_on is None or not is_jump(before, after):
        return
    observed = before / after

    # Only this ticker's: a holding linked to another one since keeps the old
    # one's suggestions, which say nothing about this price.
    existing = list(
        (
            await session.execute(
                select(AssetSplitSuggestion).where(
                    AssetSplitSuggestion.asset_id == asset.id, AssetSplitSuggestion.ticker == asset.ticker
                )
            )
        ).scalars()
    )
    for suggestion in existing:
        # The price went back to where it was: the earlier move was a slip in
        # the source, not a split, and this is not a reverse split.
        if (
            (after_on - suggestion.date).days <= SLIP_DAYS
            and _direction(_ratio(suggestion.old_units, suggestion.new_units)) != _direction(observed)
            and _apart(Decimal(suggestion.price_before), after) <= 1 + _SLIP_TOLERANCE
        ):
            # A close from before the suggestion's day is only an older price.
            older = after_on < suggestion.date
            if suggestion.status == "pending" and suggestion.source == "estimated" and not older:
                await session.delete(suggestion)
            return

    ledger = (
        await session.execute(select(AssetTransaction).where(AssetTransaction.asset_id == asset.id))
    ).scalars().all()
    recorded = [
        (tx.date, _ratio(tx.old_units, tx.new_units))
        for tx in ledger
        if tx.kind == "split" and tx.old_units and tx.new_units
    ]
    found = find_split(
        before=before,
        before_on=before_on,
        after=after,
        after_on=after_on,
        today=today,
        currency=asset.currency,
        ticker=asset.ticker or "",
        history=history,
        recorded=recorded,
    )
    if found is None:
        return
    # A split can't be dated in the future, which an exchange ahead of the
    # app's calendar would do.
    split_on = min(found.date, today)
    if asset_transaction_service.nothing_held_before(list(ledger), split_on):
        return
    ratio = _ratio(found.old_units, found.new_units)
    for suggestion in existing:
        # A dismissed one never comes back, and the date is unique.
        if suggestion.date == split_on or same_event(
            split_on, ratio, suggestion.date, _ratio(suggestion.old_units, suggestion.new_units)
        ):
            return
    session.add(
        AssetSplitSuggestion(
            workspace_id=asset.workspace_id,
            asset_id=asset.id,
            ticker=asset.ticker,
            date=split_on,
            old_units=found.old_units,
            new_units=found.new_units,
            source=found.source,
            status="pending",
            price_before=_price(before),
            price_after=_price(after),
        )
    )


def _as_applied(split_on: date, ratio: Decimal) -> list[str]:
    return [split_on.isoformat(), str(ratio)]


def _utc(moment: Optional[datetime]) -> Optional[str]:
    if moment is None:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).isoformat()


async def rescale_old_prices(
    session: AsyncSession, asset: Asset, suggestion: AssetSplitSuggestion, split_on: date, ratio: Decimal
) -> None:
    """Put the days stored at the old price from the split on into new units.

    The split's day can hold the previous close: a price whose provider can't
    say its day is stored under the day it was fetched, and a trade carries the
    last price known (ADR 0104). The split is only seen on the next one. Once
    recorded, the value series multiplies that day's price by the new units:
    a day worth 100 times too much. Only prices the refresh stored up to the
    day the jump was seen are touched, and only those nearer the old price
    than the new one. The day's value doesn't change, so neither does its
    ``amount``.

    Never before the suggested day: a split dated too early by mistake would
    divide prices that are right, and correcting its date would not restore
    them. The holding's current price follows the same rule, since an older
    close can be written back after the jump was seen.

    What it changes is kept in ``suggestion.undo``, for ``_restore_prices``.
    """
    undo = {**(suggestion.undo or {}), "split": _as_applied(split_on, ratio), "last_price": None, "prices": []}
    suggestion.undo = undo
    before, after = Decimal(suggestion.price_before), Decimal(suggestion.price_after)
    if _direction(ratio) != _direction(before / after):
        return
    seen_at = suggestion.created_at
    if seen_at.tzinfo is None:
        seen_at = seen_at.replace(tzinfo=timezone.utc)
    first, last = max(split_on, suggestion.date), seen_at.astimezone(app_timezone()).date()
    same_ticker = suggestion.ticker == asset.ticker
    if not same_ticker:
        # The holding changed ticker since: only the days before the jump was
        # seen are surely at the old one's prices.
        last -= timedelta(days=1)

    def at_the_old_price(price: Decimal) -> bool:
        return _apart(price, before) < _apart(price, after)

    last_price: Optional[list[Optional[str]]] = None
    prices: list[list[str]] = []
    price_on = quoted_on(asset)
    if same_ticker and asset.last_price and price_on is not None and first <= price_on <= last:
        current = Decimal(str(asset.last_price))
        if at_the_old_price(current):
            # `last_price_at` stays: the refresh still waits for a close from
            # the split's day.
            asset.last_price = _price(current / ratio)
            last_price = [str(current), str(asset.last_price), _utc(asset.last_price_at)]
    rows = await session.execute(
        select(AssetValue).where(
            AssetValue.asset_id == asset.id,
            AssetValue.source == "sync",
            AssetValue.date >= first,
            AssetValue.date <= last,
            AssetValue.price > 0,
        )
    )
    for row in rows.scalars():
        price = Decimal(str(row.price))
        if at_the_old_price(price):
            row.price = _price(price / ratio)
            prices.append([row.date.isoformat(), str(price), str(row.price)])
    suggestion.undo = {**undo, "last_price": last_price, "prices": prices}


def mark_accepted(suggestion: AssetSplitSuggestion) -> None:
    """Answer it with a split, keeping what to go back to."""
    suggestion.undo = {"status": suggestion.status, "resolved_at": _utc(suggestion.resolved_at)}
    suggestion.status = "accepted"
    suggestion.resolved_at = datetime.now(timezone.utc)


async def _restore_prices(session: AsyncSession, asset: Asset, suggestion: AssetSplitSuggestion) -> None:
    """Put back the prices ``rescale_old_prices`` divided. One written again
    since is left as it is."""
    undo = suggestion.undo or {}
    if undo.get("last_price") and asset.last_price is not None and asset.ticker == suggestion.ticker:
        old, new, quoted_at = undo["last_price"]
        # A refresh can bring the same number again: only its time tells.
        if Decimal(str(asset.last_price)) == Decimal(new) and _utc(asset.last_price_at) == quoted_at:
            asset.last_price = Decimal(old)
    # A day can hold two prices, so each is found by its number too.
    prices = {(date.fromisoformat(day), Decimal(new)): Decimal(old) for day, old, new in undo.get("prices") or []}
    if prices:
        rows = await session.execute(
            select(AssetValue).where(
                AssetValue.asset_id == asset.id,
                AssetValue.source == "sync",
                AssetValue.price.is_not(None),
                AssetValue.date.in_({day for day, _ in prices}),
            )
        )
        for row in rows.scalars():
            row.price = prices.get((row.date, Decimal(str(row.price))), row.price)


async def _reopen(session: AsyncSession, asset: Asset, suggestion: AssetSplitSuggestion) -> None:
    """Take the answer back: the split that gave it left the ledger.

    The corrected prices go back too, or the old units would be multiplied by
    a price per new unit.
    """
    await _restore_prices(session, asset, suggestion)
    undo = suggestion.undo or {}
    resolved_at = undo.get("resolved_at")
    suggestion.status = undo.get("status", "pending")
    suggestion.resolved_at = datetime.fromisoformat(resolved_at) if resolved_at else None
    suggestion.split_id = None
    suggestion.undo = None


async def settle_recorded(session: AsyncSession, asset: Asset, ledger: Sequence[AssetTransaction]) -> None:
    """Keep the holding's suggestions in step with the splits in its ledger.

    A split recorded by hand, edited or imported answers the suggestion the
    same as its Confirm button, one dismissed before included. One seen on a
    ticker the holding no longer has is answered too, since the ledger has
    that split whatever the ticker. A split deleted, by hand or by undoing the
    import that brought it, reopens the suggestion it had answered. One whose
    ratio or date was edited has the old prices corrected again by the new one.
    """
    suggestions = (
        await session.execute(select(AssetSplitSuggestion).where(AssetSplitSuggestion.asset_id == asset.id))
    ).scalars().all()
    if not suggestions:
        return
    splits = [
        (tx.id, tx.date, _ratio(tx.old_units, tx.new_units))
        for tx in ledger
        if tx.kind == "split" and tx.old_units and tx.new_units
    ]
    recorded = {split_id: (split_on, ratio) for split_id, split_on, ratio in splits}
    for suggestion in suggestions:
        if suggestion.status == "accepted":
            split = recorded.get(suggestion.split_id) if suggestion.split_id else None
            if split is not None:
                if (suggestion.undo or {}).get("split") != _as_applied(*split):
                    await _restore_prices(session, asset, suggestion)
                    await rescale_old_prices(session, asset, suggestion, *split)
                continue
            await _reopen(session, asset, suggestion)
        ratio = _ratio(suggestion.old_units, suggestion.new_units)
        match = next((s for s in splits if same_event(suggestion.date, ratio, *s[1:])), None)
        if match is not None:
            mark_accepted(suggestion)
            suggestion.split_id = match[0]
            await rescale_old_prices(session, asset, suggestion, *match[1:])
