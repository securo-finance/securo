"""Fill in a fixed-income holding's days before its first value from its rate (ADR 0113).

ADR 0080 fills the days before a holding was added from a market symbol's
closes. A deposit or a credit note has no symbol, but it grows at a rate its
holder knows, so what a unit was worth on each earlier day follows from what
one of the bank's balances makes it worth: that, taken back at the rate
(``closes_at_rate``).

**From there on it is ADR 0080's fill.** Those prices are planned and checked
by the same code as a symbol's closes (``plan_fill``) and trusted back to the
trades that agree with them (ADR 0096), so a rate well off fills nothing in.
The rows have a source of their own (``ACCRUAL_SOURCE``), and every reader
treats them as it does a filled-in close. Only this is particular to a rate:

* **Who it is offered for** (``list_gaps``): a holding its provider says
  grows at a rate, and how its interest is counted
  (``HoldingData.accrual_convention``). Its first purchase must say what
  a unit cost, which is what the rate is checked against, and one of its
  balances what it was worth before tax.
* **The person confirms the rate.** The dialog proposes the one the provider
  states, and nothing keeps it. Another one starts over.
* **How the trades check it** (``_tolerance``, ``_bought_by_day``, ``MIN_GAP``
  in ``plan_at_rate``): a few weeks of interest are far less than a market
  close may miss by.
* **What is left after tax** (``_after_tax``).
"""

from __future__ import annotations

import bisect
import uuid
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from functools import cache
from itertools import pairwise
from typing import NamedTuple, Optional

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.core.workspace_context import WorkspaceContext
from app.models.asset import PROVIDER_ACCRUAL_METADATA_KEY, Asset
from app.models.asset_transaction import AssetTransaction
from app.models.asset_value import ACCRUAL_SOURCE, AssetValue, is_filled, reported_values
from app.providers.base import AccrualRate
from app.providers.index_rates import IndexRatesUnavailable, available_indexes, get_index_rates
from app.providers.market_price import DailyCloses
from app.services.accrual_model import CONVENTIONS, growth_by_day
from app.services.asset_service import TxRecord, _replays_provider_ledger
from app.services.asset_transaction_service import _recompute
from app.services.portfolio_performance_service import _SHOWN_WITHIN
from app.services.price_history_service import (
    MIN_GAP,
    AccrualTerms,
    FillPlan,
    FillResult,
    Gap,
    HoldingGap,
    Ledger,
    ProviderRows,
    Shares,
    StoredPoint,
    _gap_for,
    _get_asset,
    _load,
    _lock_for_write,
    plan_fill,
)

# How far the rate's price may stray from what a purchase paid: this much of
# what a unit gained from it to the bank's balance, a month's interest at most,
# and a day's.
AGREEMENT = Decimal("0.10")
# Index rates are read from this long before the first day, which can earn a
# rate months old (`Index.months_late`, `Index.carry`).
RATES_BEFORE = timedelta(days=130)


class _Fillable(NamedTuple):
    gap: Gap
    shares: Shares
    trades: list[TxRecord]
    points: list[StoredPoint]
    # The balance, before and after tax, that the rate starts from (see
    # `_fillable`), and what it makes a unit worth before tax.
    balance: StoredPoint
    unit_value: Decimal
    # How the holding's interest is counted (`accrual_model.CONVENTIONS`).
    convention: str


# --------------------------------------------------------------------------
# Pure part: the prices a rate gives, and how they are checked and taxed
# --------------------------------------------------------------------------


def closes_at_rate(
    fillable: _Fillable, currency: str, rate: AccrualRate, published: Optional[Mapping[date, Decimal]]
) -> Optional[DailyCloses]:
    """What a unit was worth by the rate on each business day up to the first
    value, and on any other with a trade: what the balance makes it worth,
    taken back. None when an index rate is missing."""
    gap = fillable.gap
    # Also on a closed day with a trade, so that what is put in then counts whole.
    traded = {day for day, *_ in fillable.trades}
    growth = growth_by_day(rate, fillable.convention, gap.start, fillable.balance.date, published, also=traded)
    if growth is None:
        return None
    unit = fillable.unit_value / growth[-1][1]
    return DailyCloses(currency, [(day, unit * grown) for day, grown in growth if day <= gap.reference.date])


def _tolerance(fillable: _Fillable, closes: DailyCloses) -> Callable[[Decimal], Decimal]:
    """How far the rate's price may stray from a price paid, as a share of it.

    ``AGREEMENT`` is of the gain the holding reports, not of the rate's, so a
    rate that runs high does not widen it. Past a month's interest nothing in
    how a bank counts explains a miss, however much was gained. The day's
    interest is for a connection that dates a balance by the day it reports
    it, a business day before or after the one it was worked out for.
    """
    a_day = max(abs(after / before - 1) for (_, before), (_, after) in pairwise(closes.closes))
    a_month = a_day * CONVENTIONS[fillable.convention].days_a_year / 12
    return lambda price: min(AGREEMENT * abs(fillable.unit_value / price - 1), a_month) + a_day


def _bought_by_day(trades: Sequence[TxRecord]) -> list[TxRecord]:
    """Each day's purchases as one, at what a unit cost in them on average.
    Trades of a day come in no order, and a rate is checked closely enough for
    it to matter which one is read first, or that a redemption can be priced
    after tax or at a discount."""
    units: defaultdict[date, Decimal] = defaultdict(Decimal)
    paid: defaultdict[date, Decimal] = defaultdict(Decimal)
    for day, kind, quantity, price in trades:
        if kind == "buy" and price:
            units[day] += quantity
            paid[day] += quantity * price
    return [(day, "buy", units[day], paid[day] / units[day]) for day in units if units[day] > 0]


def plan_at_rate(fillable: _Fillable, closes: DailyCloses) -> FillPlan:
    """``plan_fill`` for a rate's prices.

    Over less than ``MIN_GAP`` a day's interest is so much of the gain that
    rates far apart agree with a trade, so one trusted no further back from
    the balance than that fills nothing in.
    """
    gap = fillable.gap
    plan = plan_fill(
        # The bank's balance gave the prices, so the first value can't check them.
        replace(gap, reference=replace(gap.reference, price=closes.closes[-1][1])),
        closes, closes.currency, fillable.shares, _bought_by_day(fillable.trades),
        {p.date for p in fillable.points},
        reference_value_is_read=False,
        tolerance=_tolerance(fillable, closes),
    )
    if plan.checked_from is not None and fillable.balance.date - plan.checked_from < MIN_GAP:
        return FillPlan("trades_disagree", [], gap.reference.date)
    if plan.status == "no_data":
        # The rate prices every banking day: nothing was held on the ones left.
        return FillPlan("no_gap", [])
    return plan


def _after_tax(fillable: _Fillable, cost: Callable[[date], Decimal]) -> Callable[[date, Decimal], Decimal]:
    """What a day's value leaves after tax. ``cost`` is what the units held on
    a day had cost.

    A bank holds back tax on the gain, and the balance, reported before and
    after it, says what part. Each earlier day holds back that part of its own
    gain, so money just put in is worth what was put in. An estimate, since the
    tax can fall with the time held; but from the bank's own figures, so no
    kind of holding is taken for taxed or exempt.
    """
    balance = fillable.balance
    before_tax = fillable.unit_value * fillable.shares.on(balance.date)
    gain = before_tax - cost(balance.date)
    part = min(max((before_tax - balance.amount) / gain, Decimal(0)), Decimal(1)) if gain > 0 else Decimal(0)
    return lambda day, value: value - part * max(value - cost(day), Decimal(0))


# --------------------------------------------------------------------------
# Database part
# --------------------------------------------------------------------------


def _convention(asset: Asset) -> Optional[str]:
    """How the holding's interest is counted, when it is valued from its trades
    and grows at a rate, as its provider says; None when it can't be filled in
    from one."""
    if asset.is_archived or not _replays_provider_ledger(asset):
        return None
    terms = (asset.external_metadata or {}).get(PROVIDER_ACCRUAL_METADATA_KEY) or {}
    return terms["convention"] if terms.get("convention") in CONVENTIONS else None


def _stated_rate(asset: Asset, indexes: list[str]) -> Optional[AccrualRate]:
    """The rate the provider states, when it does and this instance can grow it."""
    terms = (asset.external_metadata or {}).get(PROVIDER_ACCRUAL_METADATA_KEY) or {}
    if "annual_rate" not in terms:
        return None
    rate = AccrualRate(Decimal(terms["annual_rate"]), terms.get("index"), Decimal(terms["index_percent"]))
    return rate if rate.index is None or rate.index in indexes else None


def _gap_at_rate(
    asset: Asset, points: list[StoredPoint], ledger: Ledger, rows: ProviderRows
) -> tuple[Optional[Gap], Shares]:
    """The holding's gap (ADR 0080's), when its first purchase can check a rate."""
    gap, shares = _gap_for(asset, points, ledger, rows)
    if gap is None or not any(day == gap.start and kind == "buy" and price for day, kind, _, price in ledger[0]):
        return None, shares
    return gap, shares


async def _fillable(session: AsyncSession, asset: Asset) -> Optional[_Fillable]:
    """What the holding's rate can fill, and from which balance. What an
    earlier rate filled in is not there: a fill starts over."""
    convention = _convention(asset)
    if convention is None:
        return None
    points, ledgers, rows = await _load(session, [asset])
    own = [point for point in points[asset.id] if point.source != ACCRUAL_SOURCE]
    gap, shares = _gap_at_rate(asset, own, ledgers[asset.id], rows[asset.id])
    if gap is None:
        return None
    # The first value, or a later one where that was stored without its gross.
    # A bank can take days to count a trade, so one with none in the week up to
    # it comes first.
    trades = ledgers[asset.id][0]
    stated = [
        (point, point.gross / held) for point in own
        if point.date >= gap.reference.date and point.gross and point.gross > 0 and (held := shares.on(point.date)) > 0
        # Not the sync's placeholder, when someone entered a value beside it.
        and (point.date != asset.purchase_date or point.price is not None)
    ]
    settled = (
        (point, unit_value) for point, unit_value in stated
        if not any(point.date - _SHOWN_WITHIN < day <= point.date for day, *_ in trades)
    )
    found = next(settled, stated[0] if stated else None)
    return _Fillable(gap, shares, trades, own, *found, convention) if found else None


async def _cost_by_day(session: AsyncSession, asset: Asset) -> Callable[[date], Decimal]:
    """What the units held on a day had cost, by the ledger the holding is replayed from."""
    query = select(AssetTransaction).where(
        AssetTransaction.asset_id == asset.id, AssetTransaction.source == asset.source
    )
    trades = sorted((await session.execute(query)).scalars(), key=lambda trade: trade.date)
    days = [trade.date for trade in trades]

    @cache
    def cost_of_first(count: int) -> Decimal:
        return _recompute(trades[:count])["cost_basis"]

    return lambda day: cost_of_first(bisect.bisect_right(days, day))


async def list_gaps(session: AsyncSession, ctx: WorkspaceContext) -> list[HoldingGap]:
    """The workspace's holdings with days their rate can fill."""
    query = select(Asset).where(Asset.workspace_id == ctx.id, Asset.is_archived.is_(False))
    conventions = {
        asset: convention for asset in (await session.execute(query)).scalars() if (convention := _convention(asset))
    }
    assets = list(conventions)
    points, ledgers, rows = await _load(session, assets, gaps_only=True)
    last_before_tax = await session.execute(
        select(AssetValue.asset_id, func.max(AssetValue.date))
        .where(AssetValue.asset_id.in_([asset.id for asset in assets]), AssetValue.gross_amount > 0, reported_values())
        .group_by(AssetValue.asset_id)
    )
    before_tax_until = {asset_id: day for asset_id, day in last_before_tax.all()}
    out: list[HoldingGap] = []
    for asset in assets:
        gap, _ = _gap_at_rate(asset, points[asset.id], ledgers[asset.id], rows[asset.id])
        if gap is None or before_tax_until.get(asset.id, date.min) < gap.reference.date:
            continue
        indexes = available_indexes(conventions[asset])
        out.append(
            HoldingGap(
                asset_id=asset.id,
                name=asset.display_label,
                currency=asset.currency,
                start=gap.start,
                end=gap.open_until,
                query=asset.name,
                symbol=None,
                has_filled_values=any(is_filled(p.source) for p in points[asset.id]),
                accrual=AccrualTerms(_stated_rate(asset, indexes), indexes),
            )
        )
    return out


async def fill_from_rate(
    session: AsyncSession, ctx: WorkspaceContext, asset_id: uuid.UUID, rate: AccrualRate
) -> Optional[FillResult]:
    """Store the holding's gap grown at ``rate``. None for an unknown holding.

    The index is read outside any lock, so a slow answer never holds up a
    sync, and the holding again under it. Raises 403 when the workspace was
    suspended meanwhile (ADR 0052).
    """
    asset = await _get_asset(session, ctx, asset_id)
    if asset is None:
        return None
    fillable = await _fillable(session, asset)
    if fillable is None:
        return FillResult("no_gap", 0)
    # End the read so no transaction stays open across the call.
    await session.commit()
    published: Optional[dict[date, Decimal]] = None
    if rate.index is not None:
        if rate.index not in available_indexes(fillable.convention):
            return FillResult("no_data", 0)
        try:
            # Up to today: a sync can bring a later balance meanwhile, which then fixes the level.
            published = await get_index_rates(rate.index, fillable.gap.start - RATES_BEFORE, app_today())
        except IndexRatesUnavailable:
            return FillResult("no_data", 0)

    asset = await _lock_for_write(session, ctx, asset_id)
    if asset is None:
        return None
    fillable = await _fillable(session, asset)
    if fillable is None:
        await session.commit()
        return FillResult("no_gap", 0)
    closes = closes_at_rate(fillable, asset.currency, rate, published)
    if closes is None:
        await session.commit()
        return FillResult("no_data", 0)
    plan = plan_at_rate(fillable, closes)
    if plan.rows:
        after_tax = _after_tax(fillable, await _cost_by_day(session, asset))
        await session.execute(
            delete(AssetValue).where(AssetValue.asset_id == asset.id, AssetValue.source == ACCRUAL_SOURCE)
        )
        session.add_all(
            AssetValue(
                asset_id=asset.id,
                workspace_id=asset.workspace_id,
                # The price is before tax. Their ratio is what stays after it.
                amount=after_tax(day, gross).quantize(gross),
                gross_amount=gross,
                price=price,
                date=day,
                source=ACCRUAL_SOURCE,
            )
            for day, gross, price in plan.rows
        )
    await session.commit()
    return FillResult(plan.status, len(plan.rows), plan.checked_from)
