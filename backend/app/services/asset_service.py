import logging
from bisect import bisect_right
from operator import itemgetter
import uuid
from collections.abc import Collection, Iterable, Sequence
from datetime import date, datetime, timezone, timedelta
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Optional, cast

from fastapi import HTTPException, status
from sqlalchemy import and_, delete as sa_delete, select, func, desc, or_, update as sa_update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_timezone, app_today, today_in, workspace_timezone
from app.core.currency import UnsupportedCurrency, check_transaction_currency
from app.core.money import MoneyOutOfRange, bounded_asset_value, bounded_money
from app.models.account import Account
from app.models.asset import (
    ASSET_PRICE_DECIMALS,
    ASSET_QUANTITY_DECIMALS,
    LOAN_COLLATERAL_TYPES,
    PROVIDER_SELL_DATE_METADATA_KEY,
    PROVIDER_UNITS_METADATA_KEY,
    PROVIDER_VALUE_DATE_METADATA_KEY,
    PROVIDER_VALUE_METADATA_KEY,
    RESERVE_ARCHIVED_BY_SYNC_METADATA_KEY,
    RESERVE_KEPT_SALE_DATE_METADATA_KEY,
    SALE_DISMISSED_METADATA_KEY,
    UNCONFIRMED_WITHDRAWAL_METADATA_KEY,
    Asset,
)
from app.models.asset_transaction import AssetTransaction
from app.models.asset_value import COST_SOURCE, AssetValue, is_filled, reported_values
from app.models.user import User
from app.models.workspace import Workspace
from app.core.config import get_settings
from app.providers.market_price import (
    DailyCloses,
    LatestClose,
    MarketPriceProvider,
    MarketPriceRateLimitedError,
    get_market_price_provider,
)
from app.schemas.asset import (
    ArchivedAssetCountsRead,
    AssetCreate,
    AssetUpdate,
    AssetValueCreate,
    AssetRead,
    AssetValueRead,
    MarketSymbolMatch,
    QuoteActivity,
    StalledQuoteRead,
)
from app.services.asset_purchase_lots import cumulative_by_date, plan_cost_history
from app.services.loan_schedule import add_months
from app.services.ordering import place_in_order
from app.services import asset_split_detection, stalled_quote
from app.services.asset_group_service import ensure_group_in_workspace
from app.services.fx_rate_service import (
    DatedRateBook,
    _code,
    _resolve_rate,
    convert,
    convert_or_none,
    has_rate,
    stamp_primary_amount,
)
from app.services.workspace_status_service import hold_active, in_active_workspace

logger = logging.getLogger(__name__)

ValueRecord = tuple[date, Decimal, Optional[Decimal]]  # (date, amount, price_per_share)

# Values filled in from a market symbol's closes (ADR 0080) or a fixed-income
# holding's rate (ADR 0113). Each is a price observation: wherever a holding
# is valued from its ledger, its day is worth the shares the replay holds ×
# that price (after tax, `filled_net_price`, where a view shows what could be
# withdrawn), and its stored amount is only what it was worth when filled in.
# It never changes how other values are read, with two exceptions: the sync's
# placeholder (`_is_placeholder`), and in Performance the values stored without
# their gross (`_carry_held_back`). `is_filled()` and `reported_values()` live
# with the model, so every reader of AssetValue can filter on them.


def reported_dates(rows: Iterable[Any], *, date_at: int, source_at: int, key_at: Optional[int] = None) -> set:
    """The (key, date) or date of every reported value among ``rows``.

    A day has one meaning: a value someone reported on it supersedes a price
    filled in for it, however the two were written. Readers drop a
    filled-in row on any of these days.
    """
    return {
        (row[key_at], row[date_at]) if key_at is not None else row[date_at]
        for row in rows
        if not is_filled(row[source_at])
    }


def filled_net_price(price: Optional[Decimal], amount: Any, gross_amount: Any) -> Optional[Decimal]:
    """A filled-in price as the views of what could be withdrawn read it.

    A filled-in price is before tax: a market close (ADR 0080) is its own net
    value, but a fixed-income unit grown at its rate (ADR 0113) is not, since
    the bank holds back income tax on the gain. Its row keeps the share that
    stays after tax as ``amount`` ÷ ``gross_amount`` (1 for a close). The
    share is per unit, so it holds whatever the ledger says was held. The
    gross views (Performance) read the price as it is.
    """
    if price is None or not gross_amount or amount == gross_amount:
        return price
    return Decimal(str(price)) * Decimal(str(amount)) / Decimal(str(gross_amount))


TxRecord = tuple[date, str, Decimal, Optional[Decimal]]  # (date, kind, quantity, price_per_share)
GrossValueRecord = tuple[date, Decimal, Optional[Decimal]]  # (date, net, gross)
SplitRecord = tuple[date, int, int, bool]  # (date, old_units, new_units, legacy_precision)
# (date, kind, quantity, old_units, new_units, legacy_precision)
LedgerRecord = tuple[date, str, Any, Any, Any, bool]


# The order holdings list in. Asset.position counts from 1 within a wallet, and
# 0 means nobody placed the holding yet: those list after the placed ones, by
# name, so a new or moved holding lands at the end of an order someone set,
# whichever path created it.
_LIST_ORDER = (Asset.position == 0, Asset.position, Asset.name, Asset.id)


def _next_due_date(last_date: date, frequency: str) -> date:
    """Calculate the next due date based on frequency."""
    if frequency == "daily":
        return last_date + timedelta(days=1)
    elif frequency == "weekly":
        return last_date + timedelta(weeks=1)
    elif frequency == "monthly":
        month = last_date.month + 1
        year = last_date.year
        if month > 12:
            month = 1
            year += 1
        day = min(last_date.day, 28)
        return date(year, month, day)
    elif frequency == "yearly":
        day = min(last_date.day, 28) if last_date.month == 2 else last_date.day
        return date(last_date.year + 1, last_date.month, day)
    return last_date + timedelta(days=1)


def _compute_current_value(asset: Asset, latest_value: Optional[AssetValue]) -> Optional[float]:
    """Compute the current value of an asset from its latest AssetValue.
    Falls back to purchase_price if no value entries exist yet."""
    # Market-priced assets are authoritative on (units × last_price). The
    # AssetValue history exists for the chart, but the "live" number users
    # see should reflect the most recent quote even between scheduled syncs.
    if asset.valuation_method == "market_price":
        if asset.last_price is not None and asset.units is not None:
            return float(Decimal(str(asset.last_price)) * Decimal(str(asset.units)))
        if latest_value is not None:
            return float(latest_value.amount)
        return None
    if latest_value is None:
        if asset.purchase_price is not None:
            return float(asset.purchase_price)
        return None
    return float(latest_value.amount)


def _generate_growth_values(
    asset_id: uuid.UUID,
    base_amount: float,
    base_date: date,
    growth_type: str,
    growth_rate: float,
    growth_frequency: str,
    growth_start_date: Optional[date],
) -> list[AssetValue]:
    """Generate all AssetValue rows from base_date to today using the growth rule.
    When growth_start_date is set, growth iteration begins from that date — not
    from base_date — so the asset accrues no growth for the gap between
    purchase and the configured growth start.

    Raises `MoneyOutOfRange` when the rule compounds past what the column
    holds: the rates are the user's, and a series that cannot be stored is
    refused (a 422) instead of half-written and failing at flush (issue #642)."""
    today = app_today()
    if growth_start_date and today < growth_start_date:
        return []

    values: list[AssetValue] = []
    current_amount = base_amount
    # Match the frontend preview: `growth_start_date or base_date`. Otherwise
    # backfill applied growth periods between purchase_date and
    # growth_start_date that the form said wouldn't accrue, leaving the
    # list-page total exactly N growth periods higher than the edit
    # dialog's calculated value.
    current_date = growth_start_date if growth_start_date else base_date

    while True:
        next_due = _next_due_date(current_date, growth_frequency)
        if next_due > today:
            break
        if growth_type == "percentage":
            current_amount = current_amount * (1 + growth_rate / 100)
        elif growth_type == "absolute":
            current_amount = current_amount + growth_rate
        else:
            break
        values.append(AssetValue(
            asset_id=asset_id,
            amount=bounded_asset_value(Decimal(str(round(current_amount, 6)))),
            date=next_due,
            source="rule",
        ))
        current_date = next_due
        if len(values) >= 10000:
            break

    return values


def regenerated_growth_values(
    asset_id: uuid.UUID,
    *,
    purchase_price: Optional[Decimal],
    purchase_date: Optional[date],
    growth_type: Optional[str],
    growth_rate: Optional[Decimal],
    growth_frequency: Optional[str],
    growth_start_date: Optional[date],
) -> list[AssetValue]:
    """The rule rows ``regenerate_growth`` writes for a holding with these fields."""
    if not (purchase_price and growth_type and growth_rate and growth_frequency):
        return []
    return _generate_growth_values(
        asset_id=asset_id,
        base_amount=float(purchase_price),
        base_date=purchase_date or growth_start_date or app_today(),
        growth_type=growth_type,
        growth_rate=float(growth_rate),
        growth_frequency=growth_frequency,
        growth_start_date=growth_start_date,
    )


def _provider_value_date(
    asset: Asset, latest_value: Optional[AssetValue]
) -> Optional[date]:
    """The date the sync provider says the value on screen refers to, if any.

    Only while the displayed figure is the provider's own. A manual valuation
    dated after the last sync replaces it, and once a quote is cached a
    market-priced asset shows units times that quote; warning about the
    connection in either case would point at a number the user isn't looking
    at. The quote condition mirrors `_compute_current_value`, so a holding
    waiting for its first quote keeps the date of the amount actually shown.
    """
    if (
        asset.valuation_method == "market_price"
        and asset.last_price is not None
        and asset.units is not None
    ):
        return None
    if latest_value is None or latest_value.source != "sync":
        return None
    raw = (asset.external_metadata or {}).get(PROVIDER_VALUE_DATE_METADATA_KEY)
    if not isinstance(raw, str):
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def _stalled_quote_read(asset: Asset) -> Optional[StalledQuoteRead]:
    held = stalled_quote.in_use(asset)
    if held is None or held.broker is None or is_sold(asset):
        return None
    return StalledQuoteRead(price=float(held.quote), since=held.since, value_date=held.broker.on)


def provider_units(asset: Asset) -> Decimal:
    """The units a synced holding's provider reports, zero for none.

    Not always the ones on the holding: where the provider reports none, the
    ledger of an import fills those. One no sync or import wrote since the
    reported units are kept has only its row to go by.
    """
    return Decimal(str(
        (asset.external_metadata or {}).get(PROVIDER_UNITS_METADATA_KEY, asset.units) or 0
    ))


#: Ledger sources whose rows the user owns; any other is a bank connection's.
USER_TRADE_SOURCES = frozenset({"manual", "import"})


async def _assets_with_provider_trades(
    session: AsyncSession, asset_ids: list[uuid.UUID]
) -> set[uuid.UUID]:
    """The assets whose ledger holds a trade a bank connection reported."""
    if not asset_ids:
        return set()
    found = await session.scalars(
        select(AssetTransaction.asset_id)
        .where(
            AssetTransaction.asset_id.in_(asset_ids),
            AssetTransaction.source.notin_(USER_TRADE_SOURCES),
        )
        .distinct()
    )
    return set(found)


def withdrawal_unconfirmed(asset: Asset) -> bool:
    """Whether the provider reported this holding withdrawn with no proof of a sale."""
    return bool((asset.external_metadata or {}).get(UNCONFIRMED_WITHDRAWAL_METADATA_KEY))


def _sale_told_by_person(asset: Asset, *, is_ledger: bool) -> bool:
    """Whether a synced holding's sale date came from the person.

    Not from the sync, which leaves its own mark, nor from the ledger, which
    leaves no units or cost in a position it sold out. Typed orders that cancel
    out can leave a held position with no cost (ADR 0101), so a confirmed
    withdrawal is told by its mark.
    """
    if asset.connection_id is None or asset.sell_date is None:
        return False
    if (asset.external_metadata or {}).get(
        PROVIDER_SELL_DATE_METADATA_KEY
    ) == asset.sell_date.isoformat():
        return False
    return not is_ledger or bool(
        asset.units and (asset.purchase_price is not None or withdrawal_unconfirmed(asset))
    )


def _asset_to_read(
    asset: Asset,
    latest_value: Optional[AssetValue],
    value_count: int,
    transaction_count: int = 0,
    has_provider_trades: bool = False,
) -> AssetRead:
    """Convert an Asset model + computed fields to AssetRead schema."""
    current_value = _compute_current_value(asset, latest_value)
    gain_loss = None
    if current_value is not None and asset.purchase_price is not None:
        gain_loss = current_value - float(asset.purchase_price)

    # For ledger-backed holdings `purchase_price` caches the cost basis of the
    # held units, so it doubles as `total_invested`. `average_price != None`
    # is the signal that the holding is driven by the transactions ledger.
    is_ledger = asset.average_price is not None
    total_invested = (
        float(asset.purchase_price)
        if is_ledger and asset.purchase_price is not None
        else None
    )

    return AssetRead(
        id=asset.id,
        user_id=asset.user_id,
        name=asset.name,
        display_name=asset.display_name,
        type=asset.type,
        currency=asset.currency,
        units=float(asset.units) if asset.units is not None else None,
        valuation_method=asset.valuation_method,
        purchase_date=asset.purchase_date,
        purchase_price=float(asset.purchase_price) if asset.purchase_price is not None else None,
        sell_date=asset.sell_date,
        sell_price=float(asset.sell_price) if asset.sell_price is not None else None,
        is_sold=is_sold(asset),
        growth_type=asset.growth_type,
        growth_rate=float(asset.growth_rate) if asset.growth_rate is not None else None,
        growth_frequency=asset.growth_frequency,
        growth_start_date=asset.growth_start_date,
        is_archived=asset.is_archived,
        position=asset.position,
        current_value=current_value,
        gain_loss=gain_loss,
        value_count=value_count,
        source=asset.source,
        external_id=asset.external_id,
        connection_id=asset.connection_id,
        isin=asset.isin,
        maturity_date=asset.maturity_date,
        group_id=asset.group_id,
        asset_class_id=asset.asset_class_id,
        asset_class_source=asset.asset_class_source,
        ticker=asset.ticker,
        ticker_exchange=asset.ticker_exchange,
        last_price=float(asset.last_price) if asset.last_price is not None else None,
        last_price_at=asset.last_price_at,
        logo_url=asset.logo_url,
        provider_value_date=_provider_value_date(asset, latest_value),
        stalled_quote=_stalled_quote_read(asset),
        unconfirmed_withdrawal=(
            withdrawal_unconfirmed(asset) and asset.sell_date is None and not asset.is_archived
        ),
        sale_can_be_undone=not asset.is_archived
        and _sale_told_by_person(asset, is_ledger=is_ledger or transaction_count > 0),
        average_price=float(asset.average_price) if asset.average_price is not None else None,
        total_invested=total_invested,
        realized_gain=float(asset.realized_gain) if asset.realized_gain is not None else None,
        transaction_count=transaction_count,
        has_provider_trades=has_provider_trades,
        has_provider_units=asset.connection_id is not None and provider_units(asset) > 0,
    )


async def _get_latest_value(session: AsyncSession, asset_id: uuid.UUID) -> Optional[AssetValue]:
    """Get the AssetValue an asset is worth today.

    A valuation dated after today has not happened yet, so it is left out,
    as the dashboard, net worth and goals leave it out (#646).
    """
    return await _get_value_as_of(session, asset_id, app_today())


async def _get_value_as_of(
    session: AsyncSession, asset_id: uuid.UUID, as_of_date: date
) -> Optional[AssetValue]:
    """Get the most recent AssetValue for an asset on or before as_of_date."""
    result = await session.execute(
        select(AssetValue)
        # What the holding was reported worth: a filled-in price is no
        # report, and only a ledger can value it.
        .where(AssetValue.asset_id == asset_id, AssetValue.date <= as_of_date, reported_values())
        .order_by(desc(AssetValue.date), desc(AssetValue.id))
        .limit(1)
    )
    return result.scalar_one_or_none()


LEGACY_UNIT_STEP = Decimal("0.000001")
_UNIT_STEP = Decimal(1).scaleb(-ASSET_QUANTITY_DECIMALS)


def split_units(
    quantity: Decimal, old_units: int, new_units: int, *, legacy_precision: bool = False,
) -> Decimal:
    """Units held after an `old_units` → `new_units` split of `quantity`.

    Rounded down to the ledger's quantity scale so a sell can close the
    position after a ratio that doesn't divide evenly (10 units through a
    3 → 1 reverse split are 3.33333333). Existing splits keep six decimals.
    """
    step = LEGACY_UNIT_STEP if legacy_precision else _UNIT_STEP
    return (quantity * new_units / old_units).quantize(step, rounding=ROUND_DOWN)


def is_historical_seed(
    asset: Asset, point_date: date, is_first_point: bool, has_later_points: bool
) -> bool:
    """Whether a synced holding's stored value is the sync's purchase-date
    placeholder rather than a provider valuation.

    Connected holdings get a one-time value at ``purchase_date`` from
    ``purchase_price`` so charts have a starting point. Pluggy reports the
    cost of the units still held there, which changes after a partial
    redemption, so the placeholder is recognised by being the first stored
    point, dated on the purchase date, not by its amount. Only used for
    holdings with a trade ledger, which values that period exactly instead.
    Only a connection writes that placeholder, so the check is the
    connection: an asset created in the app (any market-priced source,
    including Tesouro Direto) keeps its real purchase-day quote even when
    the purchase happened the same day at a different entered cost.
    """
    if (
        asset.connection_id is None
        and asset.valuation_method == "market_price"
        and asset.purchase_date == point_date
    ):
        return False
    return (
        asset.source != "manual"
        and is_first_point
        and has_later_points
        and asset.purchase_date == point_date
    )


def _is_placeholder(
    asset: Asset, day: date, price: Optional[Decimal], source: str, own_days: Sequence[date]
) -> bool:
    """Whether a value among filled-in days is the sync's placeholder.

    ``own_days`` are those of the holding's own values, in date order. A value
    someone entered for that day is not one, nor is a balance the provider
    reported on it, which has its unit price.
    """
    return (
        source == "sync"
        and price is None
        and is_historical_seed(asset, day, day == own_days[0], len(own_days) > 1)
    )


def build_synced_ledger_series(
    snapshots: list[tuple[date, float]],
    txs: Sequence[TxRecord],
    prices: Sequence[tuple[date, Decimal]] = (),
    splits: Sequence[SplitRecord] = (),
) -> list[tuple[date, float]]:
    """Value a synced holding from its trades until the provider reports it.

    ``snapshots`` are the provider's own valuations (placeholders removed).
    Before the first one, the holding is the ledger replayed like a market-priced
    one (`build_market_value_series`): shares held each day, splits included, ×
    the price from ``prices`` (values filled in)
    once one is known, else the price of the latest trade, so each buy and sell
    shows up on its own date at what was actually paid or received. From the
    first snapshot on, the provider's valuation is authoritative. Trades on the
    same day replay in the order given, so pass them in the order they were
    recorded.
    """
    first_snapshot = snapshots[0][0] if snapshots else None

    def before(day: date) -> bool:
        return first_snapshot is None or day < first_snapshot

    observed: list[ValueRecord] = [(d, Decimal(0), p) for d, p in prices if before(d)]
    replayed = build_market_value_series(
        observed,
        [tx for tx in txs if before(tx[0])],
        [split for split in splits if before(split[0])],
        has_ledger=True,
        keep_stored_amounts=True,
        price_only_dates={d for d, _, _ in observed},
    )
    return replayed + snapshots


def _normalize_symbol_text(value: Optional[str]) -> str:
    """Case- and punctuation-insensitive form used to compare a query to a row."""
    return "".join(ch for ch in (value or "").casefold() if ch.isalnum())


def _quote_currency(symbol: str) -> Optional[str]:
    """The quote currency of a pair symbol (`CRO-EUR` → `EUR`), else None."""
    base, sep, quote = (symbol or "").partition("-")
    if not sep or not base or not quote:
        return None
    return quote.upper()


def _is_crypto_match(match: MarketSymbolMatch) -> bool:
    quote_type = (match.quote_type or "").upper()
    exchange = (match.exchange or "").upper()
    return quote_type == "CRYPTOCURRENCY" or exchange in {"CCC", "CCY"}


def _match_score(match: MarketSymbolMatch, query_norm: str) -> int:
    """How exactly a result answers the query; lower is a closer match."""
    symbol = match.symbol or ""
    if _normalize_symbol_text(symbol) == query_norm:
        return 0
    base, sep, quote = symbol.partition("-")
    # A pair is named by its base: "BTC-USD" is how Yahoo lists "BTC".
    if sep and quote and _normalize_symbol_text(base) == query_norm:
        return 0
    if _normalize_symbol_text(base) == query_norm:
        return 1
    name_norm = _normalize_symbol_text(match.name)
    if name_norm == query_norm:
        return 2
    if name_norm.startswith(query_norm):
        return 3
    return 4


def rank_symbol_matches(
    matches: Sequence[MarketSymbolMatch],
    query: str,
    preferred_currency: Optional[str] = None,
) -> list[MarketSymbolMatch]:
    """Order ticker suggestions so the one the user most likely means comes first.

    Yahoo answers a coin name with one row per currency pair (`CRO-EUR`,
    `CRO-USD`, ...) and with unrelated assets whose names merely resemble the
    query, in no useful order (issue #621). Nothing is filtered out — the
    user still picks — but the rows are ranked: an exact symbol or name beats
    a similar one, and when the query names a cryptocurrency its pairs move
    ahead of the rest, the pair quoted in `preferred_currency` first and
    USD after it. Ties keep the provider's own order.
    """
    query_norm = _normalize_symbol_text(query)
    if not query_norm or len(matches) < 2:
        return list(matches)

    preferred = (preferred_currency or "").strip().upper()
    scored = [(match, _match_score(match, query_norm)) for match in matches]
    # Only push crypto ahead when the query actually names one: a bare "gold"
    # should not rank a gold-backed token above the gold ETFs.
    crypto_first = any(score <= 3 and _is_crypto_match(match) for match, score in scored)

    def sort_key(entry: tuple[MarketSymbolMatch, int]) -> tuple[int, int, int]:
        match, score = entry
        if crypto_first and _is_crypto_match(match):
            quote = _quote_currency(match.symbol)
            currency_rank = 0 if quote == preferred else 1 if quote == "USD" else 2
            return (score, 0, currency_rank)
        # The query names no coin (or this row is not one): at the same score a
        # non-crypto instrument goes first, so "gold" keeps the gold ETFs above
        # a gold-backed token. No symbol in the key: equal rows keep the
        # provider's own order (sorted() is stable).
        return (score, 1, int(_is_crypto_match(match)))

    return [match for match, _ in sorted(scored, key=sort_key)]


def build_market_value_series(
    value_rows: Sequence[ValueRecord],
    txs: Sequence[TxRecord],
    splits: Sequence[SplitRecord] = (),
    has_ledger: bool = False,
    keep_stored_amounts: bool = False,
    price_only_dates: Collection[date] = frozenset(),
) -> list[tuple[date, float]]:
    """Rebuild a market-priced holding's value series from the ledger.

    value(date) = quantity_held_on(date) × price(date), where quantity is the
    cumulative buys − sells up to that date (from the ledger) and price is the
    most recent stored per-share price. This keeps the chart consistent with the
    ledger even when past trades are entered after the fact. Falls back to the
    trade's own price on dates that predate any recorded market price (backdated
    trades entered before price tracking began), and to the baked amount when
    neither a price nor a later market price exists.

    Splits are replayed with the trades: each one scales the quantity on its
    date, before that day's trades, and gets a point of its own. Stored prices
    are never adjusted for a split (see `AssetValue.price`), so a price carried
    forward from before one is converted to the units after it; otherwise the
    old per-unit price would be multiplied by the new quantity.

    A point is emitted at every stored-value date *and* every trade date, so a
    quantity change shows up on the chart at the date it happened. Without the
    trade-date points, a holding whose stored prices only start recently (the
    common case — prices are recorded daily from when the holding was added)
    collapses every backdated trade onto a single early anchor and renders one
    long straight interpolation across the gap. `value_rows` must be sorted by
    date.

    A holding with no ledger at all (e.g. a pre-ledger "no cost" position that
    still has a stored quantity) keeps its baked amounts — replaying an empty
    ledger would wrongly zero it out. `has_ledger` says the holding has trades
    outside `txs` (the caller cut the ledger at a date): it is then valued by
    the replay like any other range, so a date reads the same wherever the
    range ends.

    `keep_stored_amounts` is for a holding a provider syncs: a stored point
    keeps the amount the provider reported on its date (which may differ from
    its unit price × units, e.g. a net balance against a quote), so the chart
    agrees with the holding's current value; only the trade dates in between
    are replayed. Its price still carries forward to those dates. After a
    filled-in one, a purchase counts at what was paid (Performance does that
    itself for a holding priced from its ticker).

    `price_only_dates` are stored points that only observe a price (values
    filled in): they are valued from the replay like a
    trade date, never from their stored amount, and only while shares are
    held, since a filled-in day says nothing about a day nothing was held.
    """
    if not txs and not has_ledger:
        return [(d, float(amount)) for d, amount, _ in value_rows]

    # Net quantity change per trade date, plus a representative per-share price
    # (the day's last trade) used to value points that predate any market price.
    tx_delta: dict[date, Decimal] = {}
    tx_price: dict[date, Decimal] = {}
    bought: dict[date, tuple[Decimal, Decimal]] = {}  # units, and what was paid for them
    for d, kind, q, p in sorted(txs, key=lambda t: t[0]):
        tx_delta[d] = tx_delta.get(d, Decimal("0")) + (q if kind == "buy" else -q)
        if p is not None:
            tx_price[d] = p
            if kind == "buy" and q > 0:
                units, paid = bought.get(d, (Decimal("0"), Decimal("0")))
                bought[d] = (units + q, paid + q * p)

    split_by_date: dict[date, list[tuple[int, int, bool]]] = {}
    for d, old_units, new_units, legacy in splits:
        split_by_date.setdefault(d, []).append((old_units, new_units, legacy))

    # Stored value points by date (last write wins on duplicate dates).
    value_by_date: dict[date, tuple[Decimal, Optional[Decimal]]] = {
        d: (amount, price) for d, amount, price in value_rows
    }

    out: list[tuple[date, float]] = []
    qty = Decimal("0")
    last_price: Optional[Decimal] = None  # most recent known per-share price
    seen_market = False  # has a stored market price been reached yet?
    filled_in = False  # was the last one filled in?
    for d in sorted(set(value_by_date) | set(tx_delta) | set(split_by_date)):
        for old_units, new_units, legacy in split_by_date.get(d, ()):
            # A split lands before that day's trades, as in the ledger replay.
            qty = split_units(qty, old_units, new_units, legacy_precision=legacy)
            if last_price is not None:
                # A price carried from before the split is per pre-split unit.
                last_price = last_price * old_units / new_units
        qty += tx_delta.get(d, Decimal("0"))
        held = qty if qty > 0 else Decimal("0")

        amount, price = value_by_date.get(d, (0.0, None))
        if price is not None:
            last_price = price  # a recorded market price always wins
            seen_market = True
            filled_in = d in price_only_dates
        elif filled_in and d in value_by_date:
            # The holding's own values have no unit price (a balance reported
            # as one unit), so a filled-in one ends where they begin: a later
            # trade is worth its own price, as before the fill.
            seen_market = filled_in = False
        elif not seen_market and d in tx_price:
            # Before any market price is recorded, value each trade at its own
            # price so backdated points aren't flattened onto a single anchor.
            # Once market prices begin they take over and carry forward.
            last_price = tx_price[d]

        if d in price_only_dates and d not in tx_delta:
            if price is not None and held > 0:
                out.append((d, float(price * held)))
        elif d in value_by_date and (price is None or (keep_stored_amounts and d not in price_only_dates)):
            # A stored point with no per-share price, or the provider's own figure.
            out.append((d, float(amount)))
        elif last_price is not None:
            value = last_price * held
            if keep_stored_amounts and filled_in and price is None and d in bought:
                # The last price was filled in for an earlier day, and this one
                # has none: what is put in now, and still held, counts at what
                # was paid.
                units, paid = bought[d]
                value += min(held / units, Decimal("1")) * (paid - units * last_price)
            out.append((d, float(value)))
        elif d in value_by_date:
            out.append((d, float(amount)))
        # A trade day with no price known yet has no value to show.
    return out


def estimate_gross_value_series(
    records: Sequence[GrossValueRecord],
) -> list[tuple[date, float]]:
    """Fill legacy gaps between exact gross valuation anchors.

    Older synced rows only stored the withdrawable value. Once a provider gives
    us an exact gross anchor, interpolate the gross gain against the observed
    net gain within each uninterrupted holding segment. Decreases start a new
    segment so a redemption is never mistaken for taxable performance.
    Exact gross rows always win; assets with no gross data simply retain their
    existing net series.
    """
    if not records:
        return []
    if not any(gross is not None for _, _, gross in records):
        return [(point_date, float(net)) for point_date, net, _ in records]

    adjusted: list[Decimal] = [net for _, net, _ in records]
    segment_starts = [0]
    for index in range(1, len(records)):
        if records[index][1] < records[index - 1][1]:
            segment_starts.append(index)
    segment_starts.append(len(records))

    for segment_index in range(len(segment_starts) - 1):
        start = segment_starts[segment_index]
        stop = segment_starts[segment_index + 1]
        anchors = [
            (index, gross)
            for index, (_, _, gross) in enumerate(records[start:stop], start=start)
            if gross is not None
        ]
        if not anchors:
            continue
        if anchors[0][0] != start:
            anchors.insert(0, (start, records[start][1]))

        for (left_index, left_gross), (right_index, right_gross) in zip(anchors, anchors[1:]):
            left_net = records[left_index][1]
            right_net = records[right_index][1]
            net_change = right_net - left_net
            for index in range(left_index, right_index + 1):
                exact_gross = records[index][2]
                if exact_gross is not None:
                    adjusted[index] = exact_gross
                elif net_change != 0:
                    net_progress = (records[index][1] - left_net) / net_change
                    adjusted[index] = left_gross + net_progress * (right_gross - left_gross)
                else:
                    adjusted[index] = left_gross

        last_anchor_index, last_anchor_gross = anchors[-1]
        last_anchor_net = records[last_anchor_index][1]
        for index in range(last_anchor_index, stop):
            exact_gross = records[index][2]
            adjusted[index] = (
                exact_gross
                if exact_gross is not None
                else last_anchor_gross + records[index][1] - last_anchor_net
            )

    return [
        (point_date, float(adjusted[index])) for index, (point_date, _, _) in enumerate(records)
    ]

def _replays_provider_ledger(asset: Asset) -> bool:
    """A synced holding whose chart may come from its provider's trades."""
    return asset.valuation_method != "market_price" and asset.connection_id is not None and bool(asset.source)


def _same_units(a: Decimal, b: Decimal, largest_lot: Decimal) -> bool:
    """Whether two unit counts agree within the import's tolerance
    (connection_service._reconciled_trades): one millionth of the largest lot,
    at least 0.0001."""
    return abs(a - b) <= max(Decimal("0.0001"), largest_lot * Decimal("0.000001"))


def _ledger_units(ledger: Sequence[LedgerRecord], on: Optional[date] = None) -> Decimal:
    """Units the ledger, replayed, holds at the end of ``on`` (of all of it when left out)."""
    held = Decimal("0")
    # A split lands before that day's trades, as in build_market_value_series.
    for d, kind, qty, old_units, new_units, legacy in sorted(ledger, key=lambda r: (r[0], r[1] != "split")):
        if on is not None and d > on:
            break
        if kind == "split":
            held = split_units(held, old_units, new_units, legacy_precision=legacy)
        else:
            held += Decimal(str(qty)) if kind == "buy" else -Decimal(str(qty))
    return held


def _carry_held_back(
    records: Sequence[GrossValueRecord], since: date, net: Decimal, held_back: Decimal
) -> Sequence[GrossValueRecord]:
    """``records`` with a gross for the values stored without one after days
    filled in from a rate (ADR 0113).

    Those days are before tax, so a value that only says what could be
    withdrawn would read as a loss beside them. ``net`` and ``held_back`` are
    what could be withdrawn on the last of them, ``since``, and what the bank
    held back then. It still holds that back on the values after it: all of
    it when money is put in, less the share a redemption takes along. What
    the first balance that says both holds back beyond that built up day by
    day, on what was held.
    """
    if held_back <= 0:
        return records
    lacking: list[tuple[date, Decimal, Decimal, Decimal]] = []
    held = a_day = Decimal(0)  # what was held, summed over the days
    for day, amount, gross in records:
        stays = min(max(amount / net, Decimal(0)), Decimal(1)) if net > 0 else Decimal(0)
        held_back, held = held_back * stays, (held + net * (day - since).days) * stays
        net, since = amount, day
        if gross is not None:
            a_day = (max(gross - amount, Decimal(0)) - held_back) / held if held > 0 else Decimal(0)
            break
        lacking.append((day, amount, held_back, held))
    return [
        (day, amount, amount + kept + a_day * days_held) for day, amount, kept, days_held in lacking
    ] + list(records[len(lacking) :])


def _ledger_adds_up(asset: Asset, ledger: Sequence[LedgerRecord]) -> bool:
    """Whether the asset's whole ledger, replayed, ends at the units it holds."""
    if not ledger or asset.units is None:
        return True
    units = Decimal(str(asset.units))
    largest = max([abs(units), *(Decimal(str(qty)) for _, kind, qty, *_ in ledger if kind != "split")])
    return _same_units(_ledger_units(ledger), units, largest)


def _ledger_valued(
    asset: Asset,
    provider_units: Optional[tuple[Decimal, Decimal, Optional[Decimal]]],
    ledger: Sequence[LedgerRecord] = (),
) -> bool:
    """Whether the asset's chart is its ledger replayed (units held each day x price).

    Market-priced holdings tracked here always are. One a bank connection
    syncs keeps the units the provider reports, so it is only while its whole
    ledger (`ledger`) adds up to them: otherwise the chart would price a
    quantity the holding no longer has, and its stored values (units x quote
    at each sync) are used instead.

    A provider-valued holding a bank connection syncs is while its provider's
    trades (`provider_units`: their buys minus sells, their largest lot and the hand trades' buys minus sells, None without any
    provider trade) add up to the units the provider reports, within the
    tolerance the import checked them with: they carry each buy and sale on its
    own date, which the stored values (one per sync) cannot. A set that stopped
    adding up (the sync kept an older ledger) falls back to the stored values,
    and trades entered by hand never count.

    A trade recorded by hand recomputes `units` from the whole ledger, so until
    the next sync puts back the provider's count they are the provider's plus
    the hand trades'. Either matches. A hand split can't be netted out
    (the hand net is None), so only the stored units count then.
    """
    if asset.valuation_method == "market_price":
        return asset.connection_id is None or _ledger_adds_up(asset, ledger)
    if not _replays_provider_ledger(asset) or provider_units is None or asset.units is None:
        return False
    units = Decimal(str(asset.units))
    net, largest_lot, by_hand = provider_units
    targets = [units] if not by_hand else [units, units - by_hand]
    largest = max(abs(units), largest_lot)
    return any(_same_units(net, target, largest) for target in targets)


def filled_prices_count(
    asset: Asset,
    provider_units: Optional[tuple[Decimal, Decimal, Optional[Decimal]]],
    ledger: Sequence[LedgerRecord],
) -> bool:
    """Whether prices filled in for the holding count (ADR 0080).

    ``ledger`` is every trade the holding is replayed from (a synced
    holding's own provider's, every one for the rest), splits included.
    They count while the holding is valued from that ledger (_ledger_valued)
    and it has a trade: only a ledger says how many shares were held on a
    filled-in day, so when that stops being true (the trades deleted, the
    connection removed, units the trades no longer explain) its filled-in
    values count nowhere, in every reader at once. Every reader asks this,
    and the fill offers a gap only when it holds.
    """
    if not any(kind != "split" for _, kind, *_ in ledger):
        return False
    return _ledger_valued(asset, provider_units, ledger)


async def filled_prices_counted(session: AsyncSession, assets: Sequence[Asset]) -> set[uuid.UUID]:
    """The holdings among ``assets`` whose filled-in prices count now."""
    if not assets:
        return set()
    rows = await session.execute(
        select(
            AssetTransaction.asset_id, AssetTransaction.date, AssetTransaction.kind, AssetTransaction.quantity,
            AssetTransaction.old_units, AssetTransaction.new_units, AssetTransaction.legacy_quantity_precision,
            AssetTransaction.source,
        )
        .where(AssetTransaction.asset_id.in_([a.id for a in assets]))
    )
    provider_rows: dict[uuid.UUID, list[tuple[str, Any, Optional[str]]]] = {}
    ledgers: dict[uuid.UUID, list[LedgerRecord]] = {}
    by_id = {a.id: a for a in assets}
    for aid, d, kind, qty, old_units, new_units, legacy, source in rows.all():
        provider_rows.setdefault(aid, []).append((kind, qty, source))
        owner = by_id[aid]
        if not _replays_provider_ledger(owner) or source == owner.source:
            ledgers.setdefault(aid, []).append((d, kind, qty, old_units, new_units, bool(legacy)))
    return {
        asset.id
        for asset in assets
        if filled_prices_count(asset, _provider_units(asset, provider_rows.get(asset.id, [])), ledgers.get(asset.id, []))
    }


def _provider_units(asset: Asset, rows) -> Optional[tuple[Decimal, Decimal, Optional[Decimal]]]:
    """Of `rows` of (kind, quantity, source): the asset's own provider's buys minus sells and its largest lot, and
    the other rows' buys minus sells (None when one of them is a split, which a net can't express)."""
    mine = [
        (kind, Decimal(str(qty))) for kind, qty, source in rows if source == asset.source and kind in ("buy", "sell")
    ]
    if not mine:
        return None
    net = sum((q if k == "buy" else -q for k, q in mine), Decimal(0))
    others = [(kind, Decimal(str(qty or 0))) for kind, qty, source in rows if source != asset.source]
    by_hand: Optional[Decimal] = sum((q if k == "buy" else -q for k, q in others if k in ("buy", "sell")), Decimal(0))
    if any(k == "split" for k, _ in others):
        by_hand = None
    return net, max(q for _, q in mine), by_hand


async def _load_asset_native_values(
    session: AsyncSession,
    assets: list[Asset],
    up_to_date: Optional[date] = None,
    *,
    use_gross: bool = False,
) -> dict[str, list[tuple[date, float]]]:
    """Bulk-load each asset's value series (native currency).

    Returns {aid: [(date, value), ...]} sorted ascending. Market-priced holdings
    are rebuilt as ledger_quantity(date) × price(date) so backdated trades
    reshape the whole history; other assets use the stored amount. When
    purchase_price/purchase_date are set and predate the first value, that point
    is prepended as the earliest anchor.
    """
    if not assets:
        return {}

    asset_ids = [a.id for a in assets]
    q = (
        select(
            AssetValue.asset_id,
            AssetValue.date,
            AssetValue.amount,
            AssetValue.price,
            AssetValue.gross_amount,
            AssetValue.source,
        )
        .where(AssetValue.asset_id.in_(asset_ids))
        .order_by(AssetValue.asset_id, AssetValue.date, AssetValue.id)
    )

    # The cutoff is applied here rather than in the query: whether the first
    # stored value is the sync's purchase-date placeholder depends on the
    # whole history, so an as-of load must classify it like the full load.
    rows = (await session.execute(q)).all()
    raw: dict[str, list[ValueRecord]] = {str(a.id): [] for a in assets}
    gross_raw: dict[str, list[GrossValueRecord]] = {str(a.id): [] for a in assets}
    # Filled-in values (market history or a rate): prices, kept apart wherever
    # the ledger values the holding, and never counted when the placeholder is
    # recognized as the first of the holding's own values.
    market_prices: dict[str, list[tuple[date, Decimal]]] = {str(a.id): [] for a in assets}
    filled_dates: dict[str, set[date]] = {str(a.id): set() for a in assets}
    # What each of those prices leaves after tax, and the holding's own values
    # past the cutoff: `_carry_held_back` reads both.
    net_prices: dict[str, dict[date, Decimal]] = {str(a.id): {} for a in assets}
    past_cutoff: dict[str, list[GrossValueRecord]] = {str(a.id): [] for a in assets}
    value_counts: dict[str, int] = {}
    # The sync's values without a unit price, among them its placeholder.
    unpriced: dict[str, list[ValueRecord]] = {str(a.id): [] for a in assets}
    reported_on = reported_dates(rows, date_at=1, source_at=5, key_at=0)
    for aid, d, amt, price, gross_amount, source in rows:
        filled = is_filled(source)
        if filled and (aid, d) in reported_on:
            continue
        if not filled:
            value_counts[str(aid)] = value_counts.get(str(aid), 0) + 1
        if up_to_date is not None and d > up_to_date:
            if not filled:
                past_cutoff[str(aid)].append((d, amt, gross_amount))
            continue
        net_price = filled_net_price(price, amt, gross_amount) if filled else price
        if not use_gross:
            price = net_price
        row = (d, amt, price)
        raw[str(aid)].append(row)
        if source == "sync" and price is None:
            unpriced[str(aid)].append(row)
        if filled:
            if price is not None and net_price is not None:
                market_prices[str(aid)].append((d, Decimal(str(price))))
                net_prices[str(aid)][d] = Decimal(str(net_price))
            filled_dates[str(aid)].add(d)
        else:
            gross_raw[str(aid)].append((d, amt, gross_amount))

    # Bulk-load the ledger (one query): market-priced holdings are valued
    # from it, synced holdings use it before their first provider snapshot.
    txs_by_aid: dict[str, list[TxRecord]] = {}
    splits_by_aid: dict[str, list[SplitRecord]] = {}
    # Holdings with any trade, before the cutoff: whether a holding has a
    # ledger must not depend on where the range ends.
    ledger_ids: set[str] = set()
    by_id = {str(a.id): a for a in assets}
    provider_rows: dict[str, list[tuple[str, Any, Optional[str]]]] = {}
    # The whole ledger each holding is replayed from, before the cutoff.
    ledgers: dict[str, list[LedgerRecord]] = {}
    if asset_ids:
        tq = select(
            AssetTransaction.asset_id, AssetTransaction.date,
            AssetTransaction.kind, AssetTransaction.quantity, AssetTransaction.price,
            AssetTransaction.old_units, AssetTransaction.new_units,
            AssetTransaction.legacy_quantity_precision, AssetTransaction.source,
        ).where(AssetTransaction.asset_id.in_(asset_ids))
        # Same-day trades replay in the order they were recorded (a buy then a
        # sell is not a sell then a buy), so the ledger order must be fixed.
        tq = tq.order_by(AssetTransaction.date, AssetTransaction.created_at, AssetTransaction.id)
        for aid, d, kind, qty, price, old_units, new_units, legacy, source in (await session.execute(tq)).all():
            owner = by_id[str(aid)]
            if _replays_provider_ledger(owner):
                # Every row decides whether the provider's trades add up (hand trades
                # are netted out there); a synced holding replays only its provider's.
                provider_rows.setdefault(str(aid), []).append((kind, qty, source))
                if source != owner.source:
                    continue
            ledgers.setdefault(str(aid), []).append((d, kind, qty, old_units, new_units, legacy))
            if kind != "split":
                ledger_ids.add(str(aid))
            if up_to_date is not None and d > up_to_date:
                continue
            if kind == "split":
                # A split has no quantity or price of its own; replaying it as a
                # "sell of 0" would leave the units unchanged.
                splits_by_aid.setdefault(str(aid), []).append((d, old_units, new_units, legacy))
                continue
            txs_by_aid.setdefault(str(aid), []).append(
                (d, kind, Decimal(str(qty)), Decimal(str(price)) if price is not None else None)
            )

    values_map: dict[str, list[tuple[date, float]]] = {}
    synced_ledger_ids: set[str] = set()
    for asset in assets:
        aid = str(asset.id)
        # Outside performance (`use_gross`), a holding a connection syncs is
        # drawn from its ledger while the trades add up to the units it holds,
        # else from its stored values. Performance replays a market-priced
        # holding's trades, and values any other from its (gross) snapshots,
        # with the ledger only before the first one.
        market_priced = asset.valuation_method == "market_price"
        by_connection = not use_gross and (
            _replays_provider_ledger(asset) or (market_priced and asset.connection_id is not None)
        )
        provider_units = _provider_units(asset, provider_rows.get(aid, []))
        if not filled_prices_count(asset, provider_units, ledgers.get(aid, [])):
            # Not valued from its ledger now: a price filled in for a day says
            # nothing about how much was held then.
            raw[aid] = [row for row in raw[aid] if row[0] not in filled_dates[aid]]
            market_prices[aid] = []
        if (market_priced and not by_connection) or (
            by_connection and _ledger_valued(asset, provider_units, ledgers.get(aid, []))
        ):
            market_rows = raw[aid]
            if asset.source != "manual" and txs_by_aid.get(aid):
                # A connected market-priced holding also receives Pluggy's
                # purchase-date placeholder. It is a cost seed, not an observed
                # valuation; counting it beside the full trade ledger creates a
                # fake jump on the first day of performance history. It is the
                # first of the holding's own values: days filled in don't count.
                own = [row for row in market_rows if row[0] not in filled_dates[aid]]
                if own and is_historical_seed(asset, own[0][0], True, value_counts.get(aid, 0) > 1):
                    seed: Optional[ValueRecord] = own[0]
                    if market_rows[0] is not own[0]:
                        # After such days, it is told from a value someone entered or
                        # the provider priced that day, as in `_is_placeholder`.
                        seed = next((row for row in unpriced[aid] if row[0] == own[0][0]), None)
                    market_rows = [row for row in market_rows if row is not seed]
            values_map[aid] = build_market_value_series(
                market_rows, txs_by_aid.get(aid, []), splits_by_aid.get(aid, []),
                has_ledger=aid in ledger_ids,
                keep_stored_amounts=_replays_provider_ledger(asset),
                price_only_dates={d for d, _ in market_prices[aid]},
            )
            continue
        gross_rows = gross_raw[aid]
        if asset.source != "manual" and txs_by_aid.get(aid) and not by_connection:
            synced_ledger_ids.add(aid)
            # Rows are date-ordered, so the kept rows are a prefix of the
            # full history and share its indexes.
            gross_rows = [
                row
                for index, row in enumerate(gross_rows)
                if not is_historical_seed(asset, row[0], index == 0, index < value_counts.get(aid, 0) - 1)
            ]
        if use_gross:
            led_in = [row for row in market_prices[aid] if gross_rows and row[0] < gross_rows[0][0]]
            if led_in:
                day, price = led_in[-1]
                units, net = _ledger_units(ledgers[aid], day), net_prices[aid][day]
                whole = [*gross_rows, *past_cutoff[aid]]
                gross_rows = _carry_held_back(whole, day, units * net, units * (price - net))[: len(gross_rows)]
            series = estimate_gross_value_series(gross_rows)
        else:
            series = [(d, float(amt)) for d, amt, _ in gross_rows]
        if aid in synced_ledger_ids:
            series = build_synced_ledger_series(
                series, txs_by_aid[aid], market_prices[aid], splits_by_aid.get(aid, [])
            )
        values_map[aid] = series

    for asset in assets:
        aid = str(asset.id)
        if aid in synced_ledger_ids:
            continue  # the ledger already supplies the opening value
        vals = values_map[aid]
        if asset.purchase_price is not None and asset.purchase_date is not None:
            if not vals or asset.purchase_date < vals[0][0]:
                vals.insert(0, (asset.purchase_date, float(asset.purchase_price)))
    return values_map


def _fill_forward_at(
    asset: Asset,
    sorted_vals: list[tuple[date, float]],
    as_of: date,
) -> Optional[float]:
    """Return the fill-forwarded native value of asset at as_of, or None.

    Scans sorted_vals for the latest entry on or before as_of. Falls back
    to purchase_price when purchase_date is None (asset predates any known
    date) and no value history is available for the requested date.
    """
    # Binary search: a daily report reads every holding once per day, and a
    # scan of a long series each time added up to seconds (issue #866).
    i = bisect_right(sorted_vals, as_of, key=itemgetter(0))
    result = sorted_vals[i - 1][1] if i else None
    if result is None and asset.purchase_price is not None and asset.purchase_date is None:
        result = float(asset.purchase_price)
    return result


async def _get_value_count(session: AsyncSession, asset_id: uuid.UUID) -> int:
    """Get the number of AssetValue entries for an asset."""
    result = await session.scalar(
        select(func.count()).select_from(AssetValue).where(AssetValue.asset_id == asset_id)
    )
    return result or 0


async def _get_transaction_counts(
    session: AsyncSession, workspace_id: uuid.UUID
) -> dict[uuid.UUID, int]:
    """Number of ledger transactions per asset in a workspace (one query)."""
    result = await session.execute(
        select(AssetTransaction.asset_id, func.count())
        .where(AssetTransaction.workspace_id == workspace_id)
        .group_by(AssetTransaction.asset_id)
    )
    return {row[0]: row[1] for row in result.all()}


async def get_assets(
    session: AsyncSession, workspace_id: uuid.UUID, include_archived: bool = False
) -> list[AssetRead]:
    """List all assets in a workspace with computed current_value."""
    query = select(Asset).where(Asset.workspace_id == workspace_id)
    if not include_archived:
        query = query.where(Asset.is_archived == False)
    query = query.order_by(*_LIST_ORDER)

    result = await session.execute(query)
    assets = list(result.scalars().all())

    tx_counts = await _get_transaction_counts(session, workspace_id)
    with_provider_trades = await _assets_with_provider_trades(session, [a.id for a in assets])
    reads = []
    for asset in assets:
        latest = await _get_latest_value(session, asset.id)
        count = await _get_value_count(session, asset.id)
        reads.append(_asset_to_read(
            asset, latest, count, tx_counts.get(asset.id, 0),
            has_provider_trades=asset.id in with_provider_trades,
        ))
    await _fill_sale_results(session, workspace_id, assets, reads)
    await _fill_payouts(session, workspace_id, assets, reads)
    return reads


async def get_archived_asset_counts(
    session: AsyncSession, workspace_id: uuid.UUID
) -> ArchivedAssetCountsRead:
    """Count archived holdings in a workspace, broken down by wallet."""
    result = await session.execute(
        select(Asset.group_id, func.count(Asset.id))
        .where(Asset.workspace_id == workspace_id, Asset.is_archived.is_(True))
        .group_by(Asset.group_id)
    )
    by_wallet: dict[str, int] = {}
    ungrouped = 0
    total = 0
    for group_id, row_count in result.all():
        n = int(row_count)
        total += n
        if group_id is None:
            ungrouped += n
        else:
            by_wallet[str(group_id)] = n
    return ArchivedAssetCountsRead(count=total, by_wallet=by_wallet, ungrouped=ungrouped)


async def _fill_sale_results(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    assets: list[Asset],
    reads: list[AssetRead],
) -> None:
    """Fill the sale-result fields of holdings in place.

    A ledger-backed holding is read from its transactions (one query for all
    of them), whether the position closed or a sale left units behind. One
    sold by hand is read from its purchase and sell prices. A sale the person
    confirmed on units the ledger has no sale of (ADR 0106) adds the two up.
    """
    # Local import: asset_transaction_service imports this module.
    from app.services import asset_transaction_service

    today = app_today()
    with_sales = [
        (a, r)
        for a, r in zip(assets, reads)
        if r.transaction_count > 0 or is_sold(a, today)
    ]
    ledger_assets = [a for a, r in with_sales if r.transaction_count > 0]
    seller_ids: set[uuid.UUID] = set()
    if ledger_assets:
        seller_rows = await session.execute(
            select(AssetTransaction.asset_id)
            .where(
                AssetTransaction.asset_id.in_([asset.id for asset in ledger_assets]),
                AssetTransaction.workspace_id == workspace_id,
                AssetTransaction.kind == "sell",
            )
            .distinct()
        )
        seller_ids = set(seller_rows.scalars())
    ledger_ids = [asset.id for asset in ledger_assets if asset.id in seller_ids]
    by_asset: dict[uuid.UUID, list[AssetTransaction]] = {}
    if ledger_ids:
        rows = await session.execute(
            select(AssetTransaction).where(
                AssetTransaction.asset_id.in_(ledger_ids),
                AssetTransaction.workspace_id == workspace_id,
            )
        )
        for tx in rows.scalars().all():
            by_asset.setdefault(tx.asset_id, []).append(tx)

    price_quantum = Decimal(1).scaleb(-ASSET_PRICE_DECIMALS)
    for asset, read in with_sales:
        if read.transaction_count > 0:
            position = asset_transaction_service.closed_position(
                by_asset.get(asset.id, []), asset.realized_gain
            )
            if position is not None:
                read.average_buy_price = float(position["average_buy_price"])
                read.average_sell_price = float(position["average_sell_price"])
                read.sold_cost = float(position["sold_cost"])
                read.sale_proceeds = float(position["sale_proceeds"])
            # With no average price, a cost is the provider's, for the whole
            # position its trades don't cover (ADR 0101).
            if not is_sold(asset, today) or (
                asset.average_price is None and asset.purchase_price is None
            ):
                continue
            if position is not None:
                # Orders that record that very sale already count its units.
                if not asset_transaction_service.records_sale_of(
                    by_asset[asset.id], provider_units(asset)
                ):
                    _add_confirmed_sale(asset, read, position)
                continue
            # The ledger's gain of zero says only that it knows of no sale.
            read.realized_gain = (
                float(asset.sell_price - asset.purchase_price)
                if asset.sell_price is not None and asset.purchase_price is not None
                else None
            )
        if not is_sold(asset, today):
            continue
        cost, proceeds = asset.purchase_price, asset.sell_price
        read.sold_cost = float(cost) if cost is not None else None
        read.sale_proceeds = float(proceeds) if proceeds is not None else None
        if asset.units is not None and asset.units > 0:
            if cost is not None:
                read.average_buy_price = float(
                    (cost / asset.units).quantize(price_quantum, rounding=ROUND_HALF_UP)
                )
            if proceeds is not None:
                read.average_sell_price = float(
                    (proceeds / asset.units).quantize(price_quantum, rounding=ROUND_HALF_UP)
                )


def _add_confirmed_sale(asset: Asset, read: AssetRead, position: dict[str, Decimal]) -> None:
    """Add the sale of the units still in the ledger to the sales it records.

    Without an amount there is nothing to add, and the recorded sales stand.
    """
    cost, proceeds = asset.purchase_price, asset.sell_price
    if cost is None or proceeds is None or not asset.units:
        return
    price_quantum = Decimal(1).scaleb(-ASSET_PRICE_DECIMALS)
    sold = position["sold_units"]
    units = sold + asset.units

    def average(recorded: Decimal, added: Decimal) -> float:
        total = recorded * sold + added
        return float((total / units).quantize(price_quantum, rounding=ROUND_HALF_UP))

    read.average_buy_price = average(position["average_buy_price"], cost)
    read.average_sell_price = average(position["average_sell_price"], proceeds)
    read.sold_cost = float(position["sold_cost"] + cost)
    read.sale_proceeds = float(position["sale_proceeds"] + proceeds)
    read.realized_gain = float(
        position["sale_proceeds"] - position["sold_cost"] + proceeds - cost
    )


async def _fill_payouts(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    assets: list[Asset],
    reads: list[AssetRead],
) -> None:
    """Fill what the holdings paid out and their yield on cost in place."""
    # Local import: asset_income_service reaches back to this module.
    from app.services import asset_income_service

    figures = await asset_income_service.payout_figures(session, workspace_id, assets)
    if not figures:
        return
    # A year's income came from units sold since too, so it has no fair
    # comparison with the cost of the ones left.
    sold_some = set(
        await session.scalars(
            select(AssetTransaction.asset_id).where(
                AssetTransaction.asset_id.in_(figures),
                AssetTransaction.kind == "sell",
                AssetTransaction.date > add_months(app_today(), -12),
            )
        )
    )
    for asset, read in zip(assets, reads):
        if asset.id not in figures:
            continue
        total, last_year = figures[asset.id]
        read.payout_total = float(total) if total else None
        if (
            last_year
            and not read.is_sold
            and asset.id not in sold_some
            and asset.purchase_price
        ):
            read.yield_on_cost = float(last_year / asset.purchase_price * 100)


async def stamp_primary_values(
    session: AsyncSession,
    asset: AssetRead,
    primary_currency: str,
    rates: Optional[dict[str, Optional[Decimal]]] = None,
) -> None:
    """Fill ``current_value_primary`` and ``gain_loss_primary`` in place.

    When no FX rate can be resolved both stay NULL instead of a fake 1:1
    value, so primary-currency totals never silently sum raw foreign
    amounts (issue #574). An asset already in ``primary_currency`` gets its
    native amounts copied across; callers that reserve NULL for "same
    currency" skip those assets before calling.

    List callers pass one ``rates`` dict for the whole request. It keeps
    the rate resolved for each currency, a missing one included, so a
    currency with no rate today costs one on-demand provider fetch per
    request instead of one per asset.
    """
    if asset.current_value is None:
        return
    if asset.currency == primary_currency:
        asset.current_value_primary = asset.current_value
        asset.gain_loss_primary = asset.gain_loss
        return
    if rates is not None and asset.currency in rates:
        rate = rates[asset.currency]
    else:
        # Resolving the rate for one unit keeps it unrounded, so both
        # amounts below round exactly as convert_or_none would.
        _, rate = await convert_or_none(
            session, Decimal("1"), asset.currency, primary_currency
        )
        if rates is not None:
            rates[asset.currency] = rate
    if rate is None:
        return
    quantum = Decimal(1).scaleb(-ASSET_PRICE_DECIMALS)
    asset.current_value_primary = float(
        (Decimal(str(asset.current_value)) * rate).quantize(quantum)
    )
    if asset.gain_loss is not None:
        asset.gain_loss_primary = float(
            (Decimal(str(asset.gain_loss)) * rate).quantize(quantum)
        )


async def get_asset(
    session: AsyncSession, asset_id: uuid.UUID, workspace_id: uuid.UUID
) -> Optional[AssetRead]:
    """Get a single asset with computed fields."""
    result = await session.execute(
        select(Asset).where(Asset.id == asset_id, Asset.workspace_id == workspace_id)
    )
    asset = result.scalar_one_or_none()
    if not asset:
        return None
    latest = await _get_latest_value(session, asset.id)
    count = await _get_value_count(session, asset.id)
    tx_count = await session.scalar(
        select(func.count())
        .select_from(AssetTransaction)
        .where(AssetTransaction.asset_id == asset.id)
    )
    read = _asset_to_read(
        asset, latest, count, tx_count or 0,
        has_provider_trades=bool(await _assets_with_provider_trades(session, [asset.id])),
    )
    await _fill_sale_results(session, workspace_id, [asset], [read])
    await _fill_payouts(session, workspace_id, [asset], [read])
    return read


async def create_asset(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    data: AssetCreate,
    *,
    market_provider: Optional[MarketPriceProvider] = None,
) -> AssetRead:
    """Create an asset, optionally with an initial value."""
    from app.services.asset_class_service import ensure_class_in_workspace

    await ensure_group_in_workspace(session, data.group_id, workspace_id)
    await ensure_class_in_workspace(session, data.asset_class_id, workspace_id)
    # Market-priced path: fetch a live quote first so we can derive currency
    # and the initial value from the ticker. Validate up-front rather than
    # half-creating an asset and failing on a 5xx from Yahoo.
    quote = None
    if data.valuation_method == "market_price":
        if not data.ticker:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="ticker is required for market_price assets",
            )
        if data.units is None or data.units <= 0:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="units (quantity) must be > 0 for market_price assets",
            )
        provider = market_provider or get_market_price_provider()
        quote = await provider.get_quote(data.ticker)
        if quote is None:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Could not fetch quote for {data.ticker}",
            )

    source = (
        "tesouro_direto"
        if quote and quote.exchange == "Tesouro Direto"
        else ("yfinance" if data.valuation_method == "market_price" else "manual")
    )
    if data.external_id is not None:
        existing_result = await session.execute(
            select(Asset).where(
                Asset.workspace_id == workspace_id,
                Asset.source == source,
                Asset.external_id == data.external_id,
            )
        )
        existing = existing_result.scalar_one_or_none()
        if existing is not None:
            existing_read = await get_asset(session, existing.id, workspace_id)
            assert existing_read is not None
            return existing_read

    asset = Asset(
        user_id=user_id,
        workspace_id=workspace_id,
        name=data.name,
        display_name=data.display_name,
        type=data.type,
        # For market_price, the quote's currency is authoritative — a user
        # entering PETR4.SA from an English-language form shouldn't end up
        # with USD just because the dropdown defaulted to USD.
        currency=quote.currency if quote else data.currency,
        units=data.units,
        valuation_method=data.valuation_method,
        purchase_date=data.purchase_date,
        purchase_price=data.purchase_price,
        sell_date=data.sell_date,
        sell_price=data.sell_price,
        growth_type=data.growth_type,
        growth_rate=data.growth_rate,
        growth_frequency=data.growth_frequency,
        growth_start_date=data.growth_start_date,
        maturity_date=data.maturity_date,
        is_archived=data.is_archived,
        position=data.position,
        group_id=data.group_id,
        asset_class_id=data.asset_class_id,
        asset_class_source=(
            "manual" if "asset_class_id" in data.model_fields_set else None
        ),
        ticker=data.ticker.upper() if data.ticker else None,
        ticker_exchange=data.ticker_exchange or (quote.exchange if quote else None),
        last_price=Decimal(str(quote.price)) if quote else None,
        last_price_at=datetime.now(timezone.utc) if quote else None,
        last_price_on=quote.units_on if quote else None,
        logo_url=quote.logo_url if quote else None,
        external_id=data.external_id,
        source=source,
    )
    session.add(asset)
    try:
        await session.flush()
    except IntegrityError:
        # Return the winner when concurrent requests use the same external ID.
        await session.rollback()
        if data.external_id is not None:
            existing_result = await session.execute(
                select(Asset).where(
                    Asset.workspace_id == workspace_id,
                    Asset.source == source,
                    Asset.external_id == data.external_id,
                )
            )
            existing = existing_result.scalar_one_or_none()
            if existing is not None:
                existing_read = await get_asset(session, existing.id, workspace_id)
                assert existing_read is not None
                return existing_read
        raise

    # Seed the first AssetValue from the live quote so the portfolio chart
    # has a starting data point without waiting for the scheduled refresh.
    if data.valuation_method == "market_price" and quote is not None:
        initial_amount = Decimal(str(quote.price)) * Decimal(str(data.units))
        session.add(
            AssetValue(
                asset_id=asset.id,
                amount=bounded_asset_value(initial_amount),
                price=Decimal(str(quote.price)),
                date=app_today(),
                source="sync",
            )
        )


    # Create initial value if provided
    if data.current_value is not None:
        value = AssetValue(
            asset_id=asset.id,
            amount=bounded_asset_value(data.current_value),
            date=app_today(),
            source="manual",
        )
        session.add(value)
    elif data.valuation_method == "growth_rule" and data.purchase_price is not None:
        # Seed the initial value from purchase price
        base_date = data.purchase_date or data.growth_start_date or app_today()
        seed = AssetValue(
            asset_id=asset.id,
            amount=bounded_asset_value(data.purchase_price),
            date=base_date,
            source="manual",
        )
        session.add(seed)

        # Backfill all growth values from the seed date to today
        if data.growth_type and data.growth_rate and data.growth_frequency:
            backfill = _generate_growth_values(
                asset_id=asset.id,
                base_amount=float(data.purchase_price),
                base_date=base_date,
                growth_type=data.growth_type,
                growth_rate=float(data.growth_rate),
                growth_frequency=data.growth_frequency,
                growth_start_date=data.growth_start_date,
            )
            for v in backfill:
                session.add(v)

    # Seed the opening buy so market-priced holdings are ledger-backed from
    # the start (issue #235): units/average_price/cost basis are then derived
    # from the transactions, consistently with later edits. `purchase_price`
    # is the total paid, so per-share = purchase_price / units; absent that we
    # fall back to the live quote (cost basis ≈ current value, gain ≈ 0).
    if data.valuation_method == "market_price" and quote is not None and data.units and data.units > 0:
        from app.services import asset_transaction_service

        # Unit price is the per-unit cost of the opening buy (consistent with
        # the ledger). Fall back to the live quote when the user didn't enter
        # one ("bought at market now").
        buy_price = (
            Decimal(str(data.unit_price))
            if data.unit_price is not None
            else Decimal(str(quote.price))
        )
        session.add(
            AssetTransaction(
                asset_id=asset.id,
                workspace_id=workspace_id,
                kind="buy",
                quantity=Decimal(str(data.units)),
                price=buy_price,
                fee=Decimal("0"),
                date=data.purchase_date or app_today(),
                source="manual",
            )
        )
        await session.flush()
        await asset_transaction_service.recompute_and_cache(session, asset)

    # Stamp purchase_price_primary
    if asset.purchase_price is not None:
        await stamp_primary_amount(
            session, user_id, asset,
            amount_field="purchase_price",
            primary_field="purchase_price_primary",
            rate_field="_no_rate",  # Asset has no rate field
            date_field="purchase_date",
        )

    await session.commit()
    await session.refresh(asset)
    latest = await _get_latest_value(session, asset.id)
    count = await _get_value_count(session, asset.id)
    tx_count = await session.scalar(
        select(func.count()).select_from(AssetTransaction).where(AssetTransaction.asset_id == asset.id)
    )
    return _asset_to_read(
        asset, latest, count, tx_count or 0,
        has_provider_trades=bool(await _assets_with_provider_trades(session, [asset.id])),
    )


# Fields a ledger-backed holding derives from its transactions (see
# asset_transaction_service.recompute_and_cache); an asset update ignores them.
_LEDGER_DERIVED_FIELDS = (
    "units",
    "purchase_price",
    "purchase_date",
    "sell_date",
    "sell_price",
)


class MixedWalletsError(Exception):
    """A reorder named holdings from more than one wallet."""


async def reorder_assets(
    session: AsyncSession, workspace_id: uuid.UUID, asset_ids: list[uuid.UUID]
) -> bool:
    """Put the named holdings of one wallet in this order.

    The other holdings of that wallet (sold, archived) keep their places, and
    every holding of the wallet is numbered from 1, which places the ones that
    were not placed yet. False when an id is not a holding of this workspace;
    MixedWalletsError when the ids span wallets.

    Locked the way wallets are (#1944): in id order, which concurrent reorders
    don't change, so two of them can't deadlock; then read in list order, so
    names that tie keep the order the database's collation shows.
    """
    named = await session.execute(
        select(Asset.group_id).where(Asset.workspace_id == workspace_id, Asset.id.in_(asset_ids))
    )
    group_ids = list(named.scalars().all())
    if len(group_ids) != len(asset_ids):
        return False
    if len(set(group_ids)) > 1:
        raise MixedWalletsError()

    group_id = group_ids[0]
    in_wallet = Asset.group_id.is_(None) if group_id is None else Asset.group_id == group_id
    locked_ids = (
        await session.execute(
            select(Asset.id)
            .where(Asset.workspace_id == workspace_id, in_wallet)
            .order_by(Asset.id)
            .with_for_update()
        )
    ).scalars().all()
    result = await session.execute(
        select(Asset)
        .where(Asset.id.in_(locked_ids))
        .order_by(*_LIST_ORDER)
        .execution_options(populate_existing=True)
    )
    holdings = list(result.scalars().all())
    reordered = place_in_order(holdings, asset_ids)
    if reordered is None:  # moved to another wallet since the first read
        return False
    for position, asset in enumerate(reordered, start=1):
        asset.position = position
    await session.commit()
    return True


async def _warm_purchase_fx_rate(
    session: AsyncSession,
    user_id: uuid.UUID,
    currency: str,
    target_date: Optional[date],
) -> None:
    """Pre-warm the FX rate for ``currency -> user.primary_currency`` before
    taking a ``FOR UPDATE`` lock or mutating any ORM row.

    ``fx_rate_service.sync_rates()`` calls ``session.commit()`` when fetching
    missing rates. Running it before any write ensures a later validation or
    ``MoneyOutOfRange`` error persists no partial asset edits and keeps the
    ``FOR UPDATE`` lock intact through the final commit.
    """
    user = await session.get(User, user_id)
    if not user or not user.primary_currency or _code(currency) == _code(user.primary_currency):
        return
    await _resolve_rate(
        session, currency, user.primary_currency, target_date, allow_fetch=True
    )


def _check_asset_currency(update_data: dict, stored: Optional[str]) -> None:
    """A new code must be one the instance offers ("QQQ" used to be stored as
    typed). The asset's own code is accepted as it is, so a holding quoted in
    another currency still saves when the form sends its currency back."""
    if "currency" not in update_data:
        return
    try:
        update_data["currency"] = check_transaction_currency(
            update_data["currency"], stored
        )
    except UnsupportedCurrency as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc


async def update_asset(
    session: AsyncSession,
    asset_id: uuid.UUID,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    data: AssetUpdate,
    regenerate_growth: bool = False,
) -> Optional[AssetRead]:
    """Partial update of an asset."""
    update_data = data.model_dump(exclude_unset=True)
    # Prevent changing valuation_method on existing assets
    update_data.pop("valuation_method", None)
    # Stored uppercase, as on create, so the ledger's ticker filter (which
    # compares against the uppercased input) keeps matching after an edit.
    if update_data.get("ticker"):
        update_data["ticker"] = update_data["ticker"].upper()

    if (
        "purchase_price" in update_data
        or "purchase_date" in update_data
        or "currency" in update_data
    ):
        pre_row = (
            await session.execute(
                select(
                    Asset.currency,
                    Asset.purchase_price,
                    Asset.purchase_date,
                    Asset.sell_date,
                    Asset.average_price,
                ).where(Asset.id == asset_id, Asset.workspace_id == workspace_id)
            )
        ).one_or_none()
        if pre_row is not None:
            cur_currency, cur_price, cur_pdate, cur_sdate, cur_avg = pre_row
            # Checked here so the FX warm-up below never sees a bad code, and
            # again on the locked row.
            _check_asset_currency(update_data, cur_currency)
            pre_tx_count = (
                await session.scalar(
                    select(func.count())
                    .select_from(AssetTransaction)
                    .where(
                        AssetTransaction.asset_id == asset_id,
                        AssetTransaction.workspace_id == workspace_id,
                    )
                )
                or 0
            )
            pre_is_ledger = cur_avg is not None or pre_tx_count > 0
            eff_price = (
                cur_price
                if pre_is_ledger or "purchase_price" not in update_data
                else update_data["purchase_price"]
            )
            eff_date = (
                cur_pdate
                if pre_is_ledger or "purchase_date" not in update_data
                else update_data["purchase_date"]
            )
            eff_sell = (
                cur_sdate
                if pre_is_ledger or "sell_date" not in update_data
                else update_data["sell_date"]
            )
            eff_currency = update_data.get("currency") or cur_currency
            date_changed = (
                not pre_is_ledger
                and (
                    ("purchase_date" in update_data and update_data["purchase_date"] != cur_pdate)
                    or ("sell_date" in update_data and update_data["sell_date"] != cur_sdate)
                )
            )
            dates_ok = not (
                date_changed
                and eff_date is not None
                and eff_sell is not None
                and eff_date > eff_sell
            )
            will_restamp = (
                not pre_is_ledger
                and ("purchase_price" in update_data or "purchase_date" in update_data)
            ) or "currency" in update_data
            if will_restamp and dates_ok and eff_price is not None and eff_currency:
                await _warm_purchase_fx_rate(session, user_id, eff_currency, eff_date)

    result = await session.execute(
        select(Asset)
        .where(Asset.id == asset_id, Asset.workspace_id == workspace_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    asset = result.scalar_one_or_none()
    if not asset:
        return None
    # The read above was not locked: an edit saved since then may have fixed
    # the code this form still sends back as "its own".
    _check_asset_currency(update_data, asset.currency)

    if "group_id" in update_data:
        await ensure_group_in_workspace(session, update_data["group_id"], workspace_id)
        if update_data["group_id"] != asset.group_id:
            # Its place belonged to the old wallet: unplaced, it goes to the end.
            update_data.setdefault("position", 0)
    if "asset_class_id" in update_data:
        from app.services.asset_class_service import ensure_class_in_workspace

        await ensure_class_in_workspace(
            session, update_data["asset_class_id"], workspace_id
        )
        update_data["asset_class_source"] = "manual"

    tx_count = await session.scalar(
        select(func.count())
        .select_from(AssetTransaction)
        .where(
            AssetTransaction.asset_id == asset.id,
            AssetTransaction.workspace_id == workspace_id,
        )
    ) or 0
    # Ledger-backed holdings derive their position (units, cost basis, buy and
    # sell dates) from the transactions ledger. Editing the holding itself
    # (e.g. renaming it) must never overwrite those cached values, or the cost
    # basis is lost and the holding looks like it has no buys (issue #965).
    is_ledger = asset.average_price is not None or tx_count > 0
    if is_ledger:
        # The sale of a holding the provider withdrew without a record of it is
        # the person's to tell, and to take back: its ledger knows of none
        # (ADR 0106).
        sale_fields = (
            ("sell_date", "sell_price")
            if withdrawal_unconfirmed(asset) or _sale_told_by_person(asset, is_ledger=True)
            else ()
        )
        for key in _LEDGER_DERIVED_FIELDS:
            if key not in sale_fields:
                update_data.pop(key, None)

    date_changed = (
        ("purchase_date" in update_data and update_data["purchase_date"] != asset.purchase_date)
        or ("sell_date" in update_data and update_data["sell_date"] != asset.sell_date)
    )

    # Restoring an archived holding resumes it: a sale date the sync gave it
    # when it archived the holding goes too, a date the user entered stays.
    restoring = update_data.get("is_archived") is False and asset.is_archived
    synced_sell_date = (asset.external_metadata or {}).get(PROVIDER_SELL_DATE_METADATA_KEY)
    # A sale date the user changes is the user's from then on, even set back
    # to the day the sync had chosen. The edit form sends the date with every
    # save, so only a changed value counts.
    sell_date_changed = (
        "sell_date" in update_data and update_data["sell_date"] != asset.sell_date
    )

    if "ticker" in update_data and update_data["ticker"] != asset.ticker:
        # The day is the previous symbol's price's.
        asset.last_price_on = None

    for key, value in update_data.items():
        setattr(asset, key, value)
    # The user decided: after an archive or restore a reserve asset the sync
    # had archived is no longer the sync's to restore, and a changed sale
    # date is no longer the sync's to clear (ADR 0093).
    metadata = asset.external_metadata or {}
    sync_keys: tuple[str, ...] = ()
    if "is_archived" in update_data:
        sync_keys = (RESERVE_ARCHIVED_BY_SYNC_METADATA_KEY, RESERVE_KEPT_SALE_DATE_METADATA_KEY)
    if sell_date_changed:
        # Changed or cleared, the date is the user's, and so is the archive:
        # the sync no longer dates or restores the asset.
        sync_keys += (
            PROVIDER_SELL_DATE_METADATA_KEY,
            RESERVE_KEPT_SALE_DATE_METADATA_KEY,
            RESERVE_ARCHIVED_BY_SYNC_METADATA_KEY,
        )
    if any(k in metadata for k in sync_keys):
        asset.external_metadata = {
            k: v for k, v in metadata.items() if k not in sync_keys
        } or None
    if (
        sell_date_changed
        and asset.sell_date is None
        and (
            asset.connection_id is not None
            or withdrawal_unconfirmed(asset)
            or str(metadata.get("status") or "").upper() == "TOTAL_WITHDRAWAL"
        )
    ):
        # Also while the bank reports it active: the same trades would
        # otherwise prove the sale again on the next withdrawn report.
        asset.external_metadata = {
            **(asset.external_metadata or {}),
            SALE_DISMISSED_METADATA_KEY: True,
        }

    if (
        restoring
        and "sell_date" not in update_data
        and asset.sell_date is not None
        and synced_sell_date == asset.sell_date.isoformat()
        and str((asset.external_metadata or {}).get("status") or "").upper() != "TOTAL_WITHDRAWAL"
    ):
        asset.sell_date = None
        asset.external_metadata = {
            k: v for k, v in (asset.external_metadata or {}).items()
            if k != PROVIDER_SELL_DATE_METADATA_KEY
        }

    if (
        date_changed
        and asset.purchase_date is not None
        and asset.sell_date is not None
        and asset.purchase_date > asset.sell_date
    ):
        raise ValueError("purchase_date cannot be after sell_date")

    # Only a property or a vehicle can secure a loan, so an asset that changes
    # to another type releases its loans instead of leaving them linked to it.
    if asset.type not in LOAN_COLLATERAL_TYPES:
        await session.execute(
            sa_update(Account)
            .where(Account.secured_asset_id == asset.id)
            .values(secured_asset_id=None)
        )

    # Regenerate growth-rule values if requested
    if regenerate_growth and asset.valuation_method == "growth_rule":
        # Delete all rule-generated values
        await session.execute(
            select(AssetValue)
            .where(AssetValue.asset_id == asset.id, AssetValue.source == "rule")
        )
        await session.execute(
            sa_delete(AssetValue).where(
                AssetValue.asset_id == asset.id,
                AssetValue.source == "rule",
            )
        )
        # Regenerate from purchase_price
        backfill = regenerated_growth_values(
            asset.id,
            purchase_price=asset.purchase_price,
            purchase_date=asset.purchase_date,
            growth_type=asset.growth_type,
            growth_rate=asset.growth_rate,
            growth_frequency=asset.growth_frequency,
            growth_start_date=asset.growth_start_date,
        )
        if backfill:
            await _drop_cost_totals_from(session, asset.id, min(v.date for v in backfill))
        for v in backfill:
            session.add(v)

    # Re-stamp purchase_price_primary if purchase_price, purchase_date, or currency changed
    if "purchase_price" in update_data or "purchase_date" in update_data or "currency" in update_data:
        if asset.purchase_price is not None:
            await stamp_primary_amount(
                session, user_id, asset,
                amount_field="purchase_price",
                primary_field="purchase_price_primary",
                rate_field="_no_rate",
                date_field="purchase_date",
                allow_fetch=False,
            )

    # If units change on a market-priced asset, rewrite today's AssetValue with
    # the new (units × last_price). Without this, the portfolio chart keeps
    # plotting the old position size even though the header and wallet totals
    # (computed live) already reflect the new units — the two disagree until
    # the next scheduled refresh overwrites today's row.
    if (
        "units" in update_data
        and asset.valuation_method == "market_price"
        and asset.last_price is not None
        and asset.units is not None
        and asset.units > 0
    ):
        await upsert_today_value(session, asset, Decimal(str(asset.last_price)))

    await session.commit()
    await session.refresh(asset)
    return await get_asset(session, asset.id, workspace_id)


async def delete_asset(
    session: AsyncSession, asset_id: uuid.UUID, workspace_id: uuid.UUID
) -> bool:
    """Delete an asset (cascades to values)."""
    # Take the holding's lock before its children: the cascading delete
    # removes today's AssetValue first, and a price refresh holds the Asset
    # lock while it rewrites that same value, so the opposite order deadlocks.
    result = await session.execute(
        select(Asset)
        .where(Asset.id == asset_id, Asset.workspace_id == workspace_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    asset = result.scalar_one_or_none()
    if not asset:
        return False
    await session.delete(asset)
    await session.commit()
    return True


async def get_asset_values(
    session: AsyncSession, asset_id: uuid.UUID, workspace_id: uuid.UUID
) -> Optional[list[AssetValueRead]]:
    """Get value history for an asset, most recent first."""
    # Verify ownership
    owner_check = await session.execute(
        select(Asset).where(Asset.id == asset_id, Asset.workspace_id == workspace_id)
    )
    asset = owner_check.scalar_one_or_none()
    if asset is None:
        return None

    result = await session.execute(
        select(AssetValue)
        .where(AssetValue.asset_id == asset_id)
        .order_by(desc(AssetValue.date), desc(AssetValue.id))
    )
    values = result.scalars().all()
    reads = [AssetValueRead.model_validate(v) for v in values]
    if any(is_filled(v.source) for v in values):
        # A filled-in value is a price: it is listed at what the holding's chart
        # above makes of it that day, and only when the chart shows it (no
        # shares held, a reported value on its day or a day before the
        # purchase leave it out). The sync's placeholder is listed only where the
        # chart shows the same, to the cent.
        trend = await get_asset_value_trend(session, asset_id, workspace_id) or []
        chart = {date.fromisoformat(point["date"]): point["amount"] for point in trend}
        own_days = sorted(v.date for v in values if not is_filled(v.source))
        placeholder = next(
            (v.id for v in values if _is_placeholder(asset, v.date, v.price, v.source, own_days)), None
        )
        reported_on = set(own_days)
        kept = []
        for read in reads:
            if read.id == placeholder and abs(chart.get(read.date, 0) - read.amount) >= 0.01:
                continue
            if is_filled(read.source):
                # Shown only where shares are held: a sale that closed the
                # position keeps its point on the chart, not the filled-in row.
                if not chart.get(read.date) or read.date in reported_on:
                    continue
                read = read.model_copy(update={"amount": chart[read.date]})
            kept.append(read)
        reads = kept
    return reads


async def _drop_cost_totals_from(session: AsyncSession, asset_id: uuid.UUID, day: date) -> None:
    """A valuation takes over from cost: drop the totals dated on or after it,
    as a backfill writes none there either."""
    # The lock a lot backfill plans under: without it, one running now could
    # write a later total from before this valuation was there to see.
    await session.execute(select(Asset.id).where(Asset.id == asset_id).with_for_update())
    await session.execute(
        sa_delete(AssetValue).where(
            AssetValue.asset_id == asset_id,
            AssetValue.date >= day,
            AssetValue.source == COST_SOURCE,
        )
    )


async def add_asset_value(
    session: AsyncSession, asset_id: uuid.UUID, workspace_id: uuid.UUID, data: AssetValueCreate
) -> Optional[AssetValueRead]:
    """Add a new value entry for an asset."""
    # Verify ownership
    owner_check = await session.execute(
        select(Asset.id).where(Asset.id == asset_id, Asset.workspace_id == workspace_id)
    )
    if not owner_check.scalar_one_or_none():
        return None

    await _drop_cost_totals_from(session, asset_id, data.date)
    value = AssetValue(
        asset_id=asset_id,
        workspace_id=workspace_id,
        amount=data.amount,
        date=data.date,
        source="manual",
    )
    session.add(value)
    await session.commit()
    await session.refresh(value)
    return AssetValueRead.model_validate(value)


def _validate_manual_snapshot_asset(
    asset: Asset, tx_count: int, *, allow_synced: bool = False
) -> None:
    """Enforce that `asset` is a manual/growth holding (no market ticker,
    no provider sync, no ledger transactions). `allow_synced` lifts only the
    provider-sync refusal."""
    if asset.valuation_method == "market_price" or asset.ticker is not None:
        raise ValueError("market-priced assets are not supported by this operation")
    if asset.average_price is not None or tx_count > 0:
        raise ValueError(
            "ledger-backed assets cannot use this operation; record transactions in the ledger instead"
        )
    if not allow_synced and (asset.connection_id is not None or asset.source != "manual"):
        raise ValueError("synced assets are managed by the provider connection")


_ASSET_VALUE_QUANT = Decimal("0.000001")


async def set_assets_archived(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    asset_ids: Sequence[uuid.UUID],
    *,
    is_archived: bool,
) -> tuple[int, list[uuid.UUID]]:
    """Atomically update `is_archived` across matching manual/growth assets.

    Returns ``(updated_count, missing_ids)`` where ``missing_ids`` preserves
    deduplicated input order for requested IDs absent from ``workspace_id``.
    """
    requested_ids = list(dict.fromkeys(asset_ids))
    if not requested_ids:
        return 0, []
    rows = list(
        (
            await session.execute(
                select(Asset)
                .where(
                    Asset.id.in_(requested_ids),
                    Asset.workspace_id == workspace_id,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )
    found_ids = {a.id for a in rows}
    missing_ids = [aid for aid in requested_ids if aid not in found_ids]
    if not rows:
        return 0, missing_ids

    tx_counts_result = await session.execute(
        select(AssetTransaction.asset_id, func.count())
        .where(
            AssetTransaction.asset_id.in_([a.id for a in rows]),
            AssetTransaction.workspace_id == workspace_id,
        )
        .group_by(AssetTransaction.asset_id)
    )
    tx_counts = {aid: int(cnt) for aid, cnt in tx_counts_result.all()}

    for asset in rows:
        _validate_manual_snapshot_asset(asset, tx_counts.get(asset.id, 0))

    updated_count = 0
    for asset in rows:
        if bool(asset.is_archived) != bool(is_archived):
            asset.is_archived = bool(is_archived)
            updated_count += 1

    await session.commit()
    return updated_count, missing_ids


async def replace_asset_value_for_day(
    session: AsyncSession, asset_id: uuid.UUID, workspace_id: uuid.UUID, data: AssetValueCreate
) -> Optional[AssetValueRead]:
    """Set what a manual/growth holding was worth on a day.

    Rows of one day have no order between them, so appending a second one would
    not reliably change the value shown: the day's manual, rule and cost points
    are replaced instead. Later cost totals go too, as with any valuation.
    """
    asset = (
        await session.execute(
            select(Asset)
            .where(Asset.id == asset_id, Asset.workspace_id == workspace_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if asset is None:
        return None
    tx_count = (
        await session.scalar(
            select(func.count())
            .select_from(AssetTransaction)
            .where(
                AssetTransaction.asset_id == asset.id,
                AssetTransaction.workspace_id == workspace_id,
            )
        )
        or 0
    )
    # A ticker saved in the same proposal does not make the holding market-priced.
    if (
        asset.valuation_method == "market_price"
        or asset.average_price is not None
        or tx_count > 0
        or asset.connection_id is not None
        or asset.source != "manual"
    ):
        raise ValueError("only manual holdings can have a day's value replaced")

    await session.execute(
        sa_delete(AssetValue).where(
            AssetValue.asset_id == asset.id,
            AssetValue.workspace_id == workspace_id,
            AssetValue.date == data.date,
            AssetValue.source.in_(("manual", "rule", COST_SOURCE)),
        )
    )
    await _drop_cost_totals_from(session, asset.id, data.date)
    value = AssetValue(
        asset_id=asset.id,
        workspace_id=workspace_id,
        amount=data.amount,
        date=data.date,
        source="manual",
    )
    session.add(value)
    # Read before the commit releases the lock: the next request for this day
    # may delete the row before it could be read back.
    await session.flush()
    saved = AssetValueRead.model_validate(value)
    await session.commit()
    return saved


async def backfill_asset_purchase_history(
    session: AsyncSession,
    asset_id: uuid.UUID,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    *,
    purchase_date: Optional[date] = None,
    purchase_price: Optional[Decimal] = None,
    values: Sequence[tuple[date, Decimal]] = (),
    force: bool = False,
    lots: Optional[Sequence[tuple[date, Decimal]]] = None,
    overwrite_purchase_fields: bool = False,
    replace_valuations: bool = False,
) -> Optional[tuple[AssetRead, int]]:
    """Update purchase metadata and insert historical AssetValue snapshots
    atomically for a manual/growth asset (refuses market-priced, ledger-backed,
    and synced holdings; `force` allows a synced one).

    Idempotency policy: within a single call, duplicate dates are rejected;
    against already-stored ``AssetValue`` rows, exact ``(date, amount)`` pairs
    at the stored 6-decimal scale are skipped so retries do not duplicate
    snapshots, while distinct amounts on an existing date are appended
    (matching ``add_asset_value``).

    ``lots`` (``(date, amount)`` purchases, not combined with the explicit
    arguments) follows ``plan_cost_history`` instead, decided on the locked
    rows so an edit made since a preview is respected.
    """
    series: list[tuple[date, Decimal]] = []
    if lots is not None:
        if purchase_date is not None or purchase_price is not None or values:
            raise ValueError("lots cannot be combined with purchase fields or values")
        if not lots or any(not a.is_finite() or a <= 0 for _, a in lots):
            raise ValueError("lots need a positive amount each")
        if any(d > app_today() for d, _ in lots):
            raise ValueError("lot dates cannot be in the future")
        for _, lot_amount in lots:
            bounded_money(lot_amount, "lot amount")
        series = cumulative_by_date(lots)
        purchase_date, purchase_price = series[0][0], series[-1][1]
    if purchase_price is not None:
        purchase_price = bounded_money(
            purchase_price, "purchase_price", allow_zero=True
        )

    seen_dates: set[date] = set()
    normalized_values: list[tuple[date, Decimal]] = []
    for dt, amt in values:
        if dt in seen_dates:
            raise ValueError(f"duplicate value date: {dt.isoformat()}")
        seen_dates.add(dt)
        if not amt.is_finite() or amt < 0:
            raise ValueError("value amount must be a finite non-negative number")
        bounded_asset_value(amt, "value amount")
        try:
            q_amt = amt.quantize(_ASSET_VALUE_QUANT)
        except InvalidOperation as exc:
            raise ValueError("value amount exceeds supported range") from exc
        bounded_asset_value(q_amt, "value amount")
        normalized_values.append((dt, q_amt))

    # Pre-warm FX rate before taking FOR UPDATE or mutating `asset` so an
    # on-demand sync_rates() commit carries zero pending asset writes.
    if purchase_price is not None or purchase_date is not None:
        pre_row = (
            await session.execute(
                select(
                    Asset.currency,
                    Asset.purchase_price,
                    Asset.purchase_date,
                    Asset.sell_date,
                    Asset.valuation_method,
                    Asset.ticker,
                    Asset.average_price,
                    Asset.connection_id,
                    Asset.source,
                ).where(Asset.id == asset_id, Asset.workspace_id == workspace_id)
            )
        ).one_or_none()
        if pre_row is not None:
            (
                cur_currency,
                cur_price,
                cur_pdate,
                cur_sdate,
                cur_method,
                cur_ticker,
                cur_avg,
                cur_conn,
                cur_source,
            ) = pre_row
            pre_tx_count = (
                await session.scalar(
                    select(func.count())
                    .select_from(AssetTransaction)
                    .where(
                        AssetTransaction.asset_id == asset_id,
                        AssetTransaction.workspace_id == workspace_id,
                    )
                )
                or 0
            )
            eff_price = purchase_price if purchase_price is not None else cur_price
            eff_date = purchase_date if purchase_date is not None else cur_pdate
            is_eligible = (
                cur_method != "market_price"
                and cur_ticker is None
                and cur_avg is None
                and pre_tx_count == 0
                and (force or (cur_conn is None and cur_source == "manual"))
                and not (
                    purchase_date is not None
                    and cur_sdate is not None
                    and purchase_date > cur_sdate
                )
            )
            if is_eligible and eff_price is not None and cur_currency:
                await _warm_purchase_fx_rate(session, user_id, cur_currency, eff_date)

    result = await session.execute(
        select(Asset)
        .where(Asset.id == asset_id, Asset.workspace_id == workspace_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    asset = result.scalar_one_or_none()
    if asset is None:
        return None

    tx_count = (
        await session.scalar(
            select(func.count())
            .select_from(AssetTransaction)
            .where(
                AssetTransaction.asset_id == asset.id,
                AssetTransaction.workspace_id == workspace_id,
            )
        )
        or 0
    )
    _validate_manual_snapshot_asset(asset, tx_count, allow_synced=force)

    if purchase_date is not None and asset.sell_date is not None and purchase_date > asset.sell_date:
        raise ValueError("purchase_date cannot be after sell_date")

    plan = None
    if series:
        if asset.sell_date is not None and series[-1][0] > asset.sell_date:
            raise ValueError("lot dates cannot be after sell_date")
        stored = await session.execute(
            select(AssetValue.date, AssetValue.amount, AssetValue.source).where(
                AssetValue.asset_id == asset.id, AssetValue.workspace_id == workspace_id
            )
        )
        plan = plan_cost_history(
            series,
            purchase_date=asset.purchase_date,
            purchase_price=asset.purchase_price,
            stored=[(d, a, s) for d, a, s in stored.all()],
            overwrite_purchase_fields=overwrite_purchase_fields,
            replace_valuations=replace_valuations,
        )
        for day, amount, source in plan.removed:
            await session.execute(
                sa_delete(AssetValue).where(
                    AssetValue.asset_id == asset.id,
                    AssetValue.date == day,
                    AssetValue.amount == amount,
                    AssetValue.source == source,
                )
            )

    existing_keys: set[tuple[date, Decimal]] = set()
    if seen_dates:
        existing_rows = (
            await session.execute(
                select(AssetValue.date, AssetValue.amount).where(
                    AssetValue.asset_id == asset.id,
                    AssetValue.workspace_id == workspace_id,
                    AssetValue.date.in_(seen_dates),
                    # A cost total is not the valuation being saved, and goes below.
                    AssetValue.source != COST_SOURCE,
                )
            )
        ).all()
        existing_keys = {
            (row_dt, Decimal(str(row_amt)).quantize(_ASSET_VALUE_QUANT))
            for row_dt, row_amt in existing_rows
        }

    if purchase_date is not None:
        asset.purchase_date = purchase_date
    if purchase_price is not None:
        asset.purchase_price = purchase_price

    if asset.purchase_price is not None and (
        purchase_price is not None or purchase_date is not None
    ):
        await stamp_primary_amount(
            session,
            user_id,
            asset,
            amount_field="purchase_price",
            primary_field="purchase_price_primary",
            rate_field="_no_rate",
            date_field="purchase_date",
            allow_fetch=False,
        )

    inserted_count = 0
    for dt, total in plan.new_points if plan else []:
        session.add(
            AssetValue(
                asset_id=asset.id,
                workspace_id=workspace_id,
                amount=total,
                date=dt,
                source=COST_SOURCE,
            )
        )
        inserted_count += 1
    for dt, q_amt in normalized_values:
        if (dt, q_amt) in existing_keys:
            continue
        session.add(
            AssetValue(
                asset_id=asset.id,
                workspace_id=workspace_id,
                amount=q_amt,
                date=dt,
                source="manual",
            )
        )
        existing_keys.add((dt, q_amt))
        inserted_count += 1
    if normalized_values:
        await _drop_cost_totals_from(session, asset.id, min(d for d, _ in normalized_values))

    await session.commit()
    await session.refresh(asset)
    latest = await _get_latest_value(session, asset.id)
    count = await _get_value_count(session, asset.id)
    return _asset_to_read(
        asset, latest, count, tx_count,
        has_provider_trades=bool(await _assets_with_provider_trades(session, [asset.id])),
    ), inserted_count


async def delete_asset_value(
    session: AsyncSession, value_id: uuid.UUID, workspace_id: uuid.UUID
) -> bool:
    """Delete a specific asset value entry."""
    result = await session.execute(
        select(AssetValue)
        .join(Asset, AssetValue.asset_id == Asset.id)
        .where(AssetValue.id == value_id, Asset.workspace_id == workspace_id)
    )
    value = result.scalar_one_or_none()
    if not value:
        return False
    await session.delete(value)
    await session.commit()
    return True


async def get_asset_value_trend(
    session: AsyncSession, asset_id: uuid.UUID, workspace_id: uuid.UUID, months: int = 12
) -> Optional[list[dict]]:
    """Get value trend data for charting.

    For market-priced holdings the series is rebuilt from the ledger
    (quantity(date) × price(date)) so entering past trades reshapes the whole
    line; other assets use their stored value points.
    """
    asset = (
        await session.execute(
            select(Asset).where(Asset.id == asset_id, Asset.workspace_id == workspace_id)
        )
    ).scalar_one_or_none()
    if asset is None:
        return None

    rows = [
        # The holding's chart shows what could be withdrawn: a filled-in
        # price after the tax held back on it (`filled_net_price`).
        (d, amount, filled_net_price(price, amount, gross) if is_filled(source) else price, source)
        for d, amount, price, source, gross in (
            await session.execute(
                select(
                    AssetValue.date, AssetValue.amount, AssetValue.price, AssetValue.source,
                    AssetValue.gross_amount,
                )
                .where(AssetValue.asset_id == asset_id)
                .order_by(AssetValue.date)
            )
        ).all()
    ]
    reported_on = reported_dates(rows, date_at=0, source_at=3)
    rows = [row for row in rows if not is_filled(row[3]) or row[0] not in reported_on]
    price_only_dates = {d for d, _, _, source in rows if is_filled(source)}

    txs = []
    if asset.valuation_method == "market_price" or asset.connection_id is not None:
        txs = (
            await session.execute(
                select(
                    AssetTransaction.date, AssetTransaction.kind,
                    AssetTransaction.quantity, AssetTransaction.price,
                    AssetTransaction.old_units, AssetTransaction.new_units,
                    AssetTransaction.legacy_quantity_precision, AssetTransaction.source,
                )
                .where(AssetTransaction.asset_id == asset_id)
            )
        ).all()
    provider_units = _provider_units(asset, [(k, q, src) for _, k, q, _, _, _, _, src in txs])
    if _replays_provider_ledger(asset):
        txs = [tx for tx in txs if tx[-1] == asset.source]
    ledger = [(d, k, q, old, new, legacy) for d, k, q, _, old, new, legacy, _ in txs]
    if not filled_prices_count(asset, provider_units, ledger):
        # Valued from stored amounts: a price filled in for a day says nothing
        # about how much was held then.
        rows = [row for row in rows if not is_filled(row[3])]
    elif price_only_dates:
        # Among filled-in days the sync's placeholder, what every purchase
        # cost, would show as a jump: the trades value its day, as in the
        # portfolio's chart.
        first_trade = min(d for d, *_ in txs)
        own_days = [d for d, _, _, source in rows if not is_filled(source)]
        rows = [
            (d, a, p, source) for d, a, p, source in rows
            if d < first_trade or not _is_placeholder(asset, d, p, source, own_days)
        ]
    if _ledger_valued(asset, provider_units, ledger):
        series = build_market_value_series(
            [(d, a, p) for d, a, p, _ in rows],
            [
                (d, k, Decimal(str(q)), Decimal(str(pr)) if pr is not None else None)
                for d, k, q, pr, _, _, _, _ in txs
                if k != "split"
            ],
            [(d, old, new, legacy) for d, k, _, _, old, new, legacy, _ in txs if k == "split"],
            keep_stored_amounts=_replays_provider_ledger(asset),
            price_only_dates=price_only_dates,
        )
        return [{"date": d.isoformat(), "amount": v} for d, v in series]

    return [{"date": d.isoformat(), "amount": float(a)} for d, a, _, _ in rows]


async def get_portfolio_trend(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: Optional[uuid.UUID] = None,
    asset_group_ids: Optional[list[uuid.UUID]] = None,
    primary_currency: Optional[str] = None,
    *,
    use_gross_values: bool = False,
    selected_asset_group_ids: Optional[list[uuid.UUID]] = None,
    asset_ids: Optional[list[uuid.UUID]] = None,
    until: Optional[date] = None,
    count_sale_day: bool = False,
) -> dict:
    """Get portfolio trend data for stacked area chart.
    Returns asset metadata + pivoted trend with fill-forward values.
    Sold assets are included so their pre-sell history still contributes
    to the historical total; their contribution drops to 0 on sell_date,
    the day `held_on` stops counting them, so the chart's Total matches
    the asset list and the dashboard.

    `count_sale_day` keeps the holding on sell_date at its sell_price and
    drops it the day after. The performance and invested series need that:
    they book the proceeds as an outflow the day after the sale.

    `until` leaves out values dated after it, so a valuation or trade dated
    ahead does not draw a point past that day and the last row matches the
    holdings' value on it. The chart passes today; the invested service
    leaves it unset and still sees entries dated ahead.

    It also ends on that day while any holding is still held, each at its last
    known value and that day's exchange rate: a price is stored on the trading
    day it is from (ADR 0104), so before a market opens and on closed days no
    holding may have a value dated today. A portfolio valued on one day only
    keeps that single point, since there is no period to draw or measure yet.

    `primary_currency` lets callers request a specific reporting currency.
    Otherwise `user_id` resolves the user's display currency, with the app
    default as the final fallback.
    """
    query = select(Asset).where(
        Asset.workspace_id == workspace_id,
        counts_in_history(),
    )
    if asset_group_ids is not None:
        if not asset_group_ids:
            return {"assets": [], "trend": [], "total": 0.0}
        query = query.where(Asset.group_id.in_(asset_group_ids))
    # A custom performance scope is the union of complete wallets and
    # individually selected holdings. The collection filter above remains an
    # independent intersection, so IDs outside the active collection (or
    # workspace) can never leak into the result.
    if selected_asset_group_ids is not None or asset_ids is not None:
        selection_filters = []
        if selected_asset_group_ids:
            selection_filters.append(Asset.group_id.in_(selected_asset_group_ids))
        if asset_ids:
            selection_filters.append(Asset.id.in_(asset_ids))
        if not selection_filters:
            return {"assets": [], "trend": [], "total": 0.0}
        query = query.where(or_(*selection_filters))
    result = await session.execute(query.order_by(*_LIST_ORDER))
    active_assets = list(result.scalars().all())

    if not active_assets:
        return {"assets": [], "trend": [], "total": 0.0}

    if primary_currency is None:
        user = await session.get(User, user_id) if user_id is not None else None
        primary_currency = user.primary_currency if user else get_settings().default_currency

    # Assets whose currency has no resolvable FX rate cannot be expressed in
    # the primary currency. Excluding them keeps the chart's total honest
    # instead of summing raw foreign amounts at a fake 1:1 rate (issue
    # #574); the holdings table still shows them in their original currency
    # flagged as unconverted.
    # One lookup per distinct currency: a missing rate can trigger a
    # provider sync, which must not repeat for every asset in it.
    convertible_currencies = {primary_currency}
    for currency in {asset.currency for asset in active_assets} - {primary_currency}:
        if await has_rate(session, currency, primary_currency):
            convertible_currencies.add(currency)
    convertible_assets = [
        asset for asset in active_assets if asset.currency in convertible_currencies
    ]
    if not convertible_assets:
        return {"assets": [], "trend": [], "total": 0.0}
    active_assets = convertible_assets

    values_map = await _load_asset_native_values(session, active_assets, use_gross=use_gross_values)

    asset_meta: list[dict[str, Any]] = []
    asset_currency: dict[str, str] = {}
    drop_on_by_aid: dict[str, date] = {}
    all_dates: set[date] = set()
    today = app_today()
    # The last day the trend may reach: a sale after it has not happened
    # yet as far as this trend is concerned.
    cutoff = min(today, until) if until else today

    for asset in active_assets:
        aid = str(asset.id)
        asset_meta.append({
            "id": aid,
            "name": asset.name,
            "display_name": asset.display_name,
            "type": asset.type,
            "group_id": str(asset.group_id) if asset.group_id else None,
        })
        asset_currency[aid] = asset.currency

        vals = values_map[aid]
        if until is not None:
            vals = [(d, v) for d, v in vals if d <= until]
            values_map[aid] = vals
        had_values = bool(vals)

        # A sale dated after the cutoff has not happened yet as far as this
        # trend is concerned: the holding keeps its current value until then.
        sell_date = asset.sell_date if asset.sell_date is not None and asset.sell_date <= cutoff else None
        if sell_date is not None:
            if count_sale_day:
                # The sale price is the terminal value on sell_date, so the
                # chart reflects the realized value before dropping to 0.
                drop_on = sell_date + timedelta(days=1)
                if asset.sell_price is not None:
                    vals = [(d, v) for d, v in vals if d <= sell_date]
                    if not vals or vals[-1][0] != sell_date:
                        vals.append((sell_date, float(asset.sell_price)))
            else:
                drop_on = sell_date
                vals = [(d, v) for d, v in vals if d < sell_date]
            values_map[aid] = vals
            drop_on_by_aid[aid] = drop_on

        for d, _ in vals:
            all_dates.add(d)
        # The drop to 0 needs a point of its own; without one the last row,
        # and so the total, still counts the sold asset. A holding whose only
        # valuation fell on its sale day still marks that day, so the rest of
        # the portfolio is converted at its rate. With `count_sale_day` the
        # sale day is a point even when the drop falls past the cutoff: a sale
        # made today takes its proceeds at today's rate, not yesterday's.
        if (vals or had_values) and aid in drop_on_by_aid:
            if drop_on_by_aid[aid] <= cutoff:
                all_dates.add(drop_on_by_aid[aid])
            if count_sale_day:
                all_dates.add(cast(date, sell_date))

    if not all_dates:
        return {"assets": asset_meta, "trend": [], "total": 0.0}

    if until is not None and len(all_dates) > 1 and any(vals and aid not in drop_on_by_aid for aid, vals in values_map.items()):
        all_dates.add(until)
    sorted_dates = sorted(all_dates)

    # Build lookup: aid -> {date: value}
    value_lookup: dict[str, dict[date, float]] = {}
    first_date: dict[str, date] = {}
    for aid in [a["id"] for a in asset_meta]:
        value_lookup[aid] = dict(values_map[aid])
        if values_map[aid]:
            first_date[aid] = values_map[aid][0][0]

    # Build trend with fill-forward; 0 before first date (for stacking).
    # Each native-currency amount is converted at the display date `d` so that
    # fill-forwarded values reflect current FX rates — consistent with
    # get_asset_values_at(as_of_date=d).
    # One series read per currency instead of several lookups per point.
    rates = DatedRateBook(session)
    trend = []
    last_known: dict[str, float] = {}  # native currency amounts
    for aid in [a["id"] for a in asset_meta]:
        last_known[aid] = 0.0

    for d in sorted_dates:
        row: dict[str, object] = {"date": d.isoformat()}
        date_total = Decimal("0")
        for aid in [a["id"] for a in asset_meta]:
            if d in value_lookup[aid]:
                last_known[aid] = value_lookup[aid][d]
            # Use 0 before asset exists (stacking needs numeric values)
            if aid in first_date and d >= first_date[aid]:
                native = last_known[aid]
            else:
                native = 0.0
            # Once sold, the asset has been liquidated — drop to 0 so it
            # stops contributing to the portfolio total going forward.
            if aid in drop_on_by_aid and d >= drop_on_by_aid[aid]:
                native = 0.0
                last_known[aid] = 0.0

            # Convert native amount to primary currency at this display date
            currency = asset_currency[aid]
            if native != 0.0 and currency != primary_currency:
                converted, _ = await rates.convert(
                    Decimal(str(native)), currency, primary_currency, d,
                    decimals=ASSET_PRICE_DECIMALS,
                )
                val = converted
            else:
                val = Decimal(str(native))

            # Each series point is shown in monetary decimals, but the total
            # sums the unrounded values so sub-cent holdings still add up.
            row[aid] = round(float(val), 2)
            date_total += val
        row["_total"] = float(date_total.quantize(Decimal("0.01")))
        trend.append(row)

    # The header total matches the last row's _total — both use the same
    # per-display-date conversion so no second conversion is needed.
    total: float = cast(float, trend[-1]["_total"]) if trend else 0.0

    return {"assets": asset_meta, "trend": trend, "total": round(total, 2)}


def held_on(as_of_date: Optional[date] = None):
    """Filter for assets held on `as_of_date` (today when left out).

    An asset sold after that date was still held on it, so it counts: a past
    snapshot includes it, and a sale scheduled for a future date only takes
    the holding out from that date on. From the sale day on it is left out:
    by then the proceeds are usually recorded in an account. `is_sold` is the
    same rule for one asset.
    """
    on = as_of_date if as_of_date is not None else app_today()
    return or_(Asset.sell_date.is_(None), Asset.sell_date > on)


def counts_in_history():
    """Filter for assets that still shape past totals: not archived, or sold.

    Archiving hides a holding from the current list; it must not rewrite the
    months it was held. An archived asset whose sale date has come (the sync
    sets it when the provider stops sending a holding) keeps its history up
    to that date, where `held_on` drops it. An archived asset with no sale
    date stays out everywhere.
    """
    return or_(
        Asset.is_archived == False,
        and_(Asset.sell_date.is_not(None), Asset.sell_date <= app_today()),
    )


def is_sold(asset: Asset, today: Optional[date] = None) -> bool:
    """Whether the asset's sale date has come (today when left out).

    A sale dated in the future leaves the asset held until then, the same
    rule `held_on` applies to queries.
    """
    on = today if today is not None else app_today()
    return asset.sell_date is not None and asset.sell_date <= on


async def get_asset_values_at(
    session: AsyncSession,
    scope_id: uuid.UUID,
    as_of_date: Optional[date] = None,
    primary_currency: Optional[str] = None,
    *,
    by_workspace: bool = False,
    group_ids: Optional[list[uuid.UUID]] = None,
) -> tuple[dict[str, float], float]:
    """Return (per_currency_totals, primary_total) for all active assets.

    `scope_id` is a workspace_id when `by_workspace=True` (preferred for
    multi-tenant code paths), otherwise treated as a legacy user_id
    filter. Both branches leave out archived assets, except sold ones for
    the dates before their sale (`counts_in_history`).

    - as_of_date=None: uses live prices (current view); assets whose sale
      date has come are left out, and a sale dated later still counts.
    - as_of_date set: uses the latest AssetValue on or before that date,
      falling back to purchase_price only if the asset existed by that date.
      An asset sold after that date was still held on it and counts, the
      same way the portfolio trend keeps its pre-sale history (#120).
    - primary_currency=None: primary_total is 0.0.
    """
    scope_filter = (
        Asset.workspace_id == scope_id if by_workspace else Asset.user_id == scope_id
    )
    # `group_ids` restricts to assets in a Collection's wallets (issue #105).
    # An empty list means "no wallets in this collection" → no assets.
    if group_ids is not None and len(group_ids) == 0:
        return {}, 0.0
    stmt = select(Asset).where(
        scope_filter,
        counts_in_history(),
        held_on(as_of_date),
    )
    if group_ids:
        stmt = stmt.where(Asset.group_id.in_(group_ids))
    result = await session.execute(stmt)
    assets = list(result.scalars().all())

    totals: dict[str, float] = {}
    primary_total = 0.0

    if as_of_date is not None:
        values_map = await _load_asset_native_values(session, assets, up_to_date=as_of_date)

    for asset in assets:
        if as_of_date is not None:
            amount: Optional[float] = _fill_forward_at(asset, values_map[str(asset.id)], as_of_date)
        else:
            latest = await _get_latest_value(session, asset.id)
            amount = _compute_current_value(asset, latest)

        if not amount:
            continue

        totals[asset.currency] = totals.get(asset.currency, 0.0) + amount

        if primary_currency is not None:
            converted, _ = await convert(
                session, Decimal(str(amount)), asset.currency, primary_currency, as_of_date,
                decimals=ASSET_PRICE_DECIMALS,
            )
            primary_total += float(converted)

    return totals, primary_total


# ============================================================================
# Market-price refresh
# ============================================================================


# How far back a price's own day may be and still be stored on it. Longer than
# any market holiday: past it the symbol stopped trading (or the holding was
# just linked to one that had), and its last price says nothing about the
# values stored since.
_CLOSE_DAY_REACH = timedelta(days=14)
# One step of `asset_values.amount`: a smaller difference is rounding.
_VALUE_STEP = Decimal("0.000001")


def _is_older_close(asset: Asset, close: LatestClose) -> bool:
    """Whether a price is from an earlier day than the one the holding has.

    A source can drop a day it had already given. Such a price changes
    nothing, and a move back to it is not a jump to look for a split in.

    A close from before the market opened on a split's day counts as that day's
    (`LatestClose.split_on`), but not over another price the day already has:
    the two refreshes cache their prices apart, so one can still have it after
    the other stored the day's own.
    """
    on, known_on = close.units_on, asset.last_price_on
    if on is None or known_on is None:
        return False
    if on != known_on or close.split_on is None or asset.last_price is None:
        return on < known_on
    # The stored price is rounded, the source's is not. While the broker's value
    # replaces a stalled quote, the quote is the one to compare (ADR 0107).
    held = stalled_quote.in_use(asset)
    known = held.quote if held is not None else asset.last_price
    return round(close.price, ASSET_PRICE_DECIMALS) != round(known, ASSET_PRICE_DECIMALS)


async def _apply_price_to_asset(
    session: AsyncSession,
    asset: Asset,
    quote: Decimal,
    *,
    activity: QuoteActivity = QuoteActivity(),
    price_on: Optional[date] = None,
    today: Optional[date] = None,
    ledger: Sequence[LedgerRecord] = (),
) -> None:
    """Update the cached price and store it on the trading day it is from (ADR 0104).

    The price is the quote's, or the broker's for a synced holding whose
    quote stopped moving (ADR 0107).

    Shared by the single-asset and batch refresh paths so both behave
    identically: price + timestamp get stamped; the day's value gets
    inserted or overwritten so running the task multiple times per day
    doesn't pile up duplicate rows.

    The caller leaves out a price older than the holding's (`_is_older_close`).

    Three prices are stored as today's: one whose provider can't say its day
    (`price_on` None), one from an exchange already on the next day, since
    nothing is stored ahead of the holder's calendar, and one older than
    `_CLOSE_DAY_REACH`. `today` is the date in the holding's workspace, for
    the sweep, which runs outside any. `ledger` is the holding's trades.
    """
    today = today or app_today()
    known_on = asset.last_price_on
    last_price = asset.last_price
    was_brokers = stalled_quote.in_use(asset) is not None
    new_price = stalled_quote.price_in_use(asset, quote, activity, today=today)
    asset.last_price = new_price
    asset.last_price_at = datetime.now(timezone.utc)
    # A price with no day keeps the last day known, so an older close is still
    # told from a newer one.
    asset.last_price_on = price_on or known_on
    if stalled_quote.in_use(asset) is not None:
        # The broker's value is today's, as a sync stores it, never the day's
        # of the quote it replaces.
        price_on = None
    if price_on is None or price_on >= today or today - price_on > _CLOSE_DAY_REACH:
        await upsert_today_value(session, asset, new_price, value_date=today)
    else:
        await _store_earlier_close(
            session, asset, new_price, price_on, today, last_price, known_on, ledger, was_brokers=was_brokers
        )


async def _store_earlier_close(
    session: AsyncSession,
    asset: Asset,
    price: Decimal,
    on: date,
    today: date,
    last_price: Optional[Decimal],
    known_on: Optional[date],
    ledger: Sequence[LedgerRecord],
    *,
    was_brokers: bool = False,
) -> None:
    """Store a close from `on`, a day before today, at the units held on it.

    A day after `on` stored at the last price known (a trade or a bank sync
    did it) carries this close instead, at its own units. One at another price
    has its own close, which the source no longer gives. So has every day when
    `last_price` is not from `known_on`: that day unknown, or a price with no
    day stored since under the day it was fetched. When the market comes back
    to a holding on its broker's value (`was_brokers`), every such day carries
    the close, since none had one of its own (ADR 0107). On days
    before today, a value entered by hand or reported by a provider is never
    touched.

    Today is stored only when the latest value is not what the holding is
    worth now: units traded since the close, or a day valued by hand.
    """
    since = asset.market_priced_since
    # Units x price points only: a purchase-date placeholder has no price, and
    # a provider's own balance comes without a price, with its gross, or from
    # before the holding was linked to its ticker.
    is_priced = and_(
        AssetValue.source == "sync",
        AssetValue.price.is_not(None),
        AssetValue.gross_amount.is_(None),
        *([AssetValue.date >= since] if since is not None else []),
    )
    # From the last market-priced point up to the close's day.
    start = (
        select(func.max(AssetValue.date))
        .where(AssetValue.asset_id == asset.id, is_priced, AssetValue.date <= on)
        .scalar_subquery()
    )
    points = list(
        (
            await session.execute(
                select(AssetValue)
                .where(
                    AssetValue.asset_id == asset.id,
                    reported_values(),
                    AssetValue.date >= func.coalesce(start, on),
                    AssetValue.date <= today,
                )
                .order_by(desc(AssetValue.date), desc(AssetValue.id))
            )
        ).scalars()
    )
    priced = [
        p for p in points
        if p.source == "sync" and p.price is not None and p.gross_amount is None
        and (since is None or p.date >= since)
    ]

    carrying = [p for p in priced if on < p.date < today and (was_brokers or p.price == last_price)]
    if carrying and not was_brokers and (
        known_on is None
        or await session.scalar(
            select(AssetValue.id)
            .where(
                AssetValue.asset_id == asset.id, is_priced, AssetValue.date == known_on,
                AssetValue.price != last_price,
            )
            .limit(1)
        )
    ):
        carrying = []
    for point in priced:
        if point.date == on or point in carrying:
            units = _units_held_on(asset, point.date, priced, ledger, price)
            amount = _bounded_units_value(asset, units, price)
            if amount is not None:
                point.amount = amount
                point.price = price

    latest = next((p for p in points if p.date >= on), None)
    latest_amount = latest.amount if latest is not None else None
    if not any(p.date == on for p in points):
        units = _units_held_on(asset, on, priced, ledger, price)
        amount = _bounded_units_value(asset, units, price) if units else None
        if amount is not None:
            session.add(
                AssetValue(
                    asset_id=asset.id, workspace_id=asset.workspace_id, amount=amount, price=price, date=on,
                    source="sync",
                )
            )
            if latest is None:
                latest_amount = amount

    worth_now = _bounded_units_value(asset, asset.units, price)
    if worth_now is not None and (latest_amount is None or abs(latest_amount - worth_now) > _VALUE_STEP):
        await upsert_today_value(session, asset, price, value_date=today)


def _units_held_on(
    asset: Asset, day: date, priced: Sequence[AssetValue], ledger: Sequence[LedgerRecord], price: Decimal
) -> Optional[Decimal]:
    """Units of a market-priced holding at the end of `day`, None when unknown.

    From its trades when they explain what it holds. Otherwise from its stored
    points (`priced`, newest first): the day's own, or the last one before it
    when the units have not changed since. A bank can report a split's units a
    day late: when the day's new `price` jumps from its stored one and today's
    units take the jump back, they are the day's too.
    """
    before = next((point for point in priced if point.date <= day), None)
    has_trades = any(kind != "split" for _, kind, *_ in ledger)
    if asset.connection_id is None and has_trades:
        return max(_ledger_units(ledger, day), Decimal("0"))
    if before is None or before.price is None:
        # Nothing before the first point of a synced holding: its connection
        # had not reported it yet.
        return None
    # The bank valued the day, so trades that all come later don't say what it
    # held then: a date typed on a synced holding can be late (ADR 0101).
    bought = any(kind == "buy" and d <= day for d, kind, *_ in ledger)
    if bought and _ledger_adds_up(asset, ledger):
        return max(_ledger_units(ledger, day), Decimal("0"))
    if any(kind == "split" and d >= before.date for d, kind, *_ in ledger):
        return None
    if asset.units is not None:
        # The stored price is rounded, so units read back from it are not
        # exact: today's count is, when the point agrees with it.
        units = Decimal(str(asset.units))
        rounding = Decimal(1).scaleb(-ASSET_PRICE_DECIMALS) * (units + 1) / 2

        def held_then(point: AssetValue) -> bool:
            return point.price is not None and abs(point.amount - point.price * units) <= rounding

        # A day with no point also needs every later one to agree: units that
        # changed and came back leave it unknown.
        if held_then(before) and (
            before.date == day or all(held_then(p) for p in priced if p.date > day)
        ):
            return units
        if (
            before.date == day
            and asset_split_detection.is_jump(before.price, price)
            # The units moved like a split's too, and the day keeps its worth
            # within 10%: a small trade after a real move is not a split.
            and asset_split_detection.is_jump(before.amount / before.price, units)
            and abs(before.amount - price * units) <= before.amount / 10
        ):
            return units
    return before.amount / before.price if before.date == day and before.price > 0 else None


def _bounded_units_value(asset: Asset, units: Optional[Decimal], price: Decimal) -> Optional[Decimal]:
    """units × price, None when the units are unknown or the column can't hold it (issue #642)."""
    if units is None:
        return None
    try:
        return bounded_asset_value(price * Decimal(str(units)))
    except MoneyOutOfRange as exc:
        logger.warning("Not storing a value for asset %s (units × price): %s", asset.id, exc)
        return None


async def upsert_today_value(
    session: AsyncSession, asset: Asset, price: Decimal, *, value_date: date | None = None
) -> None:
    """Rewrite today's AssetValue as units × price.

    Leaves `last_price` and `last_price_at` alone, so a change of quantity
    doesn't pass for a new quote.

    A quote and a quantity each fit the column while their product does not,
    and this runs from the price sweep as well as from the routes: the row
    keeps the value it had and the move is logged, instead of the whole sync
    failing at flush with a raw database error (issue #642).

    An open synced holding whose provider reports zero units is worth zero
    today, so its point is written too: otherwise linking a ticker would leave
    the provider's balance under a holding shown as 0.
    """
    open_at_zero = asset.units == 0 and asset.connection_id is not None and asset.sell_date is None
    if asset.units is None or asset.units < 0 or (asset.units == 0 and not open_at_zero):
        return

    today = value_date or app_today()
    new_amount = _bounded_units_value(asset, asset.units, price)
    if new_amount is None:
        return
    query = select(AssetValue).where(AssetValue.asset_id == asset.id, AssetValue.date == today)
    if asset.connection_id is not None:
        # A synced holding keeps one sync point per day next to any manual
        # valuation of the same day. Only the sync point is rewritten: taking
        # the manual one and relabelling it would leave two sync points, and
        # the next sync's daily lookup would fail on them.
        query = query.where(AssetValue.source == "sync")
    existing = await session.execute(query.order_by(desc(AssetValue.id)).limit(1))
    today_value = existing.scalar_one_or_none()
    if today_value is not None:
        today_value.amount = new_amount
        today_value.price = price
        today_value.source = "sync"
        if asset.connection_id is not None:
            # The sync stored the provider's gross next to its own balance;
            # units × price is another figure, so that gross no longer applies.
            today_value.gross_amount = None
    else:
        session.add(
            AssetValue(
                asset_id=asset.id,
                amount=new_amount,
                price=price,
                date=today,
                source="sync",
            )
        )


class TickerLinkError(Exception):
    """A ticker could not be linked to a holding.

    `code` is stable so the API and the sync can tell the cases apart:
    "not_found" (no quote for the symbol) or "currency_mismatch" (the symbol
    trades in another currency than the holding, so it is a different
    instrument and pricing the holding with it would be wrong).
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


async def _reload_locked(session: AsyncSession, asset: Asset) -> None:
    """Re-read the holding as stored now and hold its row until the commit.

    For a write that follows a quote lookup or competes with a sync: the copy
    loaded before can miss a link, an unlink or a sync committed since.
    Changes pending in this session are flushed first, so they are kept.
    """
    await session.flush()
    await session.refresh(asset, with_for_update=True)


async def link_market_ticker(
    session: AsyncSession,
    asset: Asset,
    ticker: str,
    *,
    keep_existing: bool = False,
    market_provider: Optional[MarketPriceProvider] = None,
) -> None:
    """Price a holding from the market under `ticker`.

    Used for provider-synced holdings: the provider keeps owning the
    position (units), while the quote supplies the price, the logo and the
    daily refresh, exactly like a manually added ticker holding. The symbol
    is validated before anything is written, so a failed link leaves the
    asset untouched.

    `keep_existing` is for the sync: a ticker stored while the quote was being
    looked up is the person's choice, and it stays.

    Raises TickerLinkError when the symbol has no quote or trades in another
    currency, and lets MarketPriceRateLimitedError through so callers can
    back off.
    """
    symbol = ticker.strip().upper()
    if not symbol:
        raise TickerLinkError("not_found", "Empty ticker")
    provider = market_provider or get_market_price_provider()
    quote = await provider.get_quote(symbol)
    if quote is None or quote.price is None:
        raise TickerLinkError("not_found", f"No quote found for {symbol}")
    await _reload_locked(session, asset)
    if keep_existing and asset.ticker:
        return
    if (quote.currency or "").upper() != (asset.currency or "").upper():
        raise TickerLinkError(
            "currency_mismatch",
            f"{symbol} trades in {quote.currency}, the holding is in {asset.currency}",
        )

    await _retain_provider_value(session, asset)
    stalled_quote.retain_unit_value(asset)
    if asset.valuation_method != "market_price" or asset.ticker != symbol:
        stalled_quote.clear(asset)
    asset.ticker = symbol
    asset.ticker_exchange = quote.exchange
    asset.valuation_method = "market_price"
    # A re-link to another symbol must not keep the previous company's logo.
    asset.logo_url = quote.logo_url
    # Its units may be gone, so the quote waits for the bank to report the
    # holding again (ADR 0106). Read after the lock: a sync can mark it while
    # the symbol is looked up.
    held_back = withdrawal_unconfirmed(asset)
    if not held_back:
        await _apply_price_to_asset(session, asset, Decimal(str(quote.price)), activity=quote.activity)
    # Stored under today, the first day the market prices the holding: the
    # days before it are the provider's (ADR 0104). With the quote held back,
    # the day of another symbol's price must not keep this one's closes out.
    asset.last_price_on = None if held_back else quote.units_on
    asset.market_priced_since = app_today()
    await session.flush()


async def _retain_provider_value(session: AsyncSession, asset: Asset) -> None:
    """Keep a synced holding's provider value before a link reprices it.

    The sync stores the provider's figure under PROVIDER_VALUE_METADATA_KEY,
    but a holding last synced before that key existed has none, and the link
    is about to overwrite today's point with units x quote. While the holding
    is still provider-valued, its latest synced point is the provider's
    figure, so it is kept there for unlink_market_ticker. Only synced points
    count: a manual valuation added since would otherwise come back on
    unlink labelled as the provider's. The next sync replaces it with a
    fresh one.
    """
    if asset.connection_id is None or asset.valuation_method == "market_price":
        return
    metadata = asset.external_metadata or {}
    if metadata.get(PROVIDER_VALUE_METADATA_KEY) is not None:
        return
    latest = await session.execute(
        select(AssetValue.amount)
        .where(AssetValue.asset_id == asset.id, AssetValue.source == "sync")
        .order_by(desc(AssetValue.date), desc(AssetValue.id))
        .limit(1)
    )
    amount = latest.scalar_one_or_none()
    if amount is None:
        return
    # A new dict, so the JSON column registers the change.
    asset.external_metadata = {**metadata, PROVIDER_VALUE_METADATA_KEY: str(amount)}


async def unlink_market_ticker(session: AsyncSession, asset: Asset) -> None:
    """Return a synced holding to the value its provider reports.

    Undoes link_market_ticker (by hand or by the sync): the holding stops
    being priced as units × quote and drops out of the daily price refresh.
    The ticker itself stays on the asset as a label, which is also what keeps
    the sync from linking it again (_QuotableTickerLinker skips any asset
    with a ticker); linking a ticker by hand prices it from the market again.

    Today's point is put back to the provider's last reported value right
    away, without its per-share price, so the chart and the header show the
    provider's figure before the next sync. A provider value the column cannot
    hold was never stored by the sync either, so today's point is left as it
    is. A no-op for a holding that is not market-priced.
    """
    await _reload_locked(session, asset)
    if asset.valuation_method != "market_price":
        return
    asset.valuation_method = "manual"
    stalled_quote.clear(asset)
    asset.last_price = None
    asset.last_price_at = None
    asset.last_price_on = None
    asset.market_priced_since = None

    raw = (asset.external_metadata or {}).get(PROVIDER_VALUE_METADATA_KEY)
    try:
        provider_value = bounded_asset_value(Decimal(str(raw))) if raw is not None else None
    except (ArithmeticError, ValueError):
        provider_value = None
    if provider_value is not None:
        today = app_today()
        # Today's sync point only: a manual valuation of the same day stays
        # as the person entered it (see upsert_today_value).
        existing = await session.execute(
            select(AssetValue).where(
                AssetValue.asset_id == asset.id,
                AssetValue.date == today,
                AssetValue.source == "sync",
            )
        )
        today_value = existing.scalar_one_or_none()
        if today_value is not None:
            today_value.amount = provider_value
            today_value.price = None
        else:
            session.add(
                AssetValue(
                    asset_id=asset.id, amount=provider_value, price=None, date=today, source="sync"
                )
            )
    await session.flush()


async def _traded_assets(session: AsyncSession, asset_ids: list[uuid.UUID]) -> set[uuid.UUID]:
    """The holdings among ``asset_ids`` with at least one trade, in one query."""
    if not asset_ids:
        return set()
    rows = await session.execute(
        select(AssetTransaction.asset_id).where(AssetTransaction.asset_id.in_(asset_ids)).distinct()
    )
    return set(rows.scalars().all())


async def _split_histories(
    session: AsyncSession,
    provider: MarketPriceProvider,
    assets: Sequence[Asset],
    prices: dict[uuid.UUID, Decimal],
) -> dict[str, DailyCloses]:
    """Daily closes and splits, by upper-case ticker, for the holdings whose
    new price is a jump from the stored one (ADR 0103).

    Asked once per ticker, from the earliest stored price among its holdings,
    and only for a holding with trades: with none, nothing was held for a
    split to apply to. Nothing is locked yet; a failed or rate-limited
    answer leaves the ticker out and the refresh goes on.
    """
    flagged = [
        asset
        for asset in assets
        if asset.id in prices
        and asset_split_detection.eligible(asset, provider)
        and asset_split_detection.is_jump(Decimal(str(asset.last_price)), prices[asset.id])
    ]
    traded = await _traded_assets(session, [asset.id for asset in flagged])
    earliest: dict[str, date] = {}
    for asset in flagged:
        before_on = asset_split_detection.quoted_on(asset)
        if asset.id in traded and asset.ticker and before_on is not None:
            key = asset.ticker.upper()
            earliest[key] = min(before_on, earliest.get(key, before_on))
    histories: dict[str, DailyCloses] = {}
    today = app_today()
    for ticker, before_on in earliest.items():
        history = await asset_split_detection.fetch_history(provider, ticker, before_on, today)
        if history is not None:
            histories[ticker] = history
    return histories


async def refresh_market_price_asset(
    session: AsyncSession,
    asset: Asset,
    *,
    market_provider: Optional[MarketPriceProvider] = None,
) -> bool:
    """Re-quote a single market-priced asset and update its cached price.

    Returns True when the holding has the latest price, False otherwise (no quote
    available, stale price unchanged, missing fields, a holding linked to
    another ticker or unlinked during the lookup, or one whose withdrawal is
    unconfirmed: that one keeps its last value, ADR 0106).
    """
    if asset.valuation_method != "market_price" or not asset.ticker:
        return False
    if withdrawal_unconfirmed(asset):
        return False
    ticker = asset.ticker

    provider = market_provider or get_market_price_provider()
    try:
        quote = await provider.get_quote(asset.ticker)
    except MarketPriceRateLimitedError:
        # Let the scheduler see this explicitly so it can back off globally.
        raise
    except Exception as e:
        logger.warning("Market price refresh failed for %s: %s", asset.ticker, e)
        return False

    if quote is None or quote.price is None:
        return False

    # On a split day, before the market opens, the quote is the previous
    # session's close per pre-split unit, and it would be multiplied by the
    # units after the split (issue #1357). One that doesn't say its trading
    # day asks for the latest close's, and waits for one from the split day
    # on, as the batch refresh does.
    split_on = (await _last_split_dates(session, {asset.id: app_today()})).get(asset.id)
    close = LatestClose(Decimal(str(quote.price)), quote.price_on, quote.split_on, quote.activity)
    if split_on is not None and close.on is not None:
        if close.on < split_on:
            return await _has_price_since(session, asset, ticker, split_on)
    elif split_on is not None and quote_may_predate_split(asset.last_price_at, split_on):
        try:
            closes = await provider.get_latest_closes([asset.ticker])
        except MarketPriceRateLimitedError:
            raise
        except Exception as e:
            logger.warning("Latest close lookup failed for %s: %s", asset.ticker, e)
            return False
        dated = closes.get(asset.ticker.upper())
        if dated is None or dated.on is None:
            return False
        if dated.on < split_on:
            return await _has_price_since(session, asset, ticker, split_on)
        # The validated close carries both the trading day and the price that
        # belongs to it. Keeping the live quote's price here would pair an
        # undated, possibly pre-split quote with a post-split close date.
        close = dated
    price = close.price

    # Before the lock: a split suggestion needs the symbol's history, and the
    # market source is never asked while the holding is held. A quote in
    # another currency than the holding's says nothing about its units.
    history: Optional[DailyCloses] = None
    if quote.currency == asset.currency and not _is_older_close(asset, close):
        history = (await _split_histories(session, provider, [asset], {asset.id: price})).get(
            ticker.upper()
        )

    await _reload_locked(session, asset)
    if asset.valuation_method != "market_price" or asset.ticker != ticker:
        return False
    if withdrawal_unconfirmed(asset):
        return False
    # One that already has a newer price has nothing to update, and nothing failed.
    if not _is_older_close(asset, close):
        if quote.currency == asset.currency:
            await asset_split_detection.record_jump(session, asset, price, close.units_on, history)
        ledger = (await _load_ledgers(session, [asset.id])).get(asset.id, [])
        await _apply_price_to_asset(
            session, asset, price, activity=close.activity, price_on=close.units_on, ledger=ledger
        )
    # Opportunistic logo backfill: assets created before Brandfetch was
    # configured have no logo_url. On the next single-asset refresh (which
    # goes through the full get_quote → website lookup), stamp it in.
    # The batch refresh path doesn't have website info so it leaves logos
    # alone; manual refreshes and creates cover the fill-in.
    if not asset.logo_url and quote.logo_url:
        asset.logo_url = quote.logo_url
    await session.flush()
    return True


async def _has_price_since(session: AsyncSession, asset: Asset, ticker: str, split_on: date) -> bool:
    """Whether the holding already has a price from its split's day on.

    An older quote then has nothing to update, and nothing failed. The row is
    read again: it can have changed during the lookup.
    """
    await _reload_locked(session, asset)
    if asset.valuation_method != "market_price" or asset.ticker != ticker:
        return False
    if withdrawal_unconfirmed(asset):
        return False
    return asset.last_price_on is not None and asset.last_price_on >= split_on


def quote_may_predate_split(last_price_at: Optional[datetime], split_on: Optional[date]) -> bool:
    """Whether a price quoted at ``last_price_at`` can be per pre-split unit.

    A quote taken on the split day itself counts: before the market opens it
    is still the previous session's close, and the time it was taken doesn't
    tell which session it came from.
    """
    if split_on is None:
        return False
    if last_price_at is None:
        # Never quoted: only a split dated today leaves the latest close
        # possibly from before it.
        return split_on >= app_today()
    if last_price_at.tzinfo is None:
        last_price_at = last_price_at.replace(tzinfo=timezone.utc)
    return split_on >= last_price_at.astimezone(app_timezone()).date()


async def _load_ledgers(
    session: AsyncSession, asset_ids: list[uuid.UUID]
) -> dict[uuid.UUID, list[LedgerRecord]]:
    """Every trade and split of each holding, in the order recorded, in one query."""
    ledgers: dict[uuid.UUID, list[LedgerRecord]] = {}
    if not asset_ids:
        return ledgers
    rows = await session.execute(
        select(
            AssetTransaction.asset_id, AssetTransaction.date, AssetTransaction.kind, AssetTransaction.quantity,
            AssetTransaction.old_units, AssetTransaction.new_units, AssetTransaction.legacy_quantity_precision,
        )
        .where(AssetTransaction.asset_id.in_(asset_ids))
        .order_by(AssetTransaction.date, AssetTransaction.created_at, AssetTransaction.id)
    )
    for aid, d, kind, quantity, old_units, new_units, legacy in rows.all():
        ledgers.setdefault(aid, []).append((d, kind, quantity, old_units, new_units, bool(legacy)))
    return ledgers


async def _last_split_dates(
    session: AsyncSession, todays: dict[uuid.UUID, date]
) -> dict[uuid.UUID, date]:
    """Date of each holding's latest split up to its own today (`todays`), in one query."""
    if not todays:
        return {}
    rows = await session.execute(
        select(AssetTransaction.asset_id, AssetTransaction.date)
        .where(
            AssetTransaction.asset_id.in_(list(todays)),
            AssetTransaction.kind == "split",
        )
        .order_by(AssetTransaction.date)
    )
    return {aid: d for aid, d in rows.all() if d <= todays[aid]}


async def _workspace_todays(
    session: AsyncSession, workspace_ids: set[uuid.UUID]
) -> dict[uuid.UUID, date]:
    """Today's date in each workspace's own calendar, in one query."""
    if not workspace_ids:
        return {}
    rows = await session.execute(
        select(Workspace.id, Workspace.timezone).where(Workspace.id.in_(workspace_ids))
    )
    return {wid: today_in(workspace_timezone(name)) for wid, name in rows.all()}


async def refresh_all_market_prices(
    session: AsyncSession,
    *,
    market_provider: Optional[MarketPriceProvider] = None,
    workspace_id: Optional[uuid.UUID] = None,
) -> dict[str, int]:
    """Refresh every non-archived market-priced asset in the database.

    Uses the provider's batch ``get_latest_closes`` when possible, which
    reads closes other workspaces already fetched from the shared cache and
    downloads only the rest. Falls back silently to per-asset refresh
    if the batch returns nothing (provider without bulk support, or a hard
    failure on Yahoo's end). Each price is stored on the trading day it is
    from, not on the day the refresh runs (ADR 0104). A close from before the
    holding's latest recorded split is skipped, not stored. A holding whose
    withdrawal is unconfirmed keeps its last value (ADR 0106).

    ``workspace_id`` narrows the sweep to one workspace. The scheduled task
    leaves it out (it really does mean every user); the manual refresh
    endpoint passes it so a user's click never reaches another workspace's
    rows (ADR 0002).

    Returns a summary counting successes, skips, and rate-limit halts —
    surfaced as the Celery task's return payload for observability.
    """
    conditions = [
        Asset.valuation_method == "market_price",
        Asset.is_archived == False,
        # A sale dated in the future leaves the holding priced until then, in
        # its own workspace's calendar. The scheduled sweep runs outside any
        # workspace, and two calendars sit at most two days apart, so the
        # query keeps every sale that may still be ahead somewhere and each
        # holding is then held to its workspace's date below.
        held_on(app_today() - timedelta(days=2)),
        Asset.ticker.isnot(None),
        in_active_workspace(Asset.workspace_id),
    ]
    if workspace_id is not None:
        conditions.append(Asset.workspace_id == workspace_id)

    result = await session.execute(select(Asset).where(*conditions))
    assets = list(result.scalars().all())
    todays = await _workspace_todays(session, {asset.workspace_id for asset in assets})
    assets = [
        a
        for a in assets
        if not is_sold(a, todays.get(a.workspace_id)) and not withdrawal_unconfirmed(a)
    ]

    if not assets:
        return {"refreshed": 0, "skipped": 0, "rate_limited": 0}

    provider = market_provider or get_market_price_provider()
    tickers = [a.ticker for a in assets if a.ticker]

    # Quotes carry no observation time, so the moment this sweep starts asking
    # is the only reference for "older than what is stored". A workspace
    # refresh, or the scheduled sweep, can commit a newer price for the same
    # holding while this one waits on the provider; the write loop compares
    # `last_price_at` against this mark so that price is not overwritten by the
    # older quote in hand (and stamped as if it were fresh).
    fetch_started_at = datetime.now(timezone.utc)

    # Batch path: dict[SYMBOL, close]. On rate-limit we halt
    # immediately — retrying within the same task would just pile on 429s
    # and risk an IP-level cookie ban.
    try:
        closes = await provider.get_latest_closes(tickers)
    except MarketPriceRateLimitedError:
        logger.warning("Yahoo rate-limited the batch fetch; skipping this cycle")
        return {"refreshed": 0, "skipped": len(assets), "rate_limited": 1}
    except Exception as e:
        logger.warning("Batch price fetch failed, falling back to per-asset: %s", e)
        closes = {}

    # Per-asset fallback: the batch missed a symbol (delisted ticker, one-off
    # provider error, etc.). These quote calls happen before anything is
    # locked: a slow fallback would otherwise keep FOR UPDATE on every
    # selected holding, other workspaces included during the scheduled sweep.
    fallback_quotes: dict[str, LatestClose] = {}
    fallback_currencies: dict[str, str] = {}
    fallback_logos: dict[str, Optional[str]] = {}
    attempted: set[str] = set()
    rate_limited = False

    for asset in assets:
        ticker = asset.ticker
        if not ticker or ticker in attempted:
            continue
        if closes and closes.get(ticker.upper()) is not None:
            continue
        attempted.add(ticker)
        try:
            quote = await provider.get_quote(ticker)
        except MarketPriceRateLimitedError:
            logger.warning(
                "Yahoo rate-limited the fallback quote for %s; halting", ticker
            )
            rate_limited = True
            break
        except Exception as e:
            logger.warning("Market price fallback failed for %s: %s", ticker, e)
            continue
        if quote is None or quote.price is None:
            continue
        fallback_quotes[ticker] = LatestClose(
            Decimal(str(quote.price)), quote.price_on, quote.split_on, quote.activity
        )
        fallback_currencies[ticker] = quote.currency
        fallback_logos[ticker] = quote.logo_url

    # A price that jumps may be a split (ADR 0103): the symbol's history is
    # asked for now, before anything is locked. A quote in another currency
    # than the holding's says nothing about its units.
    new_prices: dict[uuid.UUID, Decimal] = {}
    for asset in assets:
        close = closes.get(asset.ticker.upper()) if closes and asset.ticker else None
        if close is None and fallback_currencies.get(asset.ticker or "") != asset.currency:
            continue
        quoted = close or fallback_quotes.get(asset.ticker or "")
        if quoted is not None and not _is_older_close(asset, quoted):
            new_prices[asset.id] = quoted.price
    histories: dict[str, DailyCloses] = (
        {} if rate_limited else await _split_histories(session, provider, assets, new_prices)
    )

    # An editor can delete a holding or change its ticker while the provider
    # is answering. Re-read the rows that still match under the same
    # predicate, lock them and use these rows for the write: an id-only
    # recheck would still write the AAPL quote into a holding that became
    # MSFT, and a write to a deleted row rolls back every price in the batch.
    # Their workspaces are held first: the re-read then leaves out one
    # suspended while the provider answered, and a suspension that comes later
    # waits for this commit instead of landing between the re-read and the
    # writes (ADR 0052). The rows are locked in id order, the order every
    # other write that locks several holdings uses, so a refresh and a buy
    # landing together cannot each hold one row and wait on the other.
    await hold_active(session, {asset.workspace_id for asset in assets})
    locked = await session.execute(
        select(Asset)
        .where(Asset.id.in_([asset.id for asset in assets]), *conditions)
        .order_by(Asset.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    locked_rows = list(locked.scalars().all())
    # The provider may have answered after midnight somewhere: a holding
    # whose sale day came while it waited is sold now and is left alone.
    todays = await _workspace_todays(session, {asset.workspace_id for asset in locked_rows})
    current_by_id = {
        asset.id: asset
        for asset in locked_rows
        if not is_sold(asset, todays.get(asset.workspace_id))
        and not withdrawal_unconfirmed(asset)
    }

    # Split dates are read only now, after the holdings are locked: a split
    # recorded while the provider was answering must be seen by this write,
    # or a 2-for-1 would store the pre-split close under today and multiply
    # it by the units after the split (issue #1357). Reading them before the
    # lock kept the pre-split view and valued the holding ten times over.
    last_split = await _last_split_dates(
        session, {aid: todays.get(asset.workspace_id, app_today()) for aid, asset in current_by_id.items()}
    )
    ledgers = await _load_ledgers(session, list(current_by_id))

    refreshed = 0
    skipped = 0
    deleted = 0

    for asset in assets:
        current = current_by_id.get(asset.id)
        if current is None:
            # Deleted while the provider answered: nothing to write, and the
            # rest of the batch carries on. It is not "skipped" — the
            # provider was never asked about a holding that no longer exists.
            deleted += 1
            continue

        close = closes.get(current.ticker.upper()) if closes and current.ticker else None
        from_batch = close is not None
        split_on = last_split.get(current.id)
        logo_url: Optional[str] = None
        if close is None and current.ticker:
            # Only a quote for the ticker the holding has now: one fetched
            # for the ticker it used to have belongs to another holding.
            close = fallback_quotes.get(current.ticker)
            logo_url = fallback_logos.get(current.ticker)
            if close is not None and close.on is None and quote_may_predate_split(current.last_price_at, split_on):
                # A quote with no trading day can't be told, on a split day,
                # from the previous session's pre-split close.
                skipped += 1
                continue
        if close is None:
            skipped += 1
            continue
        if close.on is not None and split_on is not None and close.on < split_on:
            # Before the market opens on a split day, the latest close is the
            # previous session's, per pre-split unit. As the latest price it
            # would be multiplied by the units after the split (issue #1357),
            # so wait for a close from the split day on.
            skipped += 1
            continue

        # A newer price landed while this sweep was waiting on the provider:
        # the quote in hand is older than what the row already has, so writing
        # it would go backwards and stamp the old price as today's.
        if current.last_price_at is not None:
            stored_at = current.last_price_at
            if stored_at.tzinfo is None:
                stored_at = stored_at.replace(tzinfo=timezone.utc)
            if stored_at >= fetch_started_at:
                skipped += 1
                continue

        if _is_older_close(current, close):
            skipped += 1
            continue
        if from_batch or fallback_currencies.get(current.ticker or "") == current.currency:
            await asset_split_detection.record_jump(
                session,
                current,
                close.price,
                close.units_on,
                histories.get(current.ticker.upper()) if current.ticker else None,
            )
        await _apply_price_to_asset(
            session, current, close.price, activity=close.activity, price_on=close.units_on,
            today=todays.get(current.workspace_id),
            ledger=ledgers.get(current.id, ()),
        )
        if logo_url and not current.logo_url:
            current.logo_url = logo_url
        refreshed += 1

    if rate_limited:
        # Whatever was applied is committed: the caller keeps the counters and
        # the next read sees the prices that did come in.
        await session.commit()
        return {
            "refreshed": refreshed,
            "skipped": max(len(assets) - refreshed - deleted, 0),
            "rate_limited": 1,
        }

    await session.commit()
    return {"refreshed": refreshed, "skipped": skipped, "rate_limited": 0}
