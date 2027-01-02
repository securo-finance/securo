"""Buy/sell ledger for market-priced holdings (issue #235).

Transactions are the source of truth; a holding's `units`, `average_price`
(preço médio), cost basis and realized gain are *derived* by replaying the
ledger in date order and cached on the asset row so list views stay cheap.

Average price uses the weighted-average method (the Brazilian preço médio
convention), not FIFO/LIFO: a sell realizes `(price - avg) * qty` and lowers
the cost basis proportionally, leaving the per-unit average unchanged.

A stock split changes how many units there are, not what they cost: it is
applied before that day's trades and leaves the cost basis and realized gain
alone, so the average price moves by the inverse ratio (issue #944).
"""
import logging
import uuid
from datetime import date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Optional

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_timezone, app_today
from app.models.asset import (
    ASSET_PRICE_DECIMALS,
    ASSET_QUANTITY_DECIMALS,
    OWN_PURCHASE_DATE_METADATA_KEY,
    PROVIDER_COST_DATE_METADATA_KEY,
    PROVIDER_COST_METADATA_KEY,
    PROVIDER_SELL_DATE_METADATA_KEY,
    PROVIDER_UNITS_METADATA_KEY,
    Asset,
)
from app.models.asset_split_suggestion import AssetSplitSuggestion
from app.models.asset_transaction import AssetTransaction
from app.providers.market_price import MarketPriceProvider, get_market_price_provider
from app.schemas.asset import (
    AssetBuyCreate,
    AssetRead,
    AssetTransactionCreate,
    AssetTransactionRead,
    AssetTransactionUpdate,
)
from app.services import asset_service, asset_split_detection
from app.services.asset_group_service import ensure_group_in_workspace

logger = logging.getLogger(__name__)

_VALID_KINDS = {"buy", "sell", "split"}

# Whole units on each side of a split. Real splits stay in the hundreds, so a
# side past this is a typo.
_MAX_SPLIT_UNITS = 1_000_000

# The most assets.units (Numeric(17, 8)) and asset_values.amount (Numeric(15, 6)) can hold.
_MAX_STORED_UNITS = Decimal("999999999.99999999")
_MAX_STORED_VALUE = Decimal("999999999.999999")
# The most assets.average_price can hold: it is Numeric(18, 6).
_MAX_STORED_PRICE = Decimal("999999999999.999999")
# The most asset_transactions.quantity holds, Numeric(20, 8). A number
# past it cannot even be rounded to the column's scale.
_MAX_QUANTITY = Decimal("999999999999.99999999")

_TOO_LARGE_DETAIL = (
    "This would leave the holding too large to store. "
    "Check the quantity, price and ratio."
)


def _d(value) -> Decimal:
    return Decimal(str(value or 0))


# PostgreSQL would round excess decimals on insert. Check the ledger with
# the same quantity that the database will store.
_QUANTITY_QUANTUM = Decimal(1).scaleb(-ASSET_QUANTITY_DECIMALS)


def fmt_units(value: Decimal) -> str:
    return f"{value:.{ASSET_QUANTITY_DECIMALS}f}".rstrip("0").rstrip(".")


def quantity_too_large(value: Decimal) -> bool:
    """Whether a quantity has more digits than the column (and its scale) holds.

    `stored_quantity` cannot even round a number this size: `quantize` needs
    more digits of precision than the decimal context keeps, and raises instead
    of answering. The caller reports it as too large, the way the size check
    reports the ledgers that the asset's own columns cannot hold.
    """
    return abs(value) > _MAX_QUANTITY


def stored_quantity(value: Decimal) -> Decimal:
    """The quantity as the ledger stores it, so checks and storage agree."""
    if quantity_too_large(value):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=_TOO_LARGE_DETAIL,
        )
    return value.quantize(_QUANTITY_QUANTUM, rounding=ROUND_HALF_UP)


def _created(tx: AssetTransaction) -> datetime:
    """When the row was entered, comparable whether or not the driver kept the time zone."""
    created = tx.created_at or datetime.min
    return created if created.tzinfo else created.replace(tzinfo=timezone.utc)


def _replay_order(tx: AssetTransaction) -> tuple[date, int, datetime, bool]:
    """Ledger replay order: by date, a split before that day's trades, then
    in the order the entries were made.

    Migration 059 wrote a sold holding's buy and sell with the same
    `created_at`. On such a tie a buy comes before a sell, as a sale can't
    precede its purchase, so the replay doesn't hang on the order the
    database returns the rows in.
    """
    return (tx.date, 0 if tx.kind == "split" else 1, _created(tx), tx.kind != "buy")


def _units_after_split(qty: Decimal, tx: AssetTransaction) -> Decimal:
    # The table's check constraint guarantees a split row carries its ratio.
    assert tx.old_units is not None and tx.new_units is not None
    return asset_service.split_units(
        qty, tx.old_units, tx.new_units, legacy_precision=bool(tx.legacy_quantity_precision),
    )


def _recompute(transactions: list[AssetTransaction]) -> dict:
    """Replay a holding's ledger in date order → derived position.

    Returns units (current quantity), average_price (per unit, None when flat),
    cost_basis (of held units), realized_gain, first_buy/last_sell dates, and
    what the sells covered: sold_units (in the units held after later splits),
    gross_sales (price x quantity), sale_proceeds (net of sell fees) and
    sold_cost (average cost of the units sold).
    """
    txs = sorted(transactions, key=_replay_order)
    qty = Decimal("0")
    cost = Decimal("0")
    realized = Decimal("0")
    first_buy: Optional[date] = None
    last_sell: Optional[date] = None
    sold_units = Decimal("0")
    gross_sales = Decimal("0")
    proceeds = Decimal("0")
    sold_cost = Decimal("0")

    for tx in txs:
        q = _d(tx.quantity)
        p = _d(tx.price)
        fee = _d(tx.fee)
        if tx.kind == "buy":
            cost += q * p + fee
            qty += q
            if first_buy is None:
                first_buy = tx.date
        elif tx.kind == "sell":
            avg = (cost / qty) if qty > 0 else Decimal("0")
            sell_qty = q if q <= qty else qty  # clamp oversell defensively
            realized += (p - avg) * sell_qty - fee
            cost -= avg * sell_qty
            qty -= sell_qty
            last_sell = tx.date
            sold_units += sell_qty
            gross_sales += p * sell_qty
            proceeds += p * sell_qty - fee
            sold_cost += avg * sell_qty
        elif tx.kind == "split":
            # A split changes how many units there are, not what they cost: the
            # cost basis and realized gain stay, so the average price moves by the
            # inverse ratio.
            qty = _units_after_split(qty, tx)
            # Exact, so per-unit prices of earlier sells land on the new scale.
            assert tx.old_units is not None and tx.new_units is not None
            sold_units = sold_units * _d(tx.new_units) / _d(tx.old_units)

    avg_price = (cost / qty) if qty > 0 else None
    return {
        "units": qty,
        "average_price": avg_price,
        "cost_basis": cost if qty > 0 else Decimal("0"),
        "realized_gain": realized,
        "first_buy": first_buy,
        "last_sell": last_sell,
        "sold_units": sold_units,
        "gross_sales": gross_sales,
        "sale_proceeds": proceeds,
        "sold_cost": sold_cost,
    }


def closed_position(
    transactions: list[AssetTransaction], realized_gain: Optional[Decimal] = None
) -> Optional[dict[str, Decimal]]:
    """What a closed holding's sold units cost and brought in, from its ledger.

    None when nothing was sold. Per-unit prices are in the units held after the
    last split, so a sell from before a split reads at the same scale as the rest.
    `sold_cost` is taken as proceeds minus `realized_gain`, the holding's stored
    one, so the three figures on screen add up to the cent; the average buy
    price comes from the unrounded cost, which a cent would skew on a fraction
    of a unit. The stored gain is passed in rather than replayed: it was worked
    out before the price column rounded the prices to six decimals, so a
    replay of the stored prices can land a cent away from it.
    """
    pos = _recompute(transactions)
    sold_units = pos["sold_units"]
    if sold_units <= 0:
        return None
    cent = Decimal("0.01")
    proceeds = pos["sale_proceeds"].quantize(cent, rounding=ROUND_HALF_UP)
    realized = (
        realized_gain if realized_gain is not None else pos["realized_gain"]
    ).quantize(cent)
    cost = proceeds - realized
    price = Decimal(1).scaleb(-ASSET_PRICE_DECIMALS)
    return {
        "sold_units": sold_units,
        "average_buy_price": (pos["sold_cost"] / sold_units).quantize(price, rounding=ROUND_HALF_UP),
        "average_sell_price": (pos["gross_sales"] / sold_units).quantize(
            price, rounding=ROUND_HALF_UP
        ),
        "sold_cost": cost,
        "sale_proceeds": proceeds,
    }


def records_sale_of(transactions: list[AssetTransaction], units: Decimal) -> bool:
    """Whether the ledger already has the sale that closed a position of `units`.

    It holds nothing, and one of its sales since it last held nothing was made
    while it held those units. The rest may have been sold in parts.
    """
    largest = max([units, *(_d(tx.quantity) for tx in transactions)])
    held = Decimal("0")
    found = False
    for tx in sorted(transactions, key=_replay_order):
        if tx.kind == "split":
            held = _units_after_split(held, tx)
        elif tx.kind == "buy":
            if asset_service._same_units(held, Decimal("0"), largest):
                found = False
            held += _d(tx.quantity)
        else:
            found = found or asset_service._same_units(held, units, largest)
            held -= min(_d(tx.quantity), held)
    return found and asset_service._same_units(held, Decimal("0"), largest)


def _detect_oversell(transactions: list[AssetTransaction]) -> Optional[tuple[Decimal, Decimal]]:
    """Replay the ledger in date order and return the first sell that exceeds
    the units held at that point as (attempted, available), else None.

    We keep the portfolio buy-and-hold: a position can't go negative (no
    shorting), so an over-sell is rejected rather than silently clamped.
    """
    txs = sorted(transactions, key=_replay_order)
    qty = Decimal("0")
    for tx in txs:
        q = _d(tx.quantity)
        if tx.kind == "buy":
            qty += q
        elif tx.kind == "sell":
            if q > qty:
                return (q, qty)
            qty -= q
        elif tx.kind == "split":
            qty = _units_after_split(qty, tx)
    return None


async def _load_txs(
    session: AsyncSession, asset_id: uuid.UUID, *, refresh: bool = False,
) -> list[AssetTransaction]:
    """The holding's ledger. ``refresh`` is for a read that follows a lock: a
    row this session already loaded would otherwise come back with the values
    it had then, and the checks would run on a ledger somebody has since
    edited."""
    statement = select(AssetTransaction).where(AssetTransaction.asset_id == asset_id)
    if refresh:
        statement = statement.execution_options(populate_existing=True)
    result = await session.execute(statement)
    return list(result.scalars().all())


# Sources whose rows the user owns. Any other source is a connected
# provider: its sync rewrites those rows from what the provider reports, so
# an edit there would be silently undone.
_USER_SOURCES = asset_service.USER_TRADE_SOURCES


def _raise_if_provider_trade(tx: AssetTransaction, asset: Asset) -> None:
    if tx.source not in _USER_SOURCES and asset.connection_id is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This trade comes from a connected bank and its sync keeps it up to date.",
        )


async def _reload_transaction(
    session: AsyncSession, tx_id: uuid.UUID, workspace_id: uuid.UUID
) -> Optional[AssetTransaction]:
    """The row as it stands in the database, or None when it is no longer there.

    A reselect rather than `session.refresh`: if another request deleted this
    entry while this one waited for the holding lock, `refresh` raises and the
    request answers 500 where the row is simply gone.
    """
    result = await session.execute(
        select(AssetTransaction)
        .where(
            AssetTransaction.id == tx_id, AssetTransaction.workspace_id == workspace_id
        )
        .execution_options(populate_existing=True)
    )
    return result.scalar_one_or_none()


def _raise_if_oversell(transactions: list[AssetTransaction]) -> None:
    """Reject a ledger that would drive the position negative (no shorting).

    Checked in-memory on the prospective ledger before any insert, so a
    rejected transaction never touches the DB.
    """
    over = _detect_oversell(transactions)
    if over is not None:
        attempted, available = over
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                f"Cannot sell {fmt_units(attempted)} units — "
                f"only {fmt_units(available)} held at that date. "
                "Short positions aren't supported."
            ),
        )


def nothing_held_before(transactions: list[AssetTransaction], on: date) -> bool:
    """Whether the ledger holds no units just before `on`, where a split would apply.

    Strictly before: a split is applied ahead of the trades on its own date.
    """
    return _recompute([t for t in transactions if t.date < on])["units"] <= 0


def split_not_allowed(asset: Asset) -> bool:
    """Splits live in the ledger of holdings tracked here. A synced holding
    takes its units from the provider, which reflects the split itself."""
    return asset.valuation_method != "market_price" or asset.connection_id is not None


def _raise_if_synced_takes_no_hand_trades(
    asset: Asset, ledger: list[AssetTransaction]
) -> None:
    """Trades typed on a synced holding set its cost while the replay keeps
    the units its provider reports (#2683), which only holds for a
    market-priced holding whose trades are all the user's.

    - A holding the connection values keeps taking the provider's trades on
      every sync, so typed ones would be added to them.
    - With no units reported there is nothing to keep, and the typed trades
      would make up a position the bank does not hold. Units an import left
      on the holding are the ledger's own, not reported ones.
    - Next to trades the provider reported, typed ones would count the same
      purchase twice, and the sync would stop mirroring the provider's
      trades, as for a holding the user took over.
    """
    if asset.connection_id is None:
        return
    reason = None
    if asset.valuation_method != "market_price":
        reason = "values it"
    elif asset_service.provider_units(asset) <= 0:
        reason = "reports no units for it"
    elif any(tx.source not in _USER_SOURCES for tx in ledger):
        reason = "reports its trades"
    if reason is not None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                f"This holding is synced from a bank connection that {reason}, "
                "so its trades can't be added or edited by hand."
            ),
        )


def too_large_to_store(transactions: list[AssetTransaction], asset: Asset) -> bool:
    """Whether the ledger would leave more units, more value at the current
    price or a higher average price than the asset's columns hold.

    The ledger's own limits don't rule this out, and the database would only
    say so while saving. A quote from before a split is never stored against
    the new quantity, so it doesn't count.
    """
    position = _recompute(transactions)
    units = position["units"]
    value = Decimal("0") if _quote_predates_a_split(asset, transactions) else units * _d(asset.last_price)
    return (
        units > _MAX_STORED_UNITS or value > _MAX_STORED_VALUE
        or _d(position["average_price"]) > _MAX_STORED_PRICE
    )


def _raise_if_nothing_held_before(transactions: list[AssetTransaction], on: date) -> None:
    """A split needs units to split: reject one dated before the holding's
    first buy, or while the position is closed. Without this, a split on a
    holding whose units predate the ledger (a "no cost" holding) would
    recompute its units to zero.
    """
    if nothing_held_before(transactions, on):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                f"No units are held before {on.isoformat()}. "
                "Record the buys before the split first."
            ),
        )


def _raise_if_split_in_future(on: date) -> None:
    # The ledger applies an entry as soon as it exists, but the quote only
    # moves on the split's date. Recorded ahead of it, the holding would show
    # the new units at the old price until then.
    if on > app_today():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                "A split can't be dated in the future. "
                "Record it once the holding trades at the new price."
            ),
        )


def _raise_if_split_not_allowed(asset: Asset) -> None:
    if split_not_allowed(asset):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                "Splits can only be recorded on market-priced holdings "
                "that aren't synced from a bank connection."
            ),
        )


def _quote_predates_a_split(asset: Asset, transactions: list[AssetTransaction]) -> bool:
    """Whether the cached quote can be per unit from before a recorded split.

    A quote from a day before the split is. One from the split day itself is
    too, unless it was stored after the split was recorded: every refresh path
    then made sure it came from the split day's session, while a
    quote stored earlier that day may still be the previous session's close.
    A price known to be from the split's day or later never does (ADR 0104).
    """
    quoted_at = asset.last_price_at
    if quoted_at is None:
        return False
    if quoted_at.tzinfo is None:
        quoted_at = quoted_at.replace(tzinfo=timezone.utc)
    quoted_on = quoted_at.astimezone(app_timezone()).date()
    for tx in transactions:
        if tx.kind != "split" or tx.date < quoted_on:
            continue
        if asset.last_price_on is not None and tx.date <= asset.last_price_on:
            continue
        if tx.date > quoted_on:
            return True
        recorded_at = tx.created_at
        if recorded_at is None:
            return True
        if recorded_at.tzinfo is None:
            recorded_at = recorded_at.replace(tzinfo=timezone.utc)
        if quoted_at <= recorded_at:
            return True
    return False


def _raise_if_too_large_to_store(transactions: list[AssetTransaction], asset: Asset) -> None:
    if too_large_to_store(transactions, asset):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=_TOO_LARGE_DETAIL,
        )


def _cache_cost(asset: Asset, pos: dict) -> None:
    """Store what the ledger says the held units cost, and the gain it booked."""
    asset.average_price = pos["average_price"]
    asset.realized_gain = pos["realized_gain"].quantize(Decimal("0.01"))
    asset.purchase_price = (
        pos["cost_basis"].quantize(Decimal("0.01")) if pos["units"] > 0 else None
    )
    asset.purchase_date = pos["first_buy"]


async def _note_own_cost(
    session: AsyncSession, asset: Asset, txs: list[AssetTransaction]
) -> None:
    """Note what a synced holding has of its own before the ledger's cost takes
    its place on the row (ADR 0101).

    The sync notes what its payload reports. This covers the purchase day of a
    row no ledger has written yet (those carry no realized gain), and a holding
    last synced before the notes existed, which has no reported units.
    """
    from app.services.connection_service import _historical_seed

    if asset.connection_id is None:
        return
    metadata = dict(asset.external_metadata or {})
    unwritten = asset.realized_gain is None
    seeded = False
    if asset.purchase_date is not None:
        day = asset.purchase_date.isoformat()
        if unwritten:
            metadata.setdefault(OWN_PURCHASE_DATE_METADATA_KEY, day)
        # The value the sync dated on the purchase day shows that the row is
        # the provider's, unless a ledger may have written that day itself.
        seeded = (
            unwritten or asset.purchase_date not in {tx.date for tx in txs}
        ) and await _historical_seed(session, asset, asset.purchase_date) is not None
        if seeded:
            metadata.setdefault(PROVIDER_COST_DATE_METADATA_KEY, day)
    never_synced_since = unwritten and PROVIDER_UNITS_METADATA_KEY not in metadata
    if (seeded or never_synced_since) and _d(asset.purchase_price) > 0:
        metadata.setdefault(PROVIDER_COST_METADATA_KEY, str(asset.purchase_price))
    asset.external_metadata = metadata or None


async def _cache_synced_cost(
    session: AsyncSession, asset: Asset, txs: list[AssetTransaction], pos: dict
) -> None:
    """Cache the ledger's cost, unless the holding has one from its provider and
    the ledger's units are not the ones it reports (ADR 0101).

    Trades that cover only part of the position, or none of it, say nothing
    about what the whole of it cost: the provider's cost, purchase day and the
    value on that day stay.
    """
    from app.services.connection_service import _drop_historical_seed, _ensure_historical_seed

    _cache_cost(asset, pos)
    if asset.connection_id is None:
        return
    metadata = asset.external_metadata or {}
    cost = metadata.get(PROVIDER_COST_METADATA_KEY)
    day = metadata.get(PROVIDER_COST_DATE_METADATA_KEY)
    bank_day = date.fromisoformat(day) if day else None
    held = asset_service.provider_units(asset)
    largest = max([held, *(_d(tx.quantity) for tx in txs)])
    # No units, nothing to cover: a flat ledger is not a match.
    if cost is None or (held > 0 and asset_service._same_units(pos["units"], held, largest)):
        if bank_day is not None:
            await _drop_historical_seed(session, asset, bank_day)
        return
    own_day = day or metadata.get(OWN_PURCHASE_DATE_METADATA_KEY)
    asset.average_price = None
    asset.purchase_price = Decimal(cost)
    asset.purchase_date = date.fromisoformat(own_day) if own_day else None
    if bank_day is not None:
        await _ensure_historical_seed(session, asset, bank_day, Decimal(cost))


async def settle_synced_cost(session: AsyncSession, asset: Asset) -> None:
    """Choose between the ledger's cost and the provider's after a sync wrote
    the holding.

    Only the cost: the units, the sale and today's value stay as they are, so it
    never reopens a holding the user marked as sold.
    """
    txs = await _load_txs(session, asset.id, refresh=True)
    await _note_own_cost(session, asset, txs)
    await _cache_synced_cost(session, asset, txs, _recompute(txs))


async def recompute_and_cache(
    session: AsyncSession,
    asset: Asset,
    *,
    from_sync: bool = False,
    provider_units: Optional[Decimal] = None,
) -> None:
    """Recompute the derived position from the ledger and cache it on the asset.

    Keeps `purchase_price` as the cost basis of the held units so the existing
    `gain_loss = current_value - purchase_price` math reads as the unrealized
    gain, and refreshes today's AssetValue so the portfolio chart matches the
    new quantity.

    A synced holding keeps the units its provider reports, and is never closed
    or reopened by its ledger, unless the sync itself asks for the replay (`from_sync`).
    The sync passes the position the provider reports as `provider_units`: the
    trades match it only within a tolerance, and the holding and today's value
    both take the provider's count.
    """
    # Zero units are the provider's too, on a holding it closed or left open,
    # and on one whose unconfirmed withdrawal the person then confirmed as a
    # sale (ADR 0106). Only one its own ledger sold out reopens when that sell
    # is undone.
    closed_by_provider = asset.sell_date is not None and (asset.external_metadata or {}).get(
        PROVIDER_SELL_DATE_METADATA_KEY
    ) == asset.sell_date.isoformat()
    keeps_units = (
        asset.connection_id is not None
        and not from_sync
        and (
            bool(asset.units)
            or closed_by_provider
            or (asset.units is not None and asset.sell_date is None)
            or (asset.sell_date is not None and asset_service.withdrawal_unconfirmed(asset))
        )
    )
    reported_units = asset.units
    result = await session.execute(
        select(AssetTransaction).where(AssetTransaction.asset_id == asset.id)
    )
    txs = list(result.scalars().all())
    pos = _recompute(txs)

    if not from_sync:
        # Before the units key below: its absence says no sync wrote it since.
        await _note_own_cost(session, asset, txs)
    if asset.connection_id is not None and not from_sync and not keeps_units:
        # The ledger's units are about to replace the provider's: keep those,
        # none included, for the cost to be measured against.
        asset.external_metadata = {
            PROVIDER_UNITS_METADATA_KEY: str(reported_units or 0),
            **(asset.external_metadata or {}),
        }

    if provider_units is not None:
        asset.units = provider_units
    else:
        asset.units = reported_units if keeps_units else pos["units"]
    if from_sync:
        _cache_cost(asset, pos)
    else:
        await _cache_synced_cost(session, asset, txs, pos)
    # A split recorded here, by whatever route, answers a pending suggestion,
    # and one deleted reopens it.
    await asset_split_detection.settle_recorded(session, asset, txs)

    if keeps_units:
        # Whether the position is open is the provider's to say, like its units:
        # one it closed stays closed on the day it did.
        pass
    elif pos["units"] > 0:
        # Re-opened position (or still open): clear any prior full-exit marker.
        asset.sell_date = None
        asset.sell_price = None
    elif txs and pos["last_sell"] is not None:
        # Fully exited — mark sold so it drops out of the active portfolio.
        asset.sell_date = pos["last_sell"]

    # Keep today's chart point in step with the new quantity. A quote from before
    # a split is per pre-split unit, so it waits for the next refresh instead.
    # One closed at the provider gets no value after its closing day, and one
    # whose withdrawal is unconfirmed keeps its last value (ADR 0106).
    if (
        asset.valuation_method == "market_price"
        and not (keeps_units and asset_service.is_sold(asset))
        and not asset_service.withdrawal_unconfirmed(asset)
        and asset.last_price is not None
        and not _quote_predates_a_split(asset, txs)
    ):
        await asset_service.upsert_today_value(session, asset, Decimal(str(asset.last_price)))


def _tx_to_read(tx: AssetTransaction, asset: Optional[Asset] = None) -> AssetTransactionRead:
    return AssetTransactionRead(
        id=tx.id,
        asset_id=tx.asset_id,
        kind=tx.kind,
        quantity=float(tx.quantity),
        price=float(tx.price),
        fee=float(tx.fee or 0),
        date=tx.date,
        source=tx.source,
        notes=tx.notes,
        old_units=tx.old_units,
        new_units=tx.new_units,
        asset_name=(asset.display_name or asset.name) if asset else None,
        ticker=asset.ticker if asset else None,
        currency=asset.currency if asset else None,
        logo_url=asset.logo_url if asset else None,
    )


async def _load_asset(
    session: AsyncSession, asset_id: uuid.UUID, workspace_id: uuid.UUID
) -> Optional[Asset]:
    result = await session.execute(
        select(Asset).where(Asset.id == asset_id, Asset.workspace_id == workspace_id)
    )
    return result.scalar_one_or_none()


async def _lock_asset(
    session: AsyncSession, asset_id: uuid.UUID, workspace_id: uuid.UUID
) -> Optional[Asset]:
    """Load the holding under FOR UPDATE, for callers that write its ledger.

    Every ledger write takes the Asset lock before touching transaction rows,
    the same order delete_asset uses: a refresh holding the Asset cannot end up
    in a lock cycle with an edit or a delete of one of its entries, which would
    make PostgreSQL abort one of them. The order import takes it too: two
    writers landing together would otherwise each pass on the ledger they read
    and the later one would commit over the other's units.

    `populate_existing` because, after waiting for the lock, the row is what is
    stored now, not the copy this session loaded before.
    """
    result = await session.execute(
        select(Asset)
        .where(Asset.id == asset_id, Asset.workspace_id == workspace_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return result.scalar_one_or_none()


async def list_asset_transactions(
    session: AsyncSession, asset_id: uuid.UUID, workspace_id: uuid.UUID
) -> Optional[list[AssetTransactionRead]]:
    asset = await _load_asset(session, asset_id, workspace_id)
    if asset is None:
        return None
    result = await session.execute(
        select(AssetTransaction)
        .where(AssetTransaction.asset_id == asset_id)
        .order_by(AssetTransaction.date.desc(), AssetTransaction.created_at.desc())
    )
    return [_tx_to_read(tx, asset) for tx in result.scalars().all()]


async def list_workspace_transactions(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    *,
    asset_id: Optional[uuid.UUID] = None,
    ticker: Optional[str] = None,
    kind: Optional[str] = None,
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
    limit: int = 500,
) -> list[AssetTransactionRead]:
    """All ledger transactions in a workspace — powers the Transactions tab.

    Every filter is applied in SQL before the limit, so narrowing a range
    returns the newest rows *inside* it rather than filtering a page that
    was already truncated.
    """
    query = (
        select(AssetTransaction, Asset)
        .join(Asset, AssetTransaction.asset_id == Asset.id)
        .where(AssetTransaction.workspace_id == workspace_id)
    )
    if asset_id is not None:
        query = query.where(AssetTransaction.asset_id == asset_id)
    if ticker:
        query = query.where(Asset.ticker == ticker.upper())
    if kind in _VALID_KINDS:
        query = query.where(AssetTransaction.kind == kind)
    if from_date is not None:
        query = query.where(AssetTransaction.date >= from_date)
    if to_date is not None:
        query = query.where(AssetTransaction.date <= to_date)
    query = query.order_by(
        AssetTransaction.date.desc(), AssetTransaction.created_at.desc()
    ).limit(limit)
    result = await session.execute(query)
    return [_tx_to_read(tx, asset) for tx, asset in result.all()]


def split_ratio_in_range(old_units: Optional[int], new_units: Optional[int]) -> bool:
    """Both sides of a split are whole numbers from 1 to `_MAX_SPLIT_UNITS`."""
    return (
        old_units is not None
        and new_units is not None
        and 0 < old_units <= _MAX_SPLIT_UNITS
        and 0 < new_units <= _MAX_SPLIT_UNITS
    )


def _validate(
    kind: str,
    quantity: Optional[Decimal],
    price: Optional[Decimal],
    *,
    fee: Optional[Decimal] = None,
    old_units: Optional[int] = None,
    new_units: Optional[int] = None,
) -> None:
    if kind not in _VALID_KINDS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="kind must be 'buy', 'sell' or 'split'",
        )
    if kind == "split":
        if not split_ratio_in_range(old_units, new_units):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=(
                    "old_units and new_units must be whole numbers "
                    f"from 1 to {_MAX_SPLIT_UNITS}"
                ),
            )
        if old_units == new_units:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="old_units and new_units must differ",
            )
        if any(v is not None and v != 0 for v in (quantity, price, fee)):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="a split has no quantity, price or fee",
            )
        return
    if old_units is not None or new_units is not None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="old_units and new_units only apply to a split",
        )
    if quantity is None or quantity <= 0:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="quantity must be > 0",
        )
    if price is None or price < 0:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="price must be >= 0",
        )


async def add_transaction(
    session: AsyncSession,
    asset_id: uuid.UUID,
    workspace_id: uuid.UUID,
    data: AssetTransactionCreate,
    *,
    answers: Optional[AssetSplitSuggestion] = None,
) -> Optional[AssetRead]:
    """Record an entry. `answers` is the split suggestion this one confirms."""
    asset = await _lock_asset(session, asset_id, workspace_id)
    if asset is None:
        return None
    is_split = data.kind == "split"
    # Only a trade is rounded: a split must state no quantity at all, and that
    # is a fact about what was entered. Rounding a tiny nonzero quantity
    # first could make it pass as "no quantity".
    quantity = None if data.quantity is None else (
        data.quantity if is_split else stored_quantity(data.quantity)
    )
    _validate(
        data.kind, quantity, data.price,
        fee=data.fee, old_units=data.old_units, new_units=data.new_units,
    )
    # A buy or sell typed here on a synced holding only sets its cost: the
    # replay keeps the units the provider reports (#1874).
    if is_split:
        _raise_if_split_not_allowed(asset)
        _raise_if_split_in_future(data.date)
    new_tx = AssetTransaction(
        asset_id=asset.id,
        workspace_id=workspace_id,
        kind=data.kind,
        quantity=Decimal("0") if is_split else quantity,
        price=Decimal("0") if is_split else data.price,
        fee=Decimal("0") if is_split else (data.fee or Decimal("0")),
        date=data.date,
        source="manual",
        notes=data.notes,
        old_units=data.old_units,
        new_units=data.new_units,
        created_at=datetime.now(timezone.utc),
    )
    ledger = await _load_txs(session, asset.id)
    if is_split:
        _raise_if_nothing_held_before(ledger, data.date)
    else:
        _raise_if_synced_takes_no_hand_trades(asset, ledger)
    if data.kind in ("sell", "split"):
        # A reverse split can leave a later sell short of units, like a sell can.
        _raise_if_oversell(ledger + [new_tx])
    _raise_if_too_large_to_store(ledger + [new_tx], asset)
    session.add(new_tx)
    await session.flush()
    if answers is not None:
        # Before the recompute, which reopens a suggestion whose split is gone.
        answers.split_id = new_tx.id
    await recompute_and_cache(session, asset)
    await session.commit()
    return await asset_service.get_asset(session, asset.id, workspace_id)


async def update_transaction(
    session: AsyncSession,
    tx_id: uuid.UUID,
    workspace_id: uuid.UUID,
    data: AssetTransactionUpdate,
) -> Optional[AssetRead]:
    result = await session.execute(
        select(AssetTransaction).where(
            AssetTransaction.id == tx_id, AssetTransaction.workspace_id == workspace_id
        )
    )
    tx = result.scalar_one_or_none()
    if tx is None:
        return None
    # Resolve and lock the holding before anything is read off the row or
    # mutated: a buy this request only adds a note to may have been edited down
    # to fewer units while it waited, and the checks below have to see the units
    # that are stored, not the ones this session loaded earlier. Bailing out
    # after the setattr loop would also leave the edits pending in the session,
    # so a later commit in the same request would persist an update we reported
    # failed. The lock is taken before the ledger is read, so nothing lands
    # between the checks and the write.
    asset = await _lock_asset(session, tx.asset_id, workspace_id)
    if asset is None:
        return None
    # The row and the ledger it is measured against, as they stand once the
    # holding is locked (`populate_existing`): an instance already in the
    # identity map would otherwise come back with the values it had then.
    tx = await _reload_transaction(session, tx_id, workspace_id)
    if tx is None:
        return None
    _raise_if_provider_trade(tx, asset)
    fields = data.model_dump(exclude_unset=True)
    kind = fields.get("kind", tx.kind)
    if fields.get("quantity") is not None and kind != "split":
        # The checks below and the row that is written have to hold the same
        # number after rounding to the column's scale. A split
        # is left as stated, so a quantity on it is refused rather than
        # rounded down to the zero that "no quantity" looks like.
        fields["quantity"] = stored_quantity(fields["quantity"])
    if (kind == "split") != (tx.kind == "split"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                "A split can't become a buy or a sell, or the other way round. "
                "Delete it and add a new entry."
            ),
        )
    # Validate the prospective ledger before mutating the row — editing a buy
    # down or a sell up could drive the position negative.
    edited = AssetTransaction(
        asset_id=tx.asset_id,
        kind=kind,
        quantity=fields.get("quantity", tx.quantity),
        price=fields.get("price", tx.price),
        fee=fields.get("fee", tx.fee),
        date=fields.get("date", tx.date),
        old_units=fields.get("old_units", tx.old_units),
        new_units=fields.get("new_units", tx.new_units),
        legacy_quantity_precision=tx.legacy_quantity_precision,
        created_at=tx.created_at,
    )
    _validate(
        edited.kind, edited.quantity, edited.price,
        fee=edited.fee, old_units=edited.old_units, new_units=edited.new_units,
    )

    others = [t for t in await _load_txs(session, tx.asset_id, refresh=True) if t.id != tx.id]
    if asset.connection_id is not None and fields.keys() - {"notes"}:
        if kind == "split":
            # Recorded before the connection came back; only its note is open.
            _raise_if_split_not_allowed(asset)
        _raise_if_synced_takes_no_hand_trades(asset, others)
    if kind == "split":
        _raise_if_split_in_future(edited.date)
        _raise_if_nothing_held_before(others, edited.date)
    _raise_if_oversell(others + [edited])
    _raise_if_too_large_to_store(others + [edited], asset)
    if kind == "split":
        # These stay 0 on a split; validation let through a null, which the
        # columns would reject.
        for key in ("quantity", "price", "fee"):
            fields.pop(key, None)
    elif edited.quantity != tx.quantity:
        tx.legacy_quantity_precision = False
    # A note says nothing about the position, and replaying the ledger would
    # drop a sale the person told (ADR 0106).
    moves_position = any(
        getattr(tx, key) != value for key, value in fields.items() if key != "notes"
    )
    for key, value in fields.items():
        setattr(tx, key, value)
    await session.flush()
    if moves_position:
        await recompute_and_cache(session, asset)
    await session.commit()
    return await asset_service.get_asset(session, asset.id, workspace_id)


async def delete_transaction(
    session: AsyncSession, tx_id: uuid.UUID, workspace_id: uuid.UUID
) -> Optional[AssetRead]:
    result = await session.execute(
        select(AssetTransaction).where(
            AssetTransaction.id == tx_id, AssetTransaction.workspace_id == workspace_id
        )
    )
    tx = result.scalar_one_or_none()
    if tx is None:
        return None
    # Asset lock first, as in update_transaction and delete_asset: the delete
    # of the entry flushes after it, never before.
    asset = await _lock_asset(session, tx.asset_id, workspace_id)
    if asset is None:
        return None
    # What is deleted and what the delete is measured against, as they stand
    # once the holding is locked: the row this session loaded may have been
    # edited into (or out of) a split since.
    tx = await _reload_transaction(session, tx_id, workspace_id)
    if tx is None:
        return None
    _raise_if_provider_trade(tx, asset)
    others = [t for t in await _load_txs(session, tx.asset_id, refresh=True) if t.id != tx.id]
    # The recompute would clamp a sell that needed the entry's units, which
    # changes the realized gain and can close the holding.
    if tx.kind in ("buy", "split") and _detect_oversell(others) is not None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                f"This {tx.kind} can't be deleted because a later sell depends on its units. "
                "Delete or edit that sell first."
            ),
        )
    _raise_if_too_large_to_store(others, asset)
    await session.delete(tx)
    await session.flush()
    await recompute_and_cache(session, asset)
    await session.commit()
    return await asset_service.get_asset(session, asset.id, workspace_id)


def _holding_to_buy_into(matches: list[Asset], ticker: str) -> Optional[Asset]:
    """The holding a buy by ticker consolidates onto, or None for a new one.

    A wallet can hold the same ticker twice, e.g. one typed by hand next to
    one a bank connection syncs. The buy goes to the hand-kept one; with no
    hand-kept one, a synced match takes it, as a file import does, and keeps
    the units its provider reports. Two hand-kept ones, or two synced ones
    and none kept by hand, leave no right answer, so the person records the
    buy on the holding they mean. A synced one already sold is left out: the
    bank closed that position, so the buy starts another.
    """
    matches = [
        asset for asset in matches
        if asset.connection_id is None or not asset_service.is_sold(asset)
    ]
    manual = [asset for asset in matches if asset.connection_id is None]
    if len(manual) > 1:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"This wallet has {len(manual)} holdings of {ticker}. "
                "Record the buy on the holding itself."
            ),
        )
    if manual:
        return manual[0]
    if len(matches) > 1:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"This wallet has {len(matches)} synced holdings of {ticker}. "
                "Record the buy on the holding itself."
            ),
        )
    return matches[0] if matches else None


async def buy_into_holding(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    data: AssetBuyCreate,
    *,
    market_provider: Optional[MarketPriceProvider] = None,
) -> AssetRead:
    """Record a buy, consolidating onto the existing ticker holding in the
    chosen wallet (`group_id`) or creating a new market-priced holding."""
    quantity = stored_quantity(data.quantity)
    _validate("buy", quantity, data.price)
    await ensure_group_in_workspace(session, data.group_id, workspace_id)
    ticker = data.ticker.upper()

    result = await session.execute(
        select(Asset)
        .where(
            Asset.workspace_id == workspace_id,
            Asset.ticker == ticker,
            Asset.valuation_method == "market_price",
            Asset.group_id == data.group_id,
            # An archived holding is put away: a buy never lands in it.
            Asset.is_archived.is_(False),
        )
        # Locked like the other ledger writes: its units are read below and
        # written after the quote lookup. By id, like the order import, so two
        # writers matching the same holdings never take them in opposite order.
        .order_by(Asset.id)
        .with_for_update()
    )
    asset = _holding_to_buy_into(list(result.scalars().all()), ticker)
    ledger = [] if asset is None else await _load_txs(session, asset.id)
    if asset is not None:
        _raise_if_synced_takes_no_hand_trades(asset, ledger)

    if asset is None:
        provider = market_provider or get_market_price_provider()
        quote = await provider.get_quote(ticker)
        if quote is None:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Could not fetch quote for {ticker}",
            )
        asset = Asset(
            user_id=user_id,
            workspace_id=workspace_id,
            name=data.name or quote.name or ticker,
            type=_type_from_quote(quote.quote_type),
            currency=quote.currency,
            valuation_method="market_price",
            group_id=data.group_id,
            ticker=ticker,
            ticker_exchange=quote.exchange,
            last_price=Decimal(str(quote.price)),
            last_price_at=datetime.now(timezone.utc),
            last_price_on=quote.units_on,
            logo_url=quote.logo_url,
            source="yfinance",
        )

    new_tx = AssetTransaction(
        workspace_id=workspace_id,
        kind="buy",
        quantity=quantity,
        price=data.price,
        fee=data.fee or Decimal("0"),
        date=data.date,
        source="manual",
        notes=data.notes,
        created_at=datetime.now(timezone.utc),
    )
    _raise_if_too_large_to_store(ledger + [new_tx], asset)
    session.add(asset)
    await session.flush()
    new_tx.asset_id = asset.id
    session.add(new_tx)
    await session.flush()
    await recompute_and_cache(session, asset)
    await session.commit()
    result = await asset_service.get_asset(session, asset.id, workspace_id)
    if result is None:
        raise RuntimeError("Asset disappeared after ledger transaction")
    return result


def _type_from_quote(quote_type: Optional[str]) -> str:
    """Mirror the frontend's quoteType → asset type mapping so a holding
    created from the ledger lands on a sensible icon/type."""
    mapping = {
        "EQUITY": "stock",
        "ETF": "etf",
        "CRYPTOCURRENCY": "crypto",
        "MUTUALFUND": "fund",
        "INDEX": "fund",
    }
    return mapping.get((quote_type or "").upper(), "investment")
