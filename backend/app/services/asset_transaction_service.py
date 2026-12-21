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
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Optional

from fastapi import HTTPException, status
from sqlalchemy import delete as sa_delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_timezone, app_today
from app.core.money import max_asset_value
from app.models.asset import ASSET_PRICE_DECIMALS, ASSET_QUANTITY_DECIMALS, Asset
from app.models.asset_transaction import AssetTransaction
from app.models.asset_value import AssetValue, reported_values
from app.providers.market_price import MarketPriceProvider, get_market_price_provider
from app.schemas.asset import (
    AssetBuyCreate,
    AssetRead,
    AssetTransactionCreate,
    AssetTransactionRead,
    AssetTransactionUpdate,
)
from app.services import asset_service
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


def _replay_order(tx: AssetTransaction) -> tuple[date, int, datetime]:
    """Ledger replay order: by date, a split before that day's trades, then
    in the order the entries were made."""
    return (tx.date, 0 if tx.kind == "split" else 1, _created(tx))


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
        "average_buy_price": (pos["sold_cost"] / sold_units).quantize(price, rounding=ROUND_HALF_UP),
        "average_sell_price": (pos["gross_sales"] / sold_units).quantize(
            price, rounding=ROUND_HALF_UP
        ),
        "sold_cost": cost,
        "sale_proceeds": proceeds,
    }


async def raise_if_value_too_large(
    session: AsyncSession, asset: Asset, ledger: list[AssetTransaction]
) -> None:
    """A hand-kept holding is worth units x its own prices (ADR 0095), which the
    check at the current quote above does not see. Refuse a ledger that comes to
    more than a value column holds, before deleting its last trade has to write
    that total."""
    if not asset_service.is_hand_tracked(asset):
        return
    rows = await session.execute(
        select(AssetValue.date, AssetValue.amount, AssetValue.price)
        .where(AssetValue.asset_id == asset.id, reported_values())
        .order_by(AssetValue.date, AssetValue.id)
    )
    series = asset_service.build_hand_value_series(
        [(d, a, p) for d, a, p in rows.all()], ledger, exact=True
    )
    ceiling = max_asset_value()
    if any(abs(Decimal(value)) > ceiling for _, value in series):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=_TOO_LARGE_DETAIL
        )


def raise_if_too_large_to_store(transactions: list[AssetTransaction], asset: Asset) -> None:
    _raise_if_too_large_to_store(transactions, asset)


def units_held(transactions: list[AssetTransaction]) -> Decimal:
    """Units a ledger (or the part of it up to a date) leaves held."""
    return _recompute(transactions)["units"]


def opening_buy(
    asset: Asset, quantity: Decimal, total: Decimal, on: date, *, before: Optional[datetime] = None
) -> AssetTransaction:
    """The purchase a manual holding was added with, as its first trade."""
    quantity = stored_quantity(quantity)
    _validate("buy", quantity, total)
    # Checked first: past 28 digits the quantize itself raises.
    if total > _MAX_STORED_PRICE * quantity:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=_TOO_LARGE_DETAIL
        )
    return AssetTransaction(
        asset_id=asset.id,
        workspace_id=asset.workspace_id,
        kind="buy",
        quantity=quantity,
        price=(total / quantity).quantize(Decimal(1).scaleb(-12)),
        fee=Decimal("0"),
        date=on,
        source="manual",
        created_at=before or datetime.now(timezone.utc),
    )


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
_USER_SOURCES = frozenset({"manual", "import"})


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
    return asset.valuation_method not in ("market_price", "manual") or asset.connection_id is not None


def _raise_if_synced(asset: Asset) -> None:
    """A synced holding's position is its provider's: a trade typed here would
    replace it with whatever this ledger adds up to."""
    if asset.connection_id is not None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                "This holding is synced from a bank connection, "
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
                "Splits can only be recorded on market-priced or manual holdings "
                "that aren't synced from a bank connection."
            ),
        )


def _quote_predates_a_split(asset: Asset, transactions: list[AssetTransaction]) -> bool:
    """Whether the cached quote can be per unit from before a recorded split.

    A quote from a day before the split is. One from the split day itself is
    too, unless it was stored after the split was recorded: every refresh path
    then made sure it came from the split day's session, while a
    quote stored earlier that day may still be the previous session's close.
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
    by its ledger, unless the sync itself asks for the replay (`from_sync`).
    The sync passes the position the provider reports as `provider_units`: the
    trades match it only within a tolerance, and the holding and today's value
    both take the provider's count.
    """
    keeps_units = asset.connection_id is not None and not from_sync and bool(asset.units)
    reported_units = asset.units
    result = await session.execute(
        select(AssetTransaction).where(AssetTransaction.asset_id == asset.id)
    )
    txs = list(result.scalars().all())
    pos = _recompute(txs)

    if provider_units is not None:
        asset.units = provider_units
    else:
        asset.units = reported_units if keeps_units else pos["units"]
    asset.average_price = pos["average_price"]
    asset.realized_gain = pos["realized_gain"].quantize(Decimal("0.01"))
    asset.purchase_price = (
        pos["cost_basis"].quantize(Decimal("0.01")) if pos["units"] > 0 else None
    )
    asset.purchase_date = pos["first_buy"]

    if pos["units"] > 0:
        # Re-opened position (or still open): clear any prior full-exit marker.
        asset.sell_date = None
        asset.sell_price = None
    elif not keeps_units and txs and pos["last_sell"] is not None:
        # Fully exited — mark sold so it drops out of the active portfolio.
        asset.sell_date = pos["last_sell"]

    # Keep today's chart point in step with the new quantity. A quote from before
    # a split is per pre-split unit, so it waits for the next refresh instead.
    if (
        asset.valuation_method == "market_price"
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
        unit_value=float(tx.unit_value) if tx.unit_value is not None else None,
        asset_name=asset.name if asset else None,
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


def _stored_trade_price(price: Optional[Decimal]) -> Optional[Decimal]:
    """A price as its column holds it (12 decimals), so the ledger is checked
    on the number it will be read back with. One out of range is left for the
    validation to refuse."""
    if price is None or not price.is_finite() or abs(price) > _MAX_STORED_PRICE:
        return price
    return price.quantize(Decimal("1e-12"), rounding=ROUND_HALF_UP)


def check_unit_value(kind: str, unit_value: Optional[Decimal]) -> None:
    if unit_value is None:
        return
    if kind == "split" or not unit_value.is_finite() or not 0 <= unit_value <= _MAX_STORED_PRICE:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="unit_value must be >= 0 and only applies to a buy or a sell",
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


async def _price_same_day_total(
    session: AsyncSession, asset: Asset, ledger: list[AssetTransaction], on: date
) -> None:
    """A total already entered for the day of a new trade was for the units
    held before it. Keep its price per unit, or the trade would be divided
    into it."""
    units = units_held([t for t in ledger if t.date <= on])
    if units <= 0:
        return
    values = await session.execute(
        select(AssetValue).where(
            AssetValue.asset_id == asset.id, AssetValue.price.is_(None), AssetValue.date == on
        )
    )
    for value in values.scalars().all():
        price = value.amount / units
        # Without its price the trade would be divided into the total, so a
        # total that no price can carry, too large or rounding to 0, refuses it.
        if abs(price) > _MAX_STORED_PRICE:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=_TOO_LARGE_DETAIL
            )
        stored = price.quantize(Decimal("1e-12"))
        if not stored and value.amount:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="The total entered for this day is too small to keep as a price per unit.",
            )
        value.price = stored


async def add_transaction(
    session: AsyncSession,
    asset_id: uuid.UUID,
    workspace_id: uuid.UUID,
    data: AssetTransactionCreate,
) -> Optional[AssetRead]:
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
    data = data.model_copy(update={
        "price": _stored_trade_price(data.price), "unit_value": _stored_trade_price(data.unit_value),
    })
    check_unit_value(data.kind, data.unit_value)
    if is_split:
        _raise_if_split_not_allowed(asset)
        _raise_if_split_in_future(data.date)
    else:
        _raise_if_synced(asset)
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
        unit_value=data.unit_value,
        created_at=datetime.now(timezone.utc),
    )
    ledger = await _load_txs(session, asset.id)
    opening = None
    if data.opening_quantity is not None:
        if ledger or not asset_service.is_hand_tracked(asset) or asset.purchase_price is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=(
                    "opening_quantity only applies to the first trade of a manual "
                    "holding that has a purchase price."
                ),
            )
        opening = opening_buy(
            asset, data.opening_quantity, asset.purchase_price,
            asset.purchase_date or data.date,
            before=new_tx.created_at - timedelta(microseconds=1),
        )
        ledger = [opening]
    if is_split:
        _raise_if_nothing_held_before(ledger, data.date)
    if data.kind in ("sell", "split"):
        # A reverse split can leave a later sell short of units, like a sell can.
        _raise_if_oversell(ledger + [new_tx])
    _raise_if_too_large_to_store(ledger + [new_tx], asset)
    if not is_split and asset_service.is_hand_tracked(asset):
        await _price_same_day_total(session, asset, ledger, data.date)
    await raise_if_value_too_large(session, asset, ledger + [new_tx])
    if opening is not None:
        session.add(opening)
    session.add(new_tx)
    await session.flush()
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
    if fields.keys() - {"notes"}:
        _raise_if_synced(asset)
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
    for key in ("price", "unit_value"):
        if fields.get(key) is not None:
            fields[key] = _stored_trade_price(fields[key])
    check_unit_value(kind, fields.get("unit_value"))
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
        unit_value=fields.get("unit_value", tx.unit_value),
        created_at=tx.created_at,
    )
    _validate(
        edited.kind, edited.quantity, edited.price,
        fee=edited.fee, old_units=edited.old_units, new_units=edited.new_units,
    )

    others = [t for t in await _load_txs(session, tx.asset_id, refresh=True) if t.id != tx.id]
    if kind == "split":
        _raise_if_split_in_future(edited.date)
        _raise_if_nothing_held_before(others, edited.date)
    _raise_if_oversell(others + [edited])
    _raise_if_too_large_to_store(others + [edited], asset)
    await raise_if_value_too_large(session, asset, others + [edited])
    if kind == "split":
        # These stay 0 on a split; validation let through a null, which the
        # columns would reject.
        for key in ("quantity", "price", "fee"):
            fields.pop(key, None)
    elif edited.quantity != tx.quantity:
        tx.legacy_quantity_precision = False
    for key, value in fields.items():
        setattr(tx, key, value)
    await session.flush()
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
    # A manual holding left without trades goes back to being valued by totals:
    # it keeps what it was worth and what it had cost (ADR 0095).
    leaving_ledger = (
        asset_service.is_hand_tracked(asset)
        and tx.kind != "split"
        and all(t.kind == "split" for t in others)
    )
    if leaving_ledger and others:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="This is the holding's last trade. Delete its splits first.",
        )
    if not leaving_ledger:
        # Without a sale, a later price is for more units than it was checked on.
        await raise_if_value_too_large(session, asset, others)
    # One day for reading the total and writing it back, across a midnight.
    today = app_today()
    shown = (
        await asset_service._get_value_as_of(session, asset.id, today)
        if leaving_ledger else None
    )
    cost, bought_on = asset.purchase_price, asset.purchase_date
    await session.delete(tx)
    await session.flush()
    await recompute_and_cache(session, asset)
    if leaving_ledger:
        asset.units = None
        asset.average_price = None
        asset.realized_gain = None
        asset.sell_date = None
        asset.purchase_price, asset.purchase_date = cost, bought_on
        if shown is not None:
            await _keep_total(session, asset, shown.amount, today)
    await session.commit()
    return await asset_service.get_asset(session, asset.id, workspace_id)


async def _keep_total(
    session: AsyncSession, asset: Asset, amount: Decimal, today: date
) -> None:
    """Make `amount` the holding's total as of today."""
    # A new row, not an edit of today's: a request to delete the old valuation
    # that is waiting on the holding's lock must not take this one instead.
    await session.execute(
        sa_delete(AssetValue).where(
            AssetValue.asset_id == asset.id, AssetValue.date == today, reported_values()
        )
    )
    session.add(
        AssetValue(
            asset_id=asset.id, workspace_id=asset.workspace_id,
            amount=amount, date=today, source="manual",
        )
    )


def _holding_to_buy_into(matches: list[Asset], ticker: str) -> Optional[Asset]:
    """The holding a buy by ticker consolidates onto, or None for a new one.

    A wallet can hold the same ticker twice, e.g. one typed by hand next to
    one a bank connection syncs. The buy goes to the hand-kept one and never
    to a synced one; with no hand-kept one, a synced match is refused as
    before. Two hand-kept ones leave no right answer, so the person records
    the buy on the holding they mean.
    """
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
    if matches:
        _raise_if_synced(matches[0])
    return None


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
