"""Fill in a fixed-income holding's days before its first value from its rate (ADR 0094).

ADR 0080 fills a holding's days before it was added from a market symbol's
closes. A CDB, an LCI or an LCA has no symbol, but its unit value follows a
rule its holder knows: a fixed rate, or a percentage of an index plus a rate
(``accrual_model``). Grown from what the first purchase paid per unit, that
rule gives a price for every business day up to the holding's first value.

**Those prices are stored like the market's** (``ACCRUAL_SOURCE``, one of
the ``FILLED_SOURCES``): price observations that the same readers value with
the shares the holding's ledger holds each day, never a report. Everything
ADR 0080 says of a filled-in price holds for them: a reported value on a day
supersedes it, it counts only while the ledger values the holding
(``filled_prices_count``), and removing the holding's filled-in values
removes them.

The rules:

* **Offered** for a holding a connection syncs as fixed income of a kind that
  grows at its rate (``ACCRUING_SUBTYPES``: deposits and credit notes, not
  Treasury bonds, whose price follows the market), valued from its ledger,
  whose gap (ADR 0080's: first purchase to the day before the first value of
  its own) is at least a week, whose first purchase says what it paid per
  unit, whose first value says what the bank holds back as tax (its gross
  value, unless no income tax applies), and that has something to check the
  rate against.
* **The person confirms the model.** The dialog proposes what the
  connection states (``model_from_pluggy``); nothing stores the model.
* **Everything the holding knows must agree with the model** before anything
  is stored: every unit value it has for a day from its first purchase up to
  its first value. That is the first value's own (its gross value per unit
  held, or its value where no income tax applies: LCI, LCA), each later
  trade's price (a deposit or a redemption is made at the unit value of its
  day, before tax), and the prices filled in earlier. Each must match the
  model's growth within ``AGREEMENT`` of the gain, give or take a business
  day: a connection dates a balance by the day it reports it, which can be a
  business day before or after the one it was computed for.
* **A fill applies to the holding as it was when the rates were read**: the
  index is read outside any lock and the holding again under it, as in ADR
  0080.
"""

from __future__ import annotations

import bisect
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Literal, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.workspace_context import WorkspaceContext
from app.models.asset import Asset
from app.models.asset_value import ACCRUAL_SOURCE, AssetValue, is_filled
from app.providers.index_rates import INDEXES, IndexRatesDisabled, IndexRatesUnavailable, get_index_rates
from app.services.accrual_model import (
    DAILY_CARRY,
    IPCA_LAG_MONTHS,
    MONTHLY_CARRY,
    AccrualModel,
    br_business_days,
    growth_by_day,
    growth_on,
    is_br_business_day,
    model_from_pluggy,
    prev_br_business_day,
)
from app.services.asset_service import TxRecord, _replays_provider_ledger
from app.services.price_history_service import (
    Gap,
    HoldingGap,
    Shares,
    StoredPoint,
    _column_row,
    _gap_for,
    _is_fixed_income,
    _get_asset,
    _load,
    _lock_for_write,
)

# Fixed income that grows at its rate until it matures: bank deposits (CDB,
# RDB), exchange notes (LC) and the tax-free credit notes (LCI, LCA). Their
# balance is the purchase grown at the rate, so the rate gives every day's.
ACCRUING_SUBTYPES = frozenset({"CDB", "RDB", "LC", "LCI", "LCA"})
# Those that pay no income tax: their value is their gross value.
TAX_FREE_SUBTYPES = frozenset({"LCI", "LCA"})
# How far a gain the holding reports may stray from the model's: a tenth of
# that gain, give or take a business day and the rounding of the figure.
AGREEMENT = Decimal("0.10")
# A balance or a trade is a sum of money, rounded to the cent; a stored price
# keeps six decimal places (`AssetValue.price`).
CENT = Decimal("0.01")
PRICE_STEP = Decimal("0.000001")
# How often a fill reads the rates again when the holding changed meanwhile.
_FETCH_ATTEMPTS = 2

AccrualStatus = Literal["filled", "no_gap", "no_data", "indexes_disabled", "mismatch"]
# What a unit value the holding knows comes from: its first value (before
# tax), one of its trades, or a price filled in earlier.
EvidenceBasis = Literal["balance", "trade", "filled"]


# --------------------------------------------------------------------------
# Pure part
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Evidence:
    """A unit value the holding knows for a day, for how many units, and how
    far its own rounding can move their value."""

    date: date
    unit_value: Decimal
    units: Decimal
    basis: EvidenceBasis
    rounding: Decimal


@dataclass(frozen=True)
class AccrualPlan:
    status: AccrualStatus
    # (date, amount after tax, gross amount, unit price before tax)
    rows: list[tuple[date, Decimal, Decimal, Decimal]]
    # On a mismatch: the first day the model misses, what it was checked
    # against, and the figure by the model and by the holding. A first value
    # compares the holding's value before tax; a trade or a filled-in price,
    # the value of one unit.
    on: Optional[date] = None
    basis: Optional[EvidenceBasis] = None
    expected: Optional[Decimal] = None
    reported: Optional[Decimal] = None


class AverageCost:
    """What was paid per unit held at the end of each day, at average cost: a
    purchase adds what it paid, a redemption takes its units out at the
    average. A purchase that says no price paid counts at ``fallback``."""

    def __init__(self, trades: Sequence[TxRecord], fallback: Decimal) -> None:
        self._days: list[date] = []
        self._costs: list[Optional[Decimal]] = []
        held = cost = Decimal(0)
        for day, kind, quantity, price in sorted(trades, key=lambda t: t[0]):
            if kind == "buy":
                cost += quantity * (price if price is not None and price > 0 else fallback)
                held += quantity
            elif kind == "sell" and held > 0:
                taken = min(quantity, held)
                cost -= cost * taken / held
                held -= taken
            average = cost / held if held > 0 else None
            if self._days and self._days[-1] == day:
                self._costs[-1] = average
            else:
                self._days.append(day)
                self._costs.append(average)

    def on(self, day: date) -> Optional[Decimal]:
        index = bisect.bisect_right(self._days, day) - 1
        return self._costs[index] if index >= 0 else None


def anchor_price(gap: Gap, trades: Sequence[TxRecord]) -> Optional[Decimal]:
    """What the first purchase paid per unit: the growth starts there."""
    for day, kind, _, price in trades:
        if day == gap.start and kind == "buy" and price is not None and price > 0:
            return price
    return None


def evidence(
    gap: Gap, shares: Shares, trades: Sequence[TxRecord], points: Sequence[StoredPoint], *, tax_free: bool
) -> list[Evidence]:
    """Every unit value the holding knows from its first purchase up to its first
    value, but the first purchase's own price, which the others are checked against."""
    found: list[Evidence] = []
    reference = gap.reference
    value = reference.gross if reference.gross is not None else (reference.amount if tax_free else None)
    held = shares.on(reference.date)
    if value is not None and value > 0 and held > 0:
        found.append(Evidence(reference.date, value / held, held, "balance", CENT))
    anchor_seen = False
    for day, kind, quantity, price in trades:
        if not anchor_seen and day == gap.start and kind == "buy" and price is not None and price > 0:
            anchor_seen = True  # the one `anchor_price` grows from
            continue
        if gap.start <= day <= reference.date and price is not None and price > 0 and quantity > 0:
            found.append(Evidence(day, price, quantity, "trade", CENT))
    for point in points:
        if is_filled(point.source) and point.price and gap.start < point.date < reference.date:
            held = shares.on(point.date)
            if held > 0:
                found.append(Evidence(point.date, point.price, held, "filled", held * PRICE_STEP))
    return sorted(found, key=lambda e: e.date)


def tax_share(gap: Gap, shares: Shares, costs: AverageCost, *, tax_free: bool) -> Optional[Decimal]:
    """The share of the gain the bank holds back as tax, as its first value shows it.

    The first value reports both what could be withdrawn and the gross value;
    their difference over the gain on what was paid for the units held
    (`AverageCost`) is the income tax provisioned (22.5% in a CDB's first six
    months). The filled-in days take the same share, so the line of what
    could be withdrawn leads into that first value too. It is an estimate:
    the rate falls with the months held, and in the first 30 days IOF takes
    more.

    None when the first value cannot tell (a taxed holding reported without
    its gross value, or with no units held): nothing then says what could
    be withdrawn on a filled-in day, so there is no fill.
    """
    if tax_free:
        return Decimal(0)
    reference = gap.reference
    held = shares.on(reference.date)
    paid = costs.on(reference.date)
    if reference.gross is None or reference.gross <= 0 or held <= 0 or paid is None:
        return None
    gain = reference.gross - held * paid
    if gain <= 0:
        return Decimal(0)
    share = (reference.gross - reference.amount) / gain
    return min(max(share, Decimal(0)), Decimal(1))


def _next_business_day(day: date) -> date:
    day += timedelta(days=1)
    while not is_br_business_day(day):
        day += timedelta(days=1)
    return day


def growth_end(gap: Gap) -> date:
    """The last day a check needs the model's growth for: a business day past the first value."""
    return _next_business_day(gap.reference.date)


def plan_accrual(
    gap: Gap,
    shares: Shares,
    trades: Sequence[TxRecord],
    points: Sequence[StoredPoint],
    model: AccrualModel,
    rates: Optional[Mapping[date, Decimal]],
    *,
    tax_free: bool,
) -> AccrualPlan:
    """The prices to store for ``gap`` grown at ``model``, or why there are none.

    ``rates`` holds the model's index rates (``index_rates``), covering the
    gap and the business day after its first value. A day in ``points`` is
    left as it is.
    """
    price0 = anchor_price(gap, trades)
    known = evidence(gap, shares, trades, points, tax_free=tax_free)
    if price0 is None or not known:
        return AccrualPlan("no_gap", [])
    growth = growth_by_day(model, gap.start, growth_end(gap), rates)
    if growth is None:
        return AccrualPlan("no_data", [])

    def at(day: date) -> Decimal:
        return growth_on(growth, gap.start, day)

    for item in known:
        # The day it reports, and a business day either side.
        on_or_before = item.date if is_br_business_day(item.date) else prev_br_business_day(item.date)
        gains = [at(day) - 1 for day in (prev_br_business_day(on_or_before), item.date, _next_business_day(item.date))]
        low, high = min(gains), max(gains)
        reported_gain = item.unit_value / price0 - 1
        # A tenth of what the holding reports, never of what the model says:
        # a rate that runs high must not widen its own tolerance.
        slack = AGREEMENT * abs(reported_gain) + item.rounding / (item.units * price0)
        if not low - slack <= reported_gain <= high + slack:
            per = item.units if item.basis == "balance" else Decimal(1)
            return AccrualPlan(
                "mismatch", [], on=item.date, basis=item.basis,
                expected=per * price0 * at(item.date), reported=per * item.unit_value,
            )

    costs = AverageCost(trades, price0)
    taxed = tax_share(gap, shares, costs, tax_free=tax_free)
    if taxed is None:
        return AccrualPlan("no_gap", [])
    occupied = {p.date for p in points}
    days = [gap.start, *br_business_days(gap.start, gap.end)]
    rows: list[tuple[date, Decimal, Decimal, Decimal]] = []
    for day in days:
        held = shares.on(day)
        if day in occupied or held <= 0:
            continue
        growth_then = at(day)
        row = _column_row(held, price0 * growth_then)
        if row is None:
            continue
        gross, price = row
        # What stays after the tax held back on the gain made so far over what
        # was paid for the units held.
        paid = costs.on(day) or price0
        after_tax = 1 - taxed * max(1 - paid / price, Decimal(0))
        rows.append((day, (gross * after_tax).quantize(gross), gross, price))
    return AccrualPlan("filled", rows) if rows else AccrualPlan("no_gap", [])


def rates_range(gap: Gap, model: AccrualModel) -> tuple[date, date]:
    """The index rates a fill of ``gap`` reads: from before its first day
    (the rate in force then may be older) to a business day past its first value."""
    if INDEXES.get(model.index or "") == "monthly":
        first = gap.start.replace(day=1)
        months_back = IPCA_LAG_MONTHS + MONTHLY_CARRY
        index = first.year * 12 + first.month - 1 - months_back
        return date(index // 12, index % 12 + 1, 1), growth_end(gap)
    return gap.start - DAILY_CARRY - timedelta(days=7), growth_end(gap)


# --------------------------------------------------------------------------
# Database part
# --------------------------------------------------------------------------


def _metadata_text(asset: Asset, key: str) -> str:
    value = (asset.external_metadata or {}).get(key)
    return str(value).strip().upper().replace("-", "_").replace(" ", "_") if value is not None else ""


def may_accrue(asset: Asset) -> bool:
    """Whether the holding is fixed income a connection syncs that grows at its rate.

    The same holdings ADR 0080 leaves out as fixed income (``_is_fixed_income``),
    narrowed to the kinds whose balance follows their rate.
    """
    if asset.is_archived or asset.valuation_method == "market_price":
        return False
    if not _replays_provider_ledger(asset):
        return False
    return _is_fixed_income(asset) and _metadata_text(asset, "subtype") in ACCRUING_SUBTYPES


def _tax_free(asset: Asset) -> bool:
    return _metadata_text(asset, "subtype") in TAX_FREE_SUBTYPES


@dataclass(frozen=True)
class _Fillable:
    gap: Gap
    shares: Shares
    trades: list[TxRecord]
    points: list[StoredPoint]


def _fillable_from(asset: Asset, points: list[StoredPoint], ledger, rows) -> Optional[_Fillable]:
    """The holding's gap (ADR 0080's), when the rate can fill it and something can check it."""
    if not may_accrue(asset):
        return None
    gap, shares = _gap_for(asset, points, ledger, rows)
    if gap is None:
        return None
    trades = ledger[0]
    price0 = anchor_price(gap, trades)
    if price0 is None:
        return None
    tax_free = _tax_free(asset)
    if tax_share(gap, shares, AverageCost(trades, price0), tax_free=tax_free) is None:
        return None
    if not evidence(gap, shares, trades, points, tax_free=tax_free):
        return None
    return _Fillable(gap, shares, trades, points)


async def _fillable(session: AsyncSession, asset: Asset) -> Optional[_Fillable]:
    points, ledgers, rows = await _load(session, [asset])
    return _fillable_from(asset, points[asset.id], ledgers[asset.id], rows[asset.id])


async def list_gaps(session: AsyncSession, ctx: WorkspaceContext) -> list[HoldingGap]:
    """The workspace's fixed-income holdings whose days before their first value its rate can fill."""
    assets = [
        a
        for a in (
            await session.execute(select(Asset).where(Asset.workspace_id == ctx.id, Asset.is_archived.is_(False)))
        ).scalars()
        if may_accrue(a)
    ]
    # What finding a gap needs, for every holding at once: the first values
    # and the trades. Earlier filled-in prices are checked by the fill itself.
    points, ledgers, rows = await _load(session, assets, gaps_only=True)
    out: list[HoldingGap] = []
    for asset in assets:
        fillable = _fillable_from(asset, points[asset.id], ledgers[asset.id], rows[asset.id])
        if fillable is None:
            continue
        out.append(
            HoldingGap(
                asset_id=asset.id,
                name=asset.name,
                currency=asset.currency,
                start=fillable.gap.start,
                end=fillable.gap.open_until,
                query=asset.name,
                symbol=None,
                has_filled_values=any(is_filled(p.source) for p in fillable.points),
                kind="accrual",
                model=model_from_pluggy(asset.external_metadata),
            )
        )
    return out


@dataclass(frozen=True)
class AccrualFillResult:
    status: AccrualStatus
    filled: int
    on: Optional[date] = None
    basis: Optional[EvidenceBasis] = None
    expected: Optional[Decimal] = None
    reported: Optional[Decimal] = None


def _fingerprint(asset: Asset, gap: Gap) -> tuple:
    """Everything the rates read and the checks depend on."""
    return (gap.start, gap.reference.date, asset.valuation_method, asset.currency, may_accrue(asset))


async def fill_from_model(
    session: AsyncSession, ctx: WorkspaceContext, asset_id: uuid.UUID, model: AccrualModel
) -> Optional[AccrualFillResult]:
    """Store the holding's gap grown at ``model``. None for an unknown holding.

    The index is read outside any lock, so a slow answer never holds up a
    sync; under the lock the holding is read again, and read rates that no
    longer fit what it needs are read again. Raises 403 when the workspace
    was suspended meanwhile (ADR 0052).
    """
    model = model.validated()
    for _ in range(_FETCH_ATTEMPTS):
        asset = await _get_asset(session, ctx, asset_id)
        if asset is None:
            return None
        fillable = await _fillable(session, asset)
        if fillable is None:
            return AccrualFillResult("no_gap", 0)
        asked = _fingerprint(asset, fillable.gap)
        # End the read so no transaction stays open across the call.
        await session.commit()
        rates: Optional[dict[date, Decimal]] = None
        if model.kind == "indexed" and model.index:
            start, end = rates_range(fillable.gap, model)
            try:
                rates = await get_index_rates(model.index, start, end)
            except IndexRatesDisabled:
                return AccrualFillResult("indexes_disabled", 0)
            except IndexRatesUnavailable:
                return AccrualFillResult("no_data", 0)

        asset = await _lock_for_write(session, ctx, asset_id)
        if asset is None:
            return None
        fillable = await _fillable(session, asset)
        if fillable is None:
            await session.commit()
            return AccrualFillResult("no_gap", 0)
        if _fingerprint(asset, fillable.gap) == asked:
            return await _store(session, asset, fillable, model, rates)
        await session.commit()  # releases the lock before reading again
    return AccrualFillResult("no_data", 0)


async def _store(
    session: AsyncSession,
    asset: Asset,
    fillable: _Fillable,
    model: AccrualModel,
    rates: Optional[dict[date, Decimal]],
) -> AccrualFillResult:
    plan = plan_accrual(
        fillable.gap, fillable.shares, fillable.trades, fillable.points, model, rates, tax_free=_tax_free(asset)
    )
    stored = 0
    for day, amount, gross, price in plan.rows if plan.status == "filled" else []:
        # The price is before tax; `amount` ÷ `gross_amount` is the share that
        # stays after it, which the views of what could be withdrawn apply.
        session.add(
            AssetValue(
                asset_id=asset.id,
                workspace_id=asset.workspace_id,
                amount=amount,
                gross_amount=gross,
                price=price,
                date=day,
                source=ACCRUAL_SOURCE,
            )
        )
        stored += 1
    await session.commit()
    if plan.status != "filled":
        return AccrualFillResult(plan.status, 0, plan.on, plan.basis, plan.expected, plan.reported)
    return AccrualFillResult("filled", stored)
