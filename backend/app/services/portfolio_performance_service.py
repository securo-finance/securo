"""Cash-flow-aware portfolio performance compared with a market benchmark."""

from __future__ import annotations

import asyncio
import calendar
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
import logging
import math
import uuid
from datetime import date, timedelta
from decimal import Decimal
from typing import NamedTuple, Optional, TypeVar

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.models.asset import RESERVE_ASSET_EXTERNAL_ID_PREFIX, Asset
from app.models.asset_income import AssetIncome
from app.models.asset_transaction import AssetTransaction
from app.models.asset_value import AssetValue, is_filled
from app.models.custom_benchmark import CustomBenchmark
from app.models.fx_rate import FxRate
from app.providers.benchmark import (
    BenchmarkHistoryPoint,
    BenchmarkHistoryRouter,
    BenchmarkProviderError,
    BenchmarkRateLimitedError,
    get_benchmark_provider,
)
from app.schemas.asset import (
    BenchmarkPerformanceRead,
    BenchmarkSourceError,
    HoldingPerformanceRead,
    MoneyWeightedSeriesRead,
    PerformanceMethod,
    PortfolioPerformancePoint,
    PortfolioPerformanceRead,
    PortfolioRiskRead,
)
from app.services import asset_service, custom_benchmark_service
from app.services.asset_income_service import counts_in_return, left_on, with_credit
from app.services.fx_rate_service import DatedRateBook, convert
from app.services.money_weighted_return import Legs, solve_on_points
from app.services.portfolio_risk import risk_for_cumulative_series
from app.services.risk_metrics import RiskMetrics


logger = logging.getLogger(__name__)


def _risk_read(
    series: list[tuple[date, float]],
    metrics: Optional[RiskMetrics],
) -> Optional[PortfolioRiskRead]:
    """Serialize risk statistics, rounding like the returns next to them."""

    if metrics is None:
        return None

    def rounded(value: Optional[float]) -> Optional[float]:
        return round(value, 6) if value is not None else None

    return PortfolioRiskRead(
        start_date=series[0][0],
        observations=metrics.observations,
        annualized_return=rounded(metrics.annualized_return),
        annualized_volatility=rounded(metrics.annualized_volatility),
        max_drawdown=rounded(metrics.max_drawdown),
        current_drawdown=rounded(metrics.current_drawdown),
        sharpe=rounded(metrics.sharpe),
        sortino=rounded(metrics.sortino),
        calmar=rounded(metrics.calmar),
    )


_PERIOD_MONTHS = {"3m": 3, "6m": 6, "1y": 12, "3y": 36, "5y": 60}
_SYNCED_FIXED_INCOME_TYPES = {
    "COE",
    "FIXEDINCOME",
    "FIXED_INCOME",
    "RENDA_FIXA",
}
# Unit-price moves beyond this ratio between two snapshots look like a split
# or reverse split, where the share count changes without any cash moving.
# Where no share count says which, a balance that falls further than this is
# taken as money leaving (``snapshot_balance_flows``).
_SPLIT_PRICE_RATIO = 0.6
# Prices are stored to 6 decimals: a unit price this close to the previous
# one has not moved.
_PRICE_NOISE = 1e-4
# How far below its highest a unit price must fall to say the holding is
# marked to market: a CDB's can dip by a few hundredths of a percent.
_MARKET_FALL = Decimal("0.005")
# Amounts are money: anything this small left after a sale is float residue.
_HELD_DUST = 1e-6
# A portfolio worth less than half a cent holds nothing.
_EMPTY_VALUE = 0.005
# How long a snapshot without a share count may take to show a trade (a
# weekend, a holiday, settlement) before the trade is dated the old way.
_SHOWN_WITHIN = timedelta(days=7)


def _add_months(value: date, months: int) -> date:
    month_index = value.year * 12 + value.month - 1 + months
    year, zero_based_month = divmod(month_index, 12)
    month = zero_based_month + 1
    return date(year, month, min(value.day, calendar.monthrange(year, month)[1]))


def period_start(period: str, end_date: date) -> date:
    if period == "all":
        # The trend load supplies the real inception. A distant lower bound
        # lets max(requested_start, earliest_portfolio) choose it without
        # inventing a fixed history horizon.
        return date(1900, 1, 1)
    if period == "ytd":
        return date(end_date.year, 1, 1)
    return _add_months(end_date, -_PERIOD_MONTHS[period])


def _is_synced_reserve(asset: Asset) -> bool:
    """Whether the asset is a reserve a connection syncs as an asset (ADR 0093)."""
    return asset.source != "manual" and (asset.external_id or "").startswith(
        RESERVE_ASSET_EXTERNAL_ID_PREFIX
    )


def _is_synced_fixed_income(asset: Asset) -> bool:
    """Whether a ledger-less holding reports a balance rather than a market price.

    Connected providers expose fixed-income positions as periodic balance
    snapshots. A balance reduction is a redemption/withdrawal, not a market
    loss; treating it as performance makes reallocations look like drawdowns.
    """
    if asset.source == "manual":
        return False
    metadata = asset.external_metadata or {}
    raw_type = metadata.get("type") or metadata.get("investment_type") or ""
    normalized = str(raw_type).strip().upper().replace("-", "_").replace(" ", "_")
    return normalized in _SYNCED_FIXED_INCOME_TYPES


def snapshot_position_flows(
    points: list[tuple[date, float, Optional[float]]],
) -> list[tuple[date, float]]:
    """Cash flows of a position with no trade history, from its share count.

    Fallback for holdings whose provider gave no trades that reconcile.
    ``points`` holds ``(date, value, quantity)`` ascending, one per date. When
    two consecutive snapshots both carry the broker-reported share count, the
    change in quantity priced at the newer unit value is the flow and the rest
    is performance. Snapshots without a share count yield no flow: a value
    change alone never decides whether shares were bought.
    """
    flows: list[tuple[date, float]] = []
    for (_, prev_value, prev_qty), (point_date, value, qty) in zip(points, points[1:]):
        if prev_value <= 0 or value <= 0 or not prev_qty or not qty:
            continue
        unit_value = value / qty
        price_ratio = unit_value / (prev_value / prev_qty)
        if not _SPLIT_PRICE_RATIO <= price_ratio <= 1 / _SPLIT_PRICE_RATIO:
            continue
        flow = (qty - prev_qty) * unit_value
        # Prices are stored to 6 decimals; ignore that rounding noise.
        if abs(flow) <= _PRICE_NOISE * value:
            continue
        flows.append((point_date, flow))
    return flows


def snapshot_balance_flows(
    points: list[tuple[date, float, Optional[float]]],
    *,
    marked_to_market: bool,
) -> list[tuple[date, float]]:
    """Cash flows of a synced fixed-income holding with no trade history.

    ``points`` holds ``(date, value, quantity)`` ascending, one per date.
    Where two consecutive snapshots both carry a share count, only a change
    in shares moves money, as in ``snapshot_position_flows``: a balance that
    dips and recovers on the same shares is a market move both ways, not a
    redemption followed by a gain.

    Without a share count on both sides the balance has to decide, and what
    it says depends on the holding (``_marked_to_market``). One whose unit
    price only grows (a CDB, a fund reported as one unit) falls only when
    money leaves, so a decrease is taken as a redemption and moving money to
    another holding does not read as a loss. One whose unit price was seen falling on other snapshots
    is marked to market (a Treasury bond). Its snapshots without a count are
    the ones stored before the unit price was kept, or on a day the provider
    left it out; taking each fall there as a redemption and each recovery as
    a gain compounds into a return the holding never had. So there a decrease
    is a price move, unless it is larger than a price could move between two
    snapshots, which is still a redemption.
    """
    flows: list[tuple[date, float]] = []
    for previous, current in zip(points, points[1:]):
        (_, prev_value, prev_qty), (point_date, value, qty) = previous, current
        if prev_qty and qty:
            flows.extend(snapshot_position_flows([previous, current]))
        elif prev_value > value:
            if marked_to_market and value >= prev_value * _SPLIT_PRICE_RATIO:
                continue
            flows.append((point_date, value - prev_value))
    return flows


def _unit_price_falls(prices: list[Decimal]) -> bool:
    """Whether a unit price, ascending by date, fell as a market price does.

    The fall is measured from the highest price so far, so a slow decline
    counts and a dip of a few hundredths of a percent does not. A move the
    size of a split is the share count changing, not the price: the highest
    price starts over from there.
    """
    if not prices:
        return False
    highest = previous = prices[0]
    for price in prices[1:]:
        if not _SPLIT_PRICE_RATIO <= price / previous <= 1 / _SPLIT_PRICE_RATIO:
            highest = price
        elif price <= highest * (1 - _MARKET_FALL):
            return True
        highest = max(highest, price)
        previous = price
    return False


async def _marked_to_market(session: AsyncSession, assets: list[Asset]) -> set[uuid.UUID]:
    """The holdings whose own snapshots show their unit price falling.

    Read from the stored unit prices over the whole history, never from the
    values a caller works with: gross or net, and up to whatever day, every
    reader of ``snapshot_balance_flows`` gets the same answer.
    """
    if not assets:
        return set()
    rows = (
        await session.execute(
            select(AssetValue.asset_id, AssetValue.date, AssetValue.amount, AssetValue.price)
            .where(
                AssetValue.asset_id.in_([asset.id for asset in assets]),
                asset_service.reported_values(),
            )
            .order_by(AssetValue.asset_id, AssetValue.date, AssetValue.id)
        )
    ).all()
    prices: dict[uuid.UUID, dict[date, Decimal]] = {asset.id: {} for asset in assets}
    for asset_id, point_date, amount, price in rows:
        if price is not None and price > 0 and amount > 0:
            prices[asset_id][point_date] = price
        else:
            # Last write wins, as in ``_snapshot_quantities``.
            prices[asset_id].pop(point_date, None)
    return {
        asset_id
        for asset_id, by_date in prices.items()
        if _unit_price_falls([by_date[day] for day in sorted(by_date)])
    }


def snapshot_reserve_flows(points: list[tuple[date, float]]) -> list[tuple[date, float]]:
    """Cash flows of a reserve synced as an asset (ADR 0093).

    ``points`` holds ``(date, value)`` ascending, one per date. A reserve has
    no trades and no share count, and its provider does not say which part
    of a change is yield, so every change after it first holds money is
    taken as money moved in or out: a deposit into a cofrinho never reads as
    a return, nor a withdrawal as a loss. Its first appearance is a
    contribution like any holding's.
    """
    first = next((i for i, (_, value) in enumerate(points) if value > 0), None)
    if first is None:
        return []
    held = points[first:]
    return [
        (point_date, value - prev_value)
        for (_, prev_value), (point_date, value) in zip(held, held[1:])
        if value != prev_value
    ]


def snapshot_ledger_flows(
    trades: list[tuple[date, Decimal, Decimal]],
    snapshots: list[tuple[date, float, Optional[float]]],
) -> list[tuple[date, Decimal, date]]:
    """Date each trade of a synced holding where its valuation reflects it.

    ``trades`` holds ``(date, signed quantity, cash flow)``; ``snapshots``
    the provider's valuations ``(date, value, share count or None)``
    ascending. Before the first snapshot the holding is valued from the
    ledger itself, so those trades count on their own date. Afterwards the
    cash must land on the snapshot that first includes the trade, or the
    chart shows a gain or drawdown that is really just timing. Providers
    differ: one day's snapshot already shows a same-day redemption while
    another only shows a purchase days later.

    Trades are shown in the order they were made, so each snapshot is
    matched to the ledger state, among those its pending trades lead
    through, closest to its share count, and the trades up to that state
    land on it. Trades that leave and return to that count (a buy sold
    again) wait if the next snapshots show a state in between, as a
    provider running behind would. The share count is the stored one;
    without it, a snapshot on a trade's own date is counted at that day's
    trade price, and a later one takes the trades whose cash best matches
    its change in value since the previous snapshot; one no such snapshot
    shows within a week lands on the snapshot after it. A day
    whose trades leave the share count unchanged (sell and buy back) lands
    on its own day's snapshot, as no count can show it. Trades no snapshot
    has caught up with yet are left out until one does. Each flow is
    returned as ``(snapshot date, cash, trade date)``.
    """
    by_date: dict[date, tuple[Decimal, Decimal]] = {}
    for trade_date, quantity, flow in trades:
        held_quantity, held_flow = by_date.get(trade_date, (Decimal("0"), Decimal("0")))
        by_date[trade_date] = (held_quantity + quantity, held_flow + flow)
    days = sorted(by_date.items())
    if not snapshots:
        return [(trade_date, flow, trade_date) for trade_date, (_, flow) in days]

    first_snapshot = snapshots[0][0]
    flows: list[tuple[date, Decimal, date]] = []
    position = Decimal("0")
    pending: list[tuple[date, Decimal, Decimal]] = []
    for trade_date, (quantity, flow) in days:
        if trade_date < first_snapshot:
            flows.append((trade_date, flow, trade_date))
            position += quantity
        else:
            pending.append((trade_date, quantity, flow))

    def land(count: int, on: Optional[date] = None) -> None:
        nonlocal position
        for trade_date, quantity, flow in pending[:count]:
            target = on or next((point[0] for point in snapshots if point[0] > trade_date), None)
            if target is not None:
                flows.append((target, flow, trade_date))
            position += quantity
        del pending[:count]

    previous_value: Optional[float] = None
    for snapshot_index, (point_date, value, shares) in enumerate(snapshots):
        change = None if previous_value is None else value - previous_value
        previous_value = value
        eligible = 0
        while eligible < len(pending) and pending[eligible][0] <= point_date:
            eligible += 1
        if not eligible:
            continue
        last_date, last_quantity, last_flow = pending[eligible - 1]
        if shares is None and last_date == point_date and last_quantity and last_flow:
            shares = value / float(abs(last_flow) / abs(last_quantity))
        if shares is None:
            # No count to tell by: trades before this date land here, and so
            # does a same-day round trip, which no count could show. Trades
            # are merged per day, so only the last one can be on this date.
            landed = eligible if last_date < point_date or not last_quantity else eligible - 1
            if last_date < point_date and change is not None:
                # A provider running behind (a weekend, settlement) shows the
                # trade as a move in value the size of its cash. Until one
                # does, wait; a trade never seen that way within a week is
                # dated on the snapshot after it, as before.
                overdue = 0
                while overdue < eligible and point_date - pending[overdue][0] > _SHOWN_WITHIN:
                    overdue += 1
                land(overdue)
                eligible -= overdue
                landed, shown, cash = 0, abs(change), 0.0
                for index, (_, _, flow) in enumerate(pending[:eligible], start=1):
                    cash += float(flow)
                    # Closer wins; an exact match also wins a tie, so trades
                    # whose cash nets to the change (a round trip against no
                    # move) are shown by it. A tie that is only as far off as
                    # showing nothing is not a match.
                    residual = abs(change - cash)
                    if residual < shown or residual == 0:
                        landed, shown = index, residual
        else:
            state = position
            states = [state]
            first_best, best, best_state = 0, 0, state
            best_distance = abs(shares - float(state))
            for index, (_, quantity, _) in enumerate(pending[:eligible], start=1):
                state += quantity
                states.append(state)
                distance = abs(shares - float(state))
                if distance < best_distance:
                    first_best, best, best_state, best_distance = index, index, state, distance
                elif distance == best_distance and state == best_state:
                    # Trades that leave the count where it was are shown as
                    # much as the state before them: take them along.
                    best = index
            between = [float(item) for item in states[first_best + 1 : best] if item != best_state]
            if between:
                # Trades that went away from this count and came back. A
                # provider running behind shows the states in between on its
                # next snapshots; then none of them is shown yet.
                next_trade = pending[eligible][0] if eligible < len(pending) else None
                for later_date, _, later_shares in snapshots[snapshot_index + 1 :]:
                    if later_shares is None or (next_trade is not None and later_date >= next_trade):
                        break
                    back = abs(later_shares - float(best_state))
                    if any(abs(later_shares - item) < back for item in between):
                        best = first_best
                        break
            landed = best
        land(landed, point_date)

    # Trades still pending are not in any valuation yet: counting their cash
    # now would read the missing value as a loss or a gain. They count once a
    # snapshot shows them.
    flows.sort(key=lambda item: (item[0], item[2]))
    return flows


def _native_flow(kind: str, quantity: Decimal, price: Decimal, fee: Decimal) -> Decimal:
    """The cash a trade puts into a holding, negative when it takes it out."""
    gross = quantity * price
    return gross + fee if kind == "buy" else -(gross - fee)


def _provider_snapshots(
    asset: Asset,
    values: dict[date, float],
    quantities: dict[date, float],
    first_snapshot: Optional[date],
) -> list[tuple[date, float, Optional[float]]]:
    """A synced holding's valuations as ``snapshot_ledger_flows`` reads them."""
    snapshots = [
        (point_date, value, quantities.get(point_date))
        for point_date, value in sorted(values.items())
        if first_snapshot is not None and point_date >= first_snapshot
    ]
    if asset.sell_date is not None:
        # The valuation drops to zero the day after sell_date.
        snapshots = [point for point in snapshots if point[0] <= asset.sell_date]
        snapshots.append((asset.sell_date + timedelta(days=1), 0.0, 0.0))
    return snapshots


async def _first_provider_snapshots(
    session: AsyncSession,
    assets: list[Asset],
    end_date: date,
) -> dict[uuid.UUID, date]:
    """First reported valuation per asset that is not the sync's placeholder."""
    if not assets:
        return {}
    rows = (
        await session.execute(
            select(AssetValue.asset_id, AssetValue.date)
            .where(
                AssetValue.asset_id.in_([asset.id for asset in assets]),
                AssetValue.date <= end_date,
                asset_service.reported_values(),
            )
            .order_by(AssetValue.asset_id, AssetValue.date, AssetValue.id)
        )
    ).all()
    dates_by_asset: dict[uuid.UUID, list[date]] = {}
    for asset_id, point_date in rows:
        dates_by_asset.setdefault(asset_id, []).append(point_date)
    firsts: dict[uuid.UUID, date] = {}
    for asset in assets:
        dates = dates_by_asset.get(asset.id, [])
        for index, point_date in enumerate(dates):
            if not asset_service.is_historical_seed(
                asset, point_date, index == 0, index < len(dates) - 1
            ):
                firsts[asset.id] = point_date
                break
    return firsts


async def _snapshot_quantities(
    session: AsyncSession,
    assets: list[Asset],
    end_date: date,
) -> dict[uuid.UUID, dict[date, float]]:
    """Share count per reported snapshot date, derived from the stored unit price.

    A price filled in for the holding is no snapshot: its share count
    is whatever the ledger holds that day, which may have changed since.
    """
    if not assets:
        return {}
    rows = (
        await session.execute(
            select(AssetValue.asset_id, AssetValue.date, AssetValue.amount, AssetValue.price)
            .where(
                AssetValue.asset_id.in_([asset.id for asset in assets]),
                AssetValue.date <= end_date,
                asset_service.reported_values(),
            )
            .order_by(AssetValue.asset_id, AssetValue.date, AssetValue.id)
        )
    ).all()
    quantities: dict[uuid.UUID, dict[date, float]] = {asset.id: {} for asset in assets}
    for asset_id, point_date, amount, price in rows:
        if price is not None and price > 0 and amount > 0:
            quantities[asset_id][point_date] = float(amount / price)
        else:
            # Last write wins: a later price-less row must not inherit a
            # quantity from an earlier row on the same day.
            quantities[asset_id].pop(point_date, None)
    return quantities


async def _asset_observation_starts(
    session: AsyncSession,
    assets: list[Asset],
    end_date: date,
    trend_rows: Sequence[dict],
) -> dict[str, date]:
    """Return the first observed valuation date for each asset.

    A filled-in day observes the holding only where the trend values it:
    the ledger may no longer hold shares on a day filled earlier.

    Pluggy fixed-income imports may contain a lone historical cost seed at
    ``purchase_date`` followed weeks later by the first balance snapshot.
    That seed is useful as a cost basis, but it is not a portfolio valuation:
    treating it as one dilutes all accrued profit when later contributions
    are added before the first sync.
    """
    if not assets:
        return {}
    rows = (
        await session.execute(
            select(
                AssetValue.asset_id,
                AssetValue.date,
                AssetValue.amount,
                AssetValue.source,
                AssetValue.price,
            )
            .where(
                AssetValue.asset_id.in_([asset.id for asset in assets]),
                AssetValue.date <= end_date,
            )
            .order_by(AssetValue.asset_id, AssetValue.date, AssetValue.id)
        )
    ).all()
    rows_by_asset: dict[uuid.UUID, list[tuple[date, Decimal, str, Optional[Decimal]]]] = {
        asset.id: [] for asset in assets
    }
    # A filled-in day is an observation only where it counts, and only on a
    # day the trend values the holding (ADR 0080, ADR 0113).
    has_filled = any(is_filled(source) for _, _, _, source, _ in rows)
    counted = await asset_service.filled_prices_counted(session, assets) if has_filled else set()
    trend_by_date = {str(row["date"]): row for row in trend_rows} if has_filled else {}
    bought_on: set[tuple[uuid.UUID, date]] = set()
    if has_filled:
        # The purchases a rate is checked against: the provider's own.
        purchases = await session.execute(
            select(AssetTransaction.asset_id, AssetTransaction.date)
            .join(Asset, Asset.id == AssetTransaction.asset_id)
            .where(
                AssetTransaction.asset_id.in_([asset.id for asset in assets]),
                AssetTransaction.kind == "buy",
                AssetTransaction.source == Asset.source,
            )
        )
        bought_on = {(asset_id, day) for asset_id, day in purchases.all()}

    def valued(asset_id: uuid.UUID, point_date: date) -> bool:
        value = trend_by_date.get(point_date.isoformat(), {}).get(str(asset_id))
        return isinstance(value, (int, float)) and value > 0

    for asset_id, point_date, amount, source, price in rows:
        if is_filled(source) and (asset_id not in counted or not valued(asset_id, point_date)):
            continue
        rows_by_asset[asset_id].append((point_date, amount, source, price))

    starts: dict[str, date] = {}
    for asset in assets:
        points = rows_by_asset[asset.id]
        later_dates = {point_date for point_date, _, _, _ in points}
        filled_in = any(is_filled(source) for _, _, source, _ in points)
        seed_on: Optional[date] = None
        for point_date, amount, source, price in points:
            is_historical_seed = (
                _is_synced_fixed_income(asset)
                and source == "sync"
                and asset.purchase_date == point_date
                and asset.purchase_price is not None
                # What the units held cost changes with a redemption, and the seed
                # keeps the old cost: beside filled-in days it is told by its day.
                and (amount == asset.purchase_price or (filled_in and price is None))
                and any(other_date > point_date for other_date in later_dates)
            )
            if is_historical_seed:
                seed_on = point_date
                continue
            # A fill leaves the seed's day alone, but its own first day, when it
            # comes within a week, leads on from what the trades had paid then.
            # Not a day with a purchase: a fill trusted back to that one alone
            # starts on it, and what was paid before did not agree (ADR 0096).
            # Where it did, starting a day later leaves out a day's interest.
            if (
                seed_on is not None
                and is_filled(source)
                and (asset.id, point_date) not in bought_on
                and point_date - seed_on <= _SHOWN_WITHIN
                and valued(asset.id, seed_on)
            ):
                point_date = seed_on
            starts[str(asset.id)] = point_date
            break
        else:
            if asset.purchase_date is not None:
                starts[str(asset.id)] = asset.purchase_date
    return starts


def _first_positive_dates(assets: list[Asset], trend_rows: list[dict]) -> dict[str, date]:
    starts: dict[str, date] = {}
    for row in trend_rows:
        point_date = date.fromisoformat(str(row["date"]))
        for asset in assets:
            asset_id = str(asset.id)
            if asset_id not in starts and float(row.get(asset_id, 0.0) or 0.0) > 0:
                starts[asset_id] = point_date
    return starts


def _initial_observation_boundary(
    common_start: date,
    end_date: date,
    first_positive_dates: dict[str, date],
    observation_starts: dict[str, date],
) -> date:
    """Find when every holding introduced so far has an observed valuation."""
    # The inception branch adds an empty day before the first buy so the
    # opening contribution is measured correctly. That display point has no
    # holding to observe yet, so begin the search at the first positive point
    # on or after the requested/common start.
    positive_starts = [
        max(point_date, common_start) for point_date in first_positive_dates.values()
    ]
    boundary = max(common_start, min(positive_starts, default=common_start))
    boundary = min(boundary, end_date)
    while boundary < end_date:
        next_boundary = boundary
        for asset_id, first_positive in first_positive_dates.items():
            observed = observation_starts.get(asset_id, first_positive)
            if first_positive <= boundary and observed > next_boundary:
                next_boundary = observed
        next_boundary = min(next_boundary, end_date)
        if next_boundary == boundary:
            break
        boundary = next_boundary
    return boundary


class IntradayTrade(NamedTuple):
    """A trade at a known price, splitting its day into sub-periods.

    ``revalue`` is the portfolio's move from the last mark up to the trade's
    price, ``amount`` the value bought (positive) or sold (negative) at that
    price, and ``fee`` the commission, all in the primary currency.
    """

    revalue: float
    amount: float
    fee: float = 0.0
    asset_key: str = ""


def time_weighted_returns(
    values: list[tuple[date, float]],
    contributions: dict[date, float],
    withdrawals: Optional[dict[date, float]] = None,
    *,
    fees: Optional[dict[date, float]] = None,
    opening: Optional[dict[date, float]] = None,
    intraday: Optional[dict[date, list[IntradayTrade]]] = None,
) -> list[tuple[date, float]]:
    """Cumulative time-weighted return, the standard measure brokers report.

    Each interval's return is the change in value net of the money moved in
    or out, and the intervals compound. When or how much money was added
    therefore does not affect the result: the same holdings show the same
    return whether bought in one go or over time.

    ``contributions`` are bought at the price the day is valued at, so the
    day's move up to that price belongs to what was already held, and the
    new money only joins the base afterwards. ``fees`` is the part of them
    that bought nothing (commissions), a loss on the whole portfolio at the
    moment of the buy. ``opening`` holds money bought at the previous
    valuation's price instead, which is exposed to the whole interval and
    counts from its start. Money taken out (sale proceeds, given as
    positive amounts) counts at the end of the day: a sale realises that
    day's price move, so selling everything below the last valuation is a
    loss on what was sold, not a total loss. Without ``withdrawals``,
    negative ``contributions`` are taken as the withdrawals.

    ``intraday`` lists trades made at a known price, in the order they were
    made. Each one ends a sub-period: what was held is marked to the trade's
    price, and the trade then joins or leaves the base at that price. The
    rest of the day, up to the valuation, is measured on what is left.
    """
    if withdrawals is None:
        withdrawals = {d: -flow for d, flow in contributions.items() if flow < 0}
        contributions = {d: flow for d, flow in contributions.items() if flow > 0}
    fees = fees or {}
    opening = opening or {}
    intraday = intraday or {}
    if not values:
        return []
    growth = 1.0
    previous_value = max(values[0][1], 0.0)
    output = [(values[0][0], 0.0)]
    for point_date, current_value in values[1:]:
        ending = max(current_value, 0.0) + withdrawals.get(point_date, 0.0)
        cash = contributions.get(point_date, 0.0)
        fee = min(fees.get(point_date, 0.0), cash)
        bought = cash - fee
        held = previous_value + opening.get(point_date, 0.0)
        for trade in intraday.get(point_date, ()):
            marked = max(held + trade.revalue, 0.0)
            if held > 0:
                # Marked to zero (the only holding sold for nothing) is a
                # total loss, and the return stays there.
                growth *= marked / held
            held = marked
            if trade.amount >= 0:
                held += trade.amount
                if trade.fee > 0 and held > 0:
                    # A commission bought nothing: a loss on everything held.
                    growth *= held / (held + trade.fee)
            else:
                if trade.fee > 0 and held > 0:
                    growth *= max(held - trade.fee, 0.0) / held
                held = max(held + trade.amount, 0.0)
            if held < _HELD_DUST:
                # Selling everything leaves float residue, not a holding.
                held = 0.0
        if held > 0 and ending >= bought:
            growth *= (ending - bought) / held
            if fee > 0 and ending > 0:
                growth *= ending / (ending + fee)
        elif held + cash > 0:
            # Nothing held yet (the first buy), or a buy the day's valuation
            # does not cover: measure the day on everything put in.
            growth *= ending / (held + cash)
        # Otherwise nothing was invested over the interval (before the first
        # buy, after selling everything): there is no return to measure.
        previous_value = max(current_value, 0.0)
        output.append((point_date, (growth - 1.0) * 100.0))
    return output


async def _usd_rates(
    session: AsyncSession, currency: str, first: date, last: date
) -> list[tuple[date, float]]:
    """Stored USD→currency rates covering ``first``..``last``, ascending:
    those in the range plus the closest one on either side of it."""
    if currency == "USD":
        return [(first, 1.0)]
    quoted = select(FxRate.date, FxRate.rate).where(
        FxRate.base_currency == "USD", FxRate.quote_currency == currency
    )
    before = (
        await session.execute(
            quoted.where(FxRate.date < first).order_by(FxRate.date.desc()).limit(1)
        )
    ).all()
    within = (
        await session.execute(
            quoted.where(FxRate.date >= first, FxRate.date <= last).order_by(FxRate.date)
        )
    ).all()
    after = (
        await session.execute(quoted.where(FxRate.date > last).order_by(FxRate.date).limit(1))
    ).all()
    return [(point_date, float(rate)) for point_date, rate in [*before, *within, *after]]


async def _in_portfolio_currency(
    session: AsyncSession,
    history: list[BenchmarkHistoryPoint],
    primary_currency: str,
    on_dates: Iterable[date] = (),
) -> Optional[list[tuple[date, float]]]:
    """A benchmark's values in the portfolio's currency, at each day's rate.

    An index quoted in another currency is not comparable with the
    portfolio until its return includes the currency move, as the
    portfolio's own foreign holdings do. Each day uses the stored rate the
    rest of the app would (that day's, else the closest before, else the
    first after). None when either currency has no stored rate at all; a
    source that does not name its currency is taken as already matching.

    ``on_dates`` are the other dates the benchmark is compared on. A date
    with no close carries the last close forward in the index's own
    currency and converts it at that date's rate, as a foreign holding
    valued that day would be; carrying the converted value instead would
    leave the currency move since the close out of the benchmark only.
    """
    currency = history[0].currency
    pairs = [(point.date, point.value) for point in history]
    if not currency or currency == primary_currency:
        return pairs
    close_dates = [point_date for point_date, _ in pairs]
    known = set(close_dates)
    carried = [
        (point_date, pairs[bisect_right(close_dates, point_date) - 1][1])
        for point_date in sorted(set(on_dates))
        if point_date > close_dates[0] and point_date not in known
    ]
    pairs = sorted(pairs + carried)
    first, last = pairs[0][0], pairs[-1][0]
    source = await _usd_rates(session, currency, first, last)
    target = await _usd_rates(session, primary_currency, first, last)
    if not source or not target:
        return None

    def rate_on(rates: list[tuple[date, float]], target_date: date) -> float:
        index = bisect_right(rates, (target_date, float("inf"))) - 1
        return rates[max(index, 0)][1]

    return [
        (point_date, value * rate_on(target, point_date) / rate_on(source, point_date))
        for point_date, value in pairs
    ]


def _benchmark_index_returns(
    history: list[tuple[date, float]],
    start_date: date,
    end_date: date,
    extra_dates: set[date],
) -> list[tuple[date, float]]:
    """The benchmark's own change since the period start.

    A time-weighted portfolio return is independent of cash flows, so it is
    compared with the index itself rather than a shadow portfolio.
    """
    prices = _benchmark_prices(history, start_date, end_date, extra_dates)
    if not prices:
        return []
    baseline = prices[0][1]
    return [(point_date, (price / baseline - 1.0) * 100.0) for point_date, price in prices]


def _benchmark_lookback_start(start_date: date) -> date:
    """Seven calendar days before a period, clamped to the first representable date."""
    return date.fromordinal(max(date.min.toordinal(), start_date.toordinal() - 7))


def _benchmark_risk_returns(
    prices: list[tuple[date, float]],
    observation_dates: set[date],
    start_date: date,
    end_date: date,
) -> list[tuple[date, float]]:
    """Benchmark returns on the portfolio's risk observation dates.

    The displayed series carries the last close across weekends, holidays and
    portfolio valuation dates so it can be drawn as a line. Those filled
    points are not new market observations. Risk instead samples the benchmark
    on exactly the dates the portfolio contributes: the last known close is
    carried to each one, so both series describe the same intervals.
    """

    baseline = _last_on_or_before(prices, start_date)
    if baseline is None or baseline[1] <= 0:
        return []
    dates = sorted(
        {
            start_date,
            *(
                point_date
                for point_date in observation_dates
                if start_date < point_date <= end_date
            ),
        }
    )
    if len(dates) < 2:
        return []
    base = baseline[1]
    points: list[tuple[date, float]] = []
    for point_date in dates:
        price = _last_on_or_before(prices, point_date)
        if price is None:
            continue
        points.append((point_date, (price[1] / base - 1.0) * 100.0))
    return points


def _benchmark_prices(
    history: list[tuple[date, float]],
    start_date: date,
    end_date: date,
    extra_dates: set[date],
) -> list[tuple[date, float]]:
    """The benchmark's price as of each date of the period, from its start."""
    baseline = _last_on_or_before(history, start_date)
    if baseline is None:
        baseline = next((point for point in history if point[0] >= start_date), None)
    if baseline is None or baseline[1] <= 0:
        return []

    dates = sorted(
        {start_date, end_date}
        | {point_date for point_date, _ in history if start_date <= point_date <= end_date}
        | {point_date for point_date in extra_dates if start_date <= point_date <= end_date}
    )
    price = baseline[1]
    history_index = 0
    output: list[tuple[date, float]] = []
    for point_date in dates:
        while history_index < len(history) and history[history_index][0] <= point_date:
            if history[history_index][0] >= baseline[0]:
                price = history[history_index][1]
            history_index += 1
        output.append((point_date, price))
    return output


_BENCHMARK_ERROR_PRIORITY: dict[BenchmarkSourceError, int] = {
    "rate_limited": 0,
    "unavailable": 1,
    "no_fx_rate": 2,
    "no_data": 3,
}


def _component_start(pairs: list[tuple[date, float]], portfolio_start: date) -> date:
    baseline = _last_on_or_before(pairs, portfolio_start)
    return max(portfolio_start, baseline[0] if baseline is not None else pairs[0][0])


def _blended_benchmark_returns(
    component_series: list[tuple[list[tuple[date, float]], float]],
    start_date: date,
    end_date: date,
    rebalance_dates: set[date],
    valuation_dates: Optional[set[date]] = None,
) -> list[tuple[date, float]]:
    """Daily-rebalanced constant-weight blended cumulative return series.

    Each component is ``(pairs_in_primary_currency, weight_fraction)`` with
    weights summing to 1.0. Rebalances only on ``{start_date, end_date}`` plus
    ``rebalance_dates`` within the window (each component's own native close
    dates), so other benchmarks or portfolio dates cannot inject intermediate
    FX rebalancing. On any additional ``valuation_dates`` between rebalance
    dates, the blend is marked to market against the last rebalance without
    resetting weights, preserving exact rebalance-date returns.
    If any component lacks a positive baseline on or before ``start_date``,
    returns ``[]``.
    """
    if not component_series:
        return []
    baselines: list[tuple[date, float]] = []
    for pairs, _ in component_series:
        baseline = _last_on_or_before(pairs, start_date)
        if baseline is None or baseline[1] <= 0:
            return []
        baselines.append(baseline)

    rebalance_set = {start_date, end_date} | {
        d for d in rebalance_dates if start_date <= d <= end_date
    }
    extra_valuation = {
        d for d in (valuation_dates or set()) if start_date <= d <= end_date
    }
    dates = sorted(rebalance_set | extra_valuation)
    first_date = dates[0]
    indexes: list[int] = []
    rebalance_prices: list[float] = []
    current_prices: list[float] = []
    for (pairs, _), baseline in zip(component_series, baselines, strict=True):
        index = 0
        price = baseline[1]
        while index < len(pairs) and pairs[index][0] <= first_date:
            price = pairs[index][1]
            index += 1
        indexes.append(index)
        rebalance_prices.append(price)
        current_prices.append(price)

    growth = 1.0
    output: list[tuple[date, float]] = [(first_date, 0.0)]
    for point_date in dates[1:]:
        blended_return = 0.0
        for i, (pairs, weight) in enumerate(component_series):
            index = indexes[i]
            price = current_prices[i]
            while index < len(pairs) and pairs[index][0] <= point_date:
                price = pairs[index][1]
                index += 1
            indexes[i] = index
            current_prices[i] = price
            base_price = rebalance_prices[i]
            if base_price > 0:
                component_return = -1.0 if price <= 0 else (price / base_price) - 1.0
            else:
                component_return = 0.0
            blended_return += weight * component_return
        valued_growth = max(growth * (1.0 + blended_return), 0.0)
        output.append((point_date, (valued_growth - 1.0) * 100.0))
        if point_date in rebalance_set:
            growth = valued_growth
            rebalance_prices = list(current_prices)
    return output


def _benchmark_shadow_portfolio(
    history: list[tuple[date, float]],
    start_date: date,
    end_date: date,
    start_value: float,
    flows: dict[date, Legs],
    extra_dates: set[date],
    *,
    opening: Optional[dict[date, float]] = None,
    exits: Iterable[date] = (),
) -> tuple[list[tuple[date, float]], dict[date, Legs]]:
    """The benchmark held with the portfolio's own money, for a money-weighted
    comparison.

    A money-weighted return depends on when money moved, so the index alone
    is not comparable with it. Instead the benchmark is bought with what the
    portfolio held at the start and with every later contribution, at that
    day's price, and sold for every withdrawal; on a day with both, it buys
    first. ``opening`` is the part of
    a day's money the portfolio bought at its previous valuation's price
    (a trade only a later snapshot reflects): the shadow buys it at the
    benchmark's price as of that valuation too, so the move in between
    counts for both. On ``exits``, the days the portfolio sold everything,
    the shadow sells everything as well, so neither keeps compounding after
    the other has stopped. Otherwise a withdrawal larger than the shadow
    holds (the portfolio did better) only takes out what is there.
    Returns its value per date and the money actually moved.
    """
    prices = _benchmark_prices(history, start_date, end_date, extra_dates | set(flows))
    if not prices:
        return [], {}
    opening = opening or {}
    exits = set(exits)
    valuations = sorted(extra_dates)
    units = max(start_value, 0.0) / prices[0][1]
    values: list[tuple[date, float]] = []
    moved: dict[date, Legs] = {}
    for point_date, price in prices:
        if point_date <= start_date:
            values.append((point_date, units * price))
            continue
        put_in, taken_out = flows.get(point_date, (0.0, 0.0))
        # The opening purchase is part of the money put in that day.
        at_open = min(max(opening.get(point_date, 0.0), 0.0), put_in)
        if at_open > 0:
            previous = bisect_right(valuations, point_date - timedelta(days=1))
            as_of = (
                _last_on_or_before(prices, valuations[previous - 1]) if previous else None
            )
            open_price = as_of[1] if as_of is not None else prices[0][1]
            units += at_open / open_price
        if put_in > at_open:
            units += (put_in - at_open) / price
        sold = 0.0
        if point_date in exits:
            sold = units * price
            units = 0.0
        elif taken_out > 0:
            sold = min(taken_out, units * price)
            units = max(units - sold / price, 0.0)
        if put_in or sold:
            moved[point_date] = (put_in, sold)
        values.append((point_date, units * price))
    return values, moved


T = TypeVar("T")


def _last_on_or_before(points: list[tuple[date, T]], target: date) -> Optional[tuple[date, T]]:
    result: Optional[tuple[date, T]] = None
    for point in points:
        if point[0] > target:
            break
        result = point
    return result


def _return_since(cumulative: list[tuple[date, float]], since: date) -> Optional[float]:
    """The return from ``since`` to the last point of a cumulative series.

    Cumulative time-weighted returns compound, so the part after ``since``
    is the ratio of the growth factors, using the value as of that date.
    None when nothing was left to grow from (a total loss by then).
    """
    if not cumulative:
        return None
    as_of = _last_on_or_before(cumulative, since)
    growth_before = 1.0 + (as_of[1] if as_of is not None else 0.0) / 100.0
    if growth_before <= 0:
        return None
    return ((1.0 + cumulative[-1][1] / 100.0) / growth_before - 1.0) * 100.0


def _interval_return(cumulative: list[tuple[date, float]], index: int) -> float:
    """The simple return between two adjacent cumulative-return points."""
    before = 1.0 + cumulative[index - 1][1] / 100.0
    after = 1.0 + cumulative[index][1] / 100.0
    return after / before - 1.0 if before > 0 else 0.0


def _carino_factor(period_return: float) -> float:
    """Convert arithmetic interval contributions to a linked period result."""
    if abs(period_return) < 1e-12:
        return 1.0
    return math.log1p(period_return) / period_return


def _holding_contribution(
    portfolio_values: list[tuple[date, float]],
    portfolio_returns: list[tuple[date, float]],
    holding_values: list[tuple[date, float]],
    holding_returns: list[tuple[date, float]],
    start_date: date,
    portfolio_start: date,
    portfolio_opening: dict[date, float],
    holding_opening: dict[date, float],
    total_portfolio_returns: Optional[list[tuple[date, float]]] = None,
    total_portfolio_start: Optional[date] = None,
    portfolio_contributions: Optional[dict[date, float]] = None,
    portfolio_withdrawals: Optional[dict[date, float]] = None,
    portfolio_fees: Optional[dict[date, float]] = None,
    holding_contributions: Optional[dict[date, float]] = None,
    holding_withdrawals: Optional[dict[date, float]] = None,
    holding_fees: Optional[dict[date, float]] = None,
    portfolio_intraday: Optional[dict[date, list[IntradayTrade]]] = None,
    holding_asset_id: Optional[str] = None,
) -> Optional[float]:
    """Link a holding's sub-period returns into the portfolio return.

    A market trade splits its day where it happened. The holding then has one
    weight before the trade and another after it, exactly as the portfolio TWR
    does, so a sale removes capital without being mistaken for performance.
    """
    if len(portfolio_returns) < 2 or len(holding_returns) < 2:
        return None
    portfolio_period = _return_since(
        total_portfolio_returns or portfolio_returns,
        total_portfolio_start or portfolio_start,
    )
    if portfolio_period is None:
        return None
    if portfolio_period <= -100.0:
        return None
    total_factor = _carino_factor(portfolio_period / 100.0)
    linked = 0.0

    def link(
        base_total: float,
        base_holding: float,
        ending_total: float,
        ending_holding: float,
    ) -> None:
        nonlocal linked
        if base_total <= _EMPTY_VALUE:
            return
        portfolio_interval = ending_total / base_total - 1.0
        # Weight times return. Written as the change over the portfolio's base
        # so a holding that enters at a value other than its cost still counts.
        linked += (
            (ending_holding - base_holding)
            / base_total
            * _carino_factor(portfolio_interval)
        )

    for index in range(1, len(portfolio_returns)):
        point_date = portfolio_returns[index][0]
        if point_date <= start_date:
            continue
        held_total = portfolio_values[index - 1][1] + portfolio_opening.get(point_date, 0.0)
        held = holding_values[index - 1][1] + holding_opening.get(point_date, 0.0)

        for trade in (portfolio_intraday or {}).get(point_date, ()):
            before_total, before_holding = held_total, held
            held_total = max(held_total + trade.revalue, 0.0)
            belongs_to_holding = trade.asset_key == holding_asset_id
            if belongs_to_holding:
                held = max(held + trade.revalue, 0.0)
            link(before_total, before_holding, held_total, held)

            if trade.amount >= 0:
                held_total += trade.amount
                if belongs_to_holding:
                    held += trade.amount
                if trade.fee > 0 and held_total > 0:
                    link(
                        held_total + trade.fee,
                        held + trade.fee if belongs_to_holding else held,
                        held_total,
                        held,
                    )
            else:
                if trade.fee > 0 and held_total > 0:
                    # The fee reduces this subperiod's growth only. Sale
                    # proceeds leave at gross; TWR does not take the fee out
                    # of the capital carried into the next mark.
                    # The seller bears the full fee even when it exceeds its
                    # marked value; this ratio does not become carried capital.
                    holding_after_fee = held - trade.fee if belongs_to_holding else held
                    link(
                        held_total,
                        held,
                        max(held_total - trade.fee, 0.0),
                        holding_after_fee,
                    )
                held_total = max(held_total + trade.amount, 0.0)
                if belongs_to_holding:
                    held = max(held + trade.amount, 0.0)
            if held_total < _HELD_DUST:
                held_total = 0.0
            if held < _HELD_DUST:
                held = 0.0

        ending_total = max(portfolio_values[index][1], 0.0) + (
            portfolio_withdrawals or {}
        ).get(point_date, 0.0)
        cash = (portfolio_contributions or {}).get(point_date, 0.0)
        fee = min((portfolio_fees or {}).get(point_date, 0.0), cash)
        bought = cash - fee
        if held_total > 0 and ending_total >= bought:
            linked_total = ending_total - bought
            ending_holding = max(holding_values[index][1], 0.0) + (
                holding_withdrawals or {}
            ).get(point_date, 0.0)
            holding_cash = (holding_contributions or {}).get(point_date, 0.0)
            holding_fee = min(
                (holding_fees or {}).get(point_date, 0.0), holding_cash
            )
            holding_bought = holding_cash - holding_fee
            if held > 0 and ending_holding < holding_bought:
                # The close cannot reconcile the purchase at its trade value.
                # Returning zero here would erase the holding's loss; omit the
                # attribution rather than publish an unreconciled figure.
                return None
            linked_holding = ending_holding - holding_bought
            link(held_total, held, linked_total, linked_holding)
            if fee > 0 and ending_total > 0:
                link(
                    ending_total + fee,
                    linked_holding + holding_fee,
                    ending_total,
                    linked_holding,
                )
        else:
            # Match TWR's fallback: a portfolio opening from zero, or a close
            # that does not yet cover its regular contribution, is measured on
            # the full opening base plus the cash put in.
            ending_holding = max(holding_values[index][1], 0.0) + (
                holding_withdrawals or {}
            ).get(point_date, 0.0)
            holding_cash = (holding_contributions or {}).get(point_date, 0.0)
            link(
                held_total + cash,
                held + holding_cash,
                ending_total,
                ending_holding,
            )
    return linked / total_factor * 100.0 if abs(total_factor) > 1e-12 else None


def _fill_aligned_series(
    portfolio: list[tuple[date, float]],
    benchmark: list[tuple[date, float]],
    start_date: date,
    end_date: date,
) -> list[PortfolioPerformancePoint]:
    return _fill_aligned_series_multi(
        portfolio,
        {"benchmark": benchmark},
        start_date,
        end_date,
    )


def _fill_aligned_series_multi(
    portfolio: list[tuple[date, float]],
    benchmarks: dict[str, list[tuple[date, float]]],
    start_date: date,
    end_date: date,
) -> list[PortfolioPerformancePoint]:
    """Align every series on one union of dates and fill values forward.

    A benchmark only appears from its own first date on: before it, the
    point carries no value for it rather than a made-up 0.
    """
    first_key = next(iter(benchmarks), None)
    dates = sorted(
        {start_date, end_date}
        | {d for d, _ in portfolio if start_date <= d <= end_date}
        | {d for series in benchmarks.values() for d, _ in series if start_date <= d <= end_date}
    )
    points: list[PortfolioPerformancePoint] = []
    portfolio_index = 0
    portfolio_value = 0.0
    benchmark_indexes = {key: 0 for key in benchmarks}
    benchmark_values: dict[str, float] = {}
    for point_date in dates:
        while portfolio_index < len(portfolio) and portfolio[portfolio_index][0] <= point_date:
            portfolio_value = portfolio[portfolio_index][1]
            portfolio_index += 1
        for key, series in benchmarks.items():
            index = benchmark_indexes[key]
            while index < len(series) and series[index][0] <= point_date:
                benchmark_values[key] = series[index][1]
                index += 1
            benchmark_indexes[key] = index
        rounded_benchmarks = {key: round(value, 6) for key, value in benchmark_values.items()}
        points.append(
            PortfolioPerformancePoint(
                date=point_date,
                portfolio=round(portfolio_value, 6),
                benchmark=rounded_benchmarks.get(first_key) if first_key else None,
                benchmarks=rounded_benchmarks,
            )
        )
    return points


class LaggingBuy(NamedTuple):
    """A synced holding's purchase that only a later snapshot shows.

    Its cash, ``fee`` included, is in ``CashFlows.opening`` on ``shown_on``,
    in the primary currency.
    """

    traded_on: date
    shown_on: date
    amount: float
    fee: float
    asset_key: str = ""


def _carry_lagging_buys(
    values: list[tuple[date, float]],
    contributions: dict[date, float],
    fees: dict[date, float],
    opening: dict[date, float],
    lagging_buys: list[LaggingBuy],
) -> tuple[list[tuple[date, float]], dict[date, float], dict[date, float], dict[date, float]]:
    """Time the purchases only a later snapshot shows on the valuations in
    between, for the time-weighted chain (issue #2529).

    Such a purchase counts from the valuation before its snapshot
    (``opening``), which holds while nothing else is valued in between. When
    another holding is, the days in between are measured on a book without
    that money and the last one adds it to its base, so the other holdings'
    moves count on too small a base. Instead the purchase joins on the first
    valuation on or after its trade, bought at what its holding's snapshot
    still says (its commission a loss then), and is carried at that cost
    until the snapshot that shows it. Returns the values and flows to chain.
    """
    dates = [point_date for point_date, _ in values]
    carried = [0.0] * len(values)
    contributions, fees, opening = dict(contributions), dict(fees), dict(opening)
    for buy in lagging_buys:
        joined = next(
            (
                index
                for index in range(1, len(dates))
                if buy.traded_on <= dates[index] < buy.shown_on
            ),
            None,
        )
        if joined is None:
            continue
        opening[buy.shown_on] = opening.get(buy.shown_on, 0.0) - buy.amount
        joined_on = dates[joined]
        fee = min(buy.fee, buy.amount)
        contributions[joined_on] = contributions.get(joined_on, 0.0) + buy.amount
        if fee > 0:
            fees[joined_on] = fees.get(joined_on, 0.0) + fee
        index = joined
        while index < len(dates) and dates[index] < buy.shown_on:
            carried[index] += buy.amount - fee
            index += 1
    return (
        [
            (point_date, value + extra)
            for (point_date, value), extra in zip(values, carried, strict=True)
        ],
        contributions,
        fees,
        opening,
    )


class MarketTrade(NamedTuple):
    """A trade in a market-priced holding, in the primary currency.

    ``mark`` is the holding marked to the trade's price just before it, and
    ``amount`` the value bought (positive) or sold (negative) at that price.
    A trade at no price says nothing about what the holding is worth, so
    its ``mark`` is None: a buy (free shares, such as a split recorded as a
    buy) leaves the holding's value as it was, and a sale (a write-off)
    takes ``written_off``, the share of the holding sold, out of it.
    """

    asset_key: str
    mark: Optional[float]
    amount: float
    fee: float
    written_off: float = 0.0


@dataclass
class CashFlows:
    """Money moved into and out of the holdings, per date.

    All amounts are positive and in the primary currency; see
    ``time_weighted_returns`` for how each kind is timed. Contributions and
    withdrawals are kept apart rather than netted so a same-day buy and
    sale still each count at their own end of the day. ``trades`` holds the
    market-priced trades in ledger order, which split their day at each
    trade's price instead.
    """

    contributions: dict[date, float] = field(default_factory=dict)
    withdrawals: dict[date, float] = field(default_factory=dict)
    fees: dict[date, float] = field(default_factory=dict)
    opening: dict[date, float] = field(default_factory=dict)
    # Earliest trade behind each ``opening`` amount: until that valuation the
    # holding's snapshots do not show the money yet.
    opening_since: dict[date, date] = field(default_factory=dict)
    trades: dict[date, list[MarketTrade]] = field(default_factory=dict)
    dates: set[date] = field(default_factory=set)
    # The purchases in ``opening`` a synced holding made before the snapshot
    # that shows them; see ``_carry_lagging_buys``.
    lagging_buys: list[LaggingBuy] = field(default_factory=list)
    # Payouts on a day their holding was also traded, per holding. They count
    # with that day's first trade; any other payout is in ``withdrawals``.
    trade_day_payouts: dict[date, dict[str, float]] = field(default_factory=dict)
    by_asset: dict[str, "CashFlows"] = field(default_factory=dict, repr=False)

    def for_asset(self, asset_key: str) -> "CashFlows":
        """The same flow book restricted to one holding."""
        target = self.by_asset.get(asset_key)
        if target is None:
            target = CashFlows()
            self.by_asset[asset_key] = target
        return target

    def legs(self) -> dict[date, Legs]:
        """Money put in and money taken out per date, kept apart, for a
        money-weighted return: a same-day buy and sale are two amounts, so
        a day trade that lost 1% reads as that, not as all of its net cost
        lost. Every flow counts on the date it is recorded at, the first
        valuation that reflects it. A market trade's fee is paid on top of a
        buy and comes off a sale's proceeds."""
        legs: dict[date, Legs] = {}
        for point_date in self.dates:
            put_in = self.contributions.get(point_date, 0.0) + self.opening.get(point_date, 0.0)
            taken_out = self.withdrawals.get(point_date, 0.0)
            for trade in self.trades.get(point_date, ()):
                cash = trade.amount + trade.fee
                if cash >= 0:
                    put_in += cash
                else:
                    taken_out -= cash
            taken_out += sum(self.trade_day_payouts.get(point_date, {}).values())
            legs[point_date] = (put_in, taken_out)
        return legs


async def _cash_flows(
    session: AsyncSession,
    assets: list[Asset],
    trend_rows: list[dict],
    primary_currency: str,
    start_date: date,
    end_date: date,
    *,
    use_gross_values: bool = False,
    liquidate_on_sale_day: bool = False,
) -> CashFlows:
    """Money moved into and out of the holdings, per date.

    A holding without a ledger leaves through its sale proceeds the day after
    sell_date, when the performance series values it at 0. With
    ``liquidate_on_sale_day`` the proceeds leave on sell_date itself, the day
    the portfolio chart drops the holding (the "Invested" line needs that).
    """
    asset_ids = [asset.id for asset in assets]
    tx_rows = list(
        (
            await session.execute(
                select(AssetTransaction)
                .where(AssetTransaction.asset_id.in_(asset_ids))
                .order_by(AssetTransaction.date, AssetTransaction.created_at, AssetTransaction.id)
            )
        )
        .scalars()
        .all()
    )
    tx_asset_ids = {tx.asset_id for tx in tx_rows}
    asset_by_id = {asset.id: asset for asset in assets}
    flows = CashFlows()
    rate_cache: dict[tuple[str, date], Decimal] = {}

    async def in_primary(amount: Decimal, currency: str, target_date: date) -> float:
        if currency == primary_currency:
            return float(amount)
        key = (currency, target_date)
        rate = rate_cache.get(key)
        if rate is None:
            _, rate = await convert(
                session,
                Decimal("1"),
                currency,
                primary_currency,
                target_date,
                allow_fetch=False,
            )
            rate_cache[key] = rate
        return float(amount * rate)

    async def add_flow(
        asset: Asset,
        point_date: date,
        native_flow: Decimal,
        *,
        fee: Decimal = Decimal("0"),
        at_open: bool = False,
        trade_date: Optional[date] = None,
    ) -> None:
        if not start_date < point_date <= end_date:
            return
        converted = await in_primary(native_flow, asset.currency, point_date)
        converted_fee = await in_primary(fee, asset.currency, point_date) if fee else 0.0
        for target in (flows, flows.for_asset(str(asset.id))):
            record(
                target,
                point_date,
                converted,
                fee=converted_fee,
                at_open=at_open,
                trade_date=trade_date,
            )

    def record(
        target: CashFlows,
        point_date: date,
        amount: float,
        *,
        fee: float = 0.0,
        at_open: bool = False,
        trade_date: Optional[date] = None,
    ) -> None:
        def add(target: dict[date, float], value: float) -> None:
            target[point_date] = target.get(point_date, 0.0) + value

        if amount > 0 and at_open:
            # Bought at the previous valuation's price: its fee is already
            # part of the base the interval is measured on.
            add(target.opening, amount)
            if trade_date is not None:
                since = target.opening_since.get(point_date, trade_date)
                target.opening_since[point_date] = min(since, trade_date)
        elif amount > 0:
            add(target.contributions, amount)
            if fee > 0:
                add(target.fees, min(fee, amount))
        elif amount < 0:
            add(target.withdrawals, -amount)
        target.dates.add(point_date)

    # Market-priced holdings are valued from the ledger itself, and each
    # trade has its own price, so a trade splits its day there (see
    # ``time_weighted_returns``). Synced holdings are valued from provider
    # snapshots; their trades are aligned to those below.
    snapshot_ledger_trades: dict[uuid.UUID, list[tuple[date, Decimal, Decimal]]] = {}
    snapshot_ledger_fees: dict[tuple[uuid.UUID, date], Decimal] = {}
    positions: dict[uuid.UUID, Decimal] = {}
    # Replay in ledger order: a day's split before that day's trades. Trades
    # saved together (an import) share a timestamp and have no order of
    # their own. There, sales of other holdings go first, as they fund the
    # buys, and a holding's own buys precede its sales, so a sale never
    # comes before the buy that gave it the shares.
    batch_buys = {(tx.asset_id, tx.date, tx.created_at) for tx in tx_rows if tx.kind == "buy"}

    def ledger_order(tx: AssetTransaction) -> tuple:
        if tx.kind == "buy":
            rank = 1
        elif (tx.asset_id, tx.date, tx.created_at) in batch_buys:
            rank = 2
        else:
            rank = 0
        return (tx.date, tx.kind != "split", tx.created_at is None, tx.created_at, rank)

    tx_rows.sort(key=ledger_order)
    for tx in tx_rows:
        asset = asset_by_id.get(tx.asset_id)
        if asset is None:
            continue
        if tx.kind == "split":
            # A split changes the units held, not the money in the holding.
            if tx.old_units and tx.new_units:
                positions[asset.id] = asset_service.split_units(
                    positions.get(asset.id, Decimal("0")), tx.old_units, tx.new_units,
                    legacy_precision=bool(tx.legacy_quantity_precision),
                )
            continue
        quantity = Decimal(str(tx.quantity))
        gross = quantity * Decimal(str(tx.price))
        fee = Decimal(str(tx.fee or 0))
        native_flow = _native_flow(tx.kind, quantity, Decimal(str(tx.price)), fee)
        # A sale's fee already comes off its proceeds.
        buy_fee = fee if tx.kind == "buy" else Decimal("0")
        if asset.valuation_method == "market_price":
            held_before = positions.get(asset.id, Decimal("0"))
            positions[asset.id] = held_before + (quantity if tx.kind == "buy" else -quantity)
            if start_date < tx.date <= end_date:
                price = Decimal(str(tx.price))
                written_off = 0.0
                if price > 0:
                    mark = await in_primary(
                        max(held_before, Decimal("0")) * price, asset.currency, tx.date
                    )
                else:
                    mark = None
                    if tx.kind == "sell" and held_before > 0:
                        written_off = float(min(quantity / held_before, Decimal("1")))
                amount = await in_primary(gross, asset.currency, tx.date)
                converted_fee = await in_primary(fee, asset.currency, tx.date) if fee else 0.0
                for target in (flows, flows.for_asset(str(asset.id))):
                    target.trades.setdefault(tx.date, []).append(
                        MarketTrade(
                            str(asset.id),
                            mark,
                            amount if tx.kind == "buy" else -amount,
                            converted_fee,
                            written_off,
                        )
                    )
                    target.dates.add(tx.date)
        else:
            signed = quantity if tx.kind == "buy" else -quantity
            snapshot_ledger_trades.setdefault(asset.id, []).append((tx.date, signed, native_flow))
            key = (asset.id, tx.date)
            snapshot_ledger_fees[key] = snapshot_ledger_fees.get(key, Decimal("0")) + buy_fee
    snapshot_ledger_assets = [asset for asset in assets if asset.id in snapshot_ledger_trades]
    # Per sold holding, the days of the trades no valuation showed before it
    # left.
    pending_at_exit: dict[uuid.UUID, set[date]] = {}
    ledger_values = await asset_service._load_asset_native_values(
        session,
        snapshot_ledger_assets,
        up_to_date=end_date,
        use_gross=use_gross_values,
    )
    ledger_quantities = await _snapshot_quantities(session, snapshot_ledger_assets, end_date)
    first_snapshots = await _first_provider_snapshots(session, snapshot_ledger_assets, end_date)
    for asset in snapshot_ledger_assets:
        first_snapshot = first_snapshots.get(asset.id)
        quantities = ledger_quantities[asset.id]
        values_by_date = dict(ledger_values[str(asset.id)])
        snapshots = _provider_snapshots(asset, values_by_date, quantities, first_snapshot)
        ledger_flows = snapshot_ledger_flows(snapshot_ledger_trades[asset.id], snapshots)
        if asset.sell_date is not None:
            # The holding is gone the day after sell_date, so a trade no
            # valuation ever showed (a buy the provider never counted) is
            # settled then too, rather than left out.
            exit_day = asset.sell_date + timedelta(days=1)
            settled = {trade_date for _, _, trade_date in ledger_flows}
            unsettled: dict[date, Decimal] = {}
            for trade_date, _, native_flow in snapshot_ledger_trades[asset.id]:
                if trade_date not in settled and trade_date <= asset.sell_date:
                    unsettled[trade_date] = unsettled.get(trade_date, Decimal("0")) + native_flow
            ledger_flows += [
                (exit_day, native_flow, trade_date)
                for trade_date, native_flow in sorted(unsettled.items())
            ]
        for point_date, native_flow, trade_date in ledger_flows:
            if asset.sell_date is not None and point_date > asset.sell_date:
                # No valuation showed this trade before the holding left. It
                # leaves with the exit's own cash, on sell_date when that does.
                if liquidate_on_sale_day:
                    point_date = asset.sell_date
                pending_at_exit.setdefault(asset.id, set()).add(trade_date)
            # A trade only a later snapshot reflects was made at the price
            # of the one before, so it is exposed to the move between them.
            await add_flow(
                asset,
                point_date,
                native_flow,
                fee=snapshot_ledger_fees.get((asset.id, trade_date), Decimal("0")),
                at_open=point_date > trade_date,
                trade_date=trade_date,
            )
            if (
                point_date > trade_date
                and native_flow > 0
                and start_date < point_date <= end_date
                and trade_date not in pending_at_exit.get(asset.id, ())
            ):
                lagging_fee = snapshot_ledger_fees.get((asset.id, trade_date), Decimal("0"))
                flows.lagging_buys.append(
                    LaggingBuy(
                        trade_date,
                        point_date,
                        await in_primary(native_flow, asset.currency, point_date),
                        await in_primary(lagging_fee, asset.currency, point_date)
                        if lagging_fee
                        else 0.0,
                        str(asset.id),
                    )
                )

    # Connected fixed-income holdings arrive as balance snapshots without a
    # transaction ledger. A redemption or purchase shows in the share count
    # when the provider reports one, and otherwise only as a lower balance
    # (see ``snapshot_balance_flows``).
    synced_fixed_income = [
        asset
        for asset in assets
        if asset.id not in tx_asset_ids
        and _is_synced_fixed_income(asset)
        and not _is_synced_reserve(asset)
    ]
    native_values = await asset_service._load_asset_native_values(
        session,
        synced_fixed_income,
        up_to_date=end_date,
        use_gross=use_gross_values,
    )
    fixed_income_quantities = await _snapshot_quantities(session, synced_fixed_income, end_date)
    marked_to_market = await _marked_to_market(session, synced_fixed_income)
    for asset in synced_fixed_income:
        # Last-write-wins for providers that update a same-day snapshot.
        values_by_date = {point_date: value for point_date, value in native_values[str(asset.id)]}
        quantities = fixed_income_quantities[asset.id]
        points = [
            (point_date, value, quantities.get(point_date))
            for point_date, value in sorted(values_by_date.items())
        ]
        for point_date, native_flow in snapshot_balance_flows(
            points, marked_to_market=asset.id in marked_to_market
        ):
            await add_flow(asset, point_date, Decimal(str(native_flow)))

    # Connected market holdings (stocks, ETFs) without a reconciled trade
    # history: buying more shares raises the valuation exactly like a price
    # rally would, so use the reported share count to tell them apart.
    # Reserves synced as assets: every change is money moved in or out.
    synced_reserves = [
        asset for asset in assets if asset.id not in tx_asset_ids and _is_synced_reserve(asset)
    ]
    reserve_values = await asset_service._load_asset_native_values(
        session,
        synced_reserves,
        up_to_date=end_date,
        use_gross=use_gross_values,
    )
    for asset in synced_reserves:
        values_by_date = {point_date: value for point_date, value in reserve_values[str(asset.id)]}
        reserve_points = [
            (point_date, value)
            for point_date, value in sorted(values_by_date.items())
            if asset.sell_date is None or point_date <= asset.sell_date
        ]
        for point_date, native_flow in snapshot_reserve_flows(reserve_points):
            await add_flow(asset, point_date, Decimal(str(native_flow)))

    synced_positions = [
        asset
        for asset in assets
        if asset.id not in tx_asset_ids
        and asset.source != "manual"
        and not _is_synced_fixed_income(asset)
        and not _is_synced_reserve(asset)
    ]
    position_values = await asset_service._load_asset_native_values(
        session,
        synced_positions,
        up_to_date=end_date,
        use_gross=use_gross_values,
    )
    position_quantities = await _snapshot_quantities(session, synced_positions, end_date)
    for asset in synced_positions:
        values_by_date = {point_date: value for point_date, value in position_values[str(asset.id)]}
        quantities = position_quantities[asset.id]
        points = [
            (point_date, value, quantities.get(point_date))
            for point_date, value in sorted(values_by_date.items())
            if asset.sell_date is None or point_date <= asset.sell_date
        ]
        for point_date, native_flow in snapshot_position_flows(points):
            await add_flow(asset, point_date, Decimal(str(native_flow)))

    # A sold holding whose own trades still hold shares on sell_date (a
    # provider reporting it withdrawn with no sale trade) leaves with them at
    # its last valuation's price per share, rather than vanishing as a total
    # loss. That valuation counts the shares of every trade it showed:
    # replayed with the splits up to sell_date, they are in the same units as
    # the shares held then.
    held_at_sale: dict[uuid.UUID, Decimal] = {}
    counted_at_sale: dict[uuid.UUID, Decimal] = {}
    pending_cost: dict[uuid.UUID, Decimal] = {}
    sold_by_trade: set[uuid.UUID] = set()
    for tx in tx_rows:
        asset = asset_by_id.get(tx.asset_id)
        if asset is None or asset.sell_date is None or tx.date > asset.sell_date:
            continue
        held = held_at_sale.get(asset.id, Decimal("0"))
        counted = counted_at_sale.get(asset.id, Decimal("0"))
        if tx.kind == "split":
            if tx.old_units and tx.new_units:
                held, counted = (
                    asset_service.split_units(
                        units, tx.old_units, tx.new_units,
                        legacy_precision=bool(tx.legacy_quantity_precision),
                    )
                    for units in (held, counted)
                )
        else:
            quantity = Decimal(str(tx.quantity))
            signed = quantity if tx.kind == "buy" else -quantity
            held += signed
            if tx.date in pending_at_exit.get(asset.id, ()):
                cost = pending_cost.get(asset.id, Decimal("0"))
                pending_cost[asset.id] = cost + signed * Decimal(str(tx.price))
            else:
                counted += signed
            if tx.kind == "sell":
                sold_by_trade.add(asset.id)
        held_at_sale[asset.id], counted_at_sale[asset.id] = held, counted
    exit_assets = [asset for asset in assets if held_at_sale.get(asset.id, Decimal("0")) > 0]
    exit_values = await asset_service._load_asset_native_values(
        session, exit_assets, up_to_date=end_date, use_gross=use_gross_values
    )
    # A value on any other day is replayed from the trades and counts them all.
    stored_dates = set(
        (await session.execute(
            select(AssetValue.asset_id, AssetValue.date).where(
                AssetValue.asset_id.in_([asset.id for asset in exit_assets]),
                AssetValue.date <= end_date,
                asset_service.reported_values(),
            )
        )).all()
    )

    # Assets without a ledger still need their first appearance treated as an
    # external contribution; otherwise adding a house looks like investment
    # performance. Trend component values are already in primary currency.
    for asset in assets:
        aid = str(asset.id)
        if asset.id in tx_asset_ids:
            if held_at_sale.get(asset.id, Decimal("0")) <= 0:
                continue
        else:
            for row in trend_rows:
                point_date = date.fromisoformat(str(row["date"]))
                value = float(row.get(aid, 0.0) or 0.0)
                if value <= 0:
                    continue
                if start_date < point_date <= end_date:
                    for target in (flows, flows.for_asset(aid)):
                        record(target, point_date, value)
                break

        if asset.sell_date is None:
            continue
        liquidation_date = (
            asset.sell_date if liquidate_on_sale_day else asset.sell_date + timedelta(days=1)
        )
        if not start_date < liquidation_date <= end_date:
            continue
        sell_price = asset.sell_price
        if sell_price is None or (sell_price > 0 and asset.id in sold_by_trade):
            # Sold without a price (left blank, or a provider redemption with
            # no sale trade), or the trades' own sale paid out the rest (a
            # stored sale price would count it twice): the holding left at its
            # last valuation, rather than vanishing as a total loss.
            proceeds = 0.0
            if asset.id in held_at_sale:
                # Its own valuation, not a stored sale price the chart ends on.
                shown_on, value = next(
                    ((d, Decimal(str(v))) for d, v in reversed(exit_values[aid])
                     if d <= asset.sell_date),
                    (None, Decimal("0")),
                )
                counted = counted_at_sale[asset.id]
                if shown_on is not None and (asset.id, shown_on) not in stored_dates:
                    pass  # Replayed from the trades: it already holds every share.
                elif counted > 0:
                    value = value * held_at_sale[asset.id] / counted
                else:
                    # No valuation counts a share: the pending trades' cost.
                    value = max(value + pending_cost.get(asset.id, Decimal("0")), Decimal("0"))
                proceeds = await in_primary(value, asset.currency, asset.sell_date)
            else:
                for row in trend_rows:
                    if date.fromisoformat(str(row["date"])) > asset.sell_date:
                        break
                    proceeds = float(row.get(aid, 0.0) or 0.0)
        elif sell_price > 0:
            proceeds = await in_primary(Decimal(str(sell_price)), asset.currency, asset.sell_date)
        else:
            # An explicit price of 0 writes the holding off.
            proceeds = 0.0
        if proceeds > 0:
            for target in (flows, flows.for_asset(aid)):
                record(target, liquidation_date, -proceeds)

    return flows


def _payout_day(left: date, valued_on: list[date]) -> Optional[date]:
    """The first valuation that can show a payout gone from the holding.

    A payout dated when nothing was priced (a weekend, a holiday, a provider
    running behind) would read as a gain until the next price drops by it, so
    it counts on that price. With none within a week, as for a holding valued
    by hand now and then, it counts on its own date. None while that week is
    still running: the price may be about to show it.
    """
    index = bisect_left(valued_on, left)
    if index < len(valued_on) and valued_on[index] - left <= _SHOWN_WITHIN:
        return valued_on[index]
    return None if app_today() - left <= _SHOWN_WITHIN else left


async def _valuation_dates(
    session: AsyncSession, assets: list[Asset], since: date
) -> dict[uuid.UUID, set[date]]:
    """The dates from ``since`` on which each holding has a price of its own."""
    rows = (
        await session.execute(
            select(AssetValue.asset_id, AssetValue.date, AssetValue.source).where(
                AssetValue.asset_id.in_([asset.id for asset in assets]),
                AssetValue.date >= since,
            )
        )
    ).all()
    has_filled = any(is_filled(source) for _, _, source in rows)
    counted = await asset_service.filled_prices_counted(session, assets) if has_filled else set()
    dates: dict[uuid.UUID, set[date]] = {asset.id: set() for asset in assets}
    for asset_id, point_date, source in rows:
        if not is_filled(source) or asset_id in counted:
            dates[asset_id].add(point_date)
    return dates


@dataclass
class BalanceDrop:
    """Money read as taken out of a synced balance from its value alone."""

    since: date  # The valuation before the drop.
    on: date
    left: float  # In the holding's currency, less the payouts it explained.

    def explains(self, left: date) -> bool:
        """Whether a payout of that day may be what lowered the balance: paid
        between the two valuations, or within a week of the second."""
        return self.since < left <= self.on or abs(self.on - left) <= _SHOWN_WITHIN


def _drops_near(drops: Iterable[BalanceDrop], left: date) -> list[BalanceDrop]:
    """The drops a payout of that day may explain, the likeliest first."""
    return sorted(
        (drop for drop in drops if drop.left > 0 and drop.explains(left)),
        key=lambda drop: (not drop.since < left <= drop.on, abs(drop.on - left), drop.on),
    )


def _explain(drops: list[BalanceDrop], paid_out: float) -> float:
    """Take a payout out of the drops, and return what they do not hold of it."""
    for drop in drops:
        covered = min(paid_out, drop.left)
        drop.left -= covered
        paid_out -= covered
    return paid_out


@dataclass
class LastBalance:
    """The last valuation of a holding whose next one may bring another drop."""

    on: date
    # The most the next balance can fall by and still be read as a price move.
    price_move: float
    # The falls already read as price moves: a payout they show is not awaited.
    falls: list[BalanceDrop]

    def awaits(self, left: date) -> bool:
        """Whether a payout of that day may still lower the next balance."""
        return app_today() - left <= _SHOWN_WITHIN or left > self.on


async def _balance_drops(
    session: AsyncSession, assets: list[Asset]
) -> tuple[dict[uuid.UUID, list[BalanceDrop]], dict[uuid.UUID, LastBalance]]:
    """What ``snapshot_balance_flows`` read as taken out from a lower balance
    alone, with no share count behind it, over the whole history, so a payout
    meets the same drops whatever the period. Also the last valuation of each
    holding still read that way, whose next one may bring another drop."""
    if not assets:
        return {}, {}
    today = app_today()
    values = await asset_service._load_asset_native_values(
        session, assets, up_to_date=today, use_gross=True
    )
    quantities = await _snapshot_quantities(session, assets, today)
    marked_to_market = await _marked_to_market(session, assets)
    drops: dict[uuid.UUID, list[BalanceDrop]] = {}
    last_balance: dict[uuid.UUID, LastBalance] = {}
    for asset in assets:
        counted = quantities[asset.id]
        points = [
            (point_date, value, counted.get(point_date))
            for point_date, value in sorted(dict(values[str(asset.id)]).items())
        ]
        taken_out = dict(
            snapshot_balance_flows(points, marked_to_market=asset.id in marked_to_market)
        )
        drops[asset.id] = [
            BalanceDrop(previous[0], current[0], -taken_out[current[0]])
            for previous, current in zip(points, points[1:])
            if not (previous[2] and current[2]) and current[0] in taken_out
        ]
        if not points or points[-1][2]:
            continue
        last_date, last_value, _ = points[-1]
        if asset.sell_date is None:
            last_balance[asset.id] = LastBalance(
                last_date,
                last_value * (1 - _SPLIT_PRICE_RATIO) if asset.id in marked_to_market else 0.0,
                [
                    BalanceDrop(previous[0], current[0], previous[1] - current[1])
                    for previous, current in zip(points, points[1:])
                    if not (previous[2] and current[2])
                    and previous[1] > current[1]
                    and current[0] not in taken_out
                ],
            )
        elif asset.sell_price is None and last_date <= asset.sell_date:
            # Withdrawn by its provider: all of its last balance leaves.
            exit_day = asset.sell_date + timedelta(days=1)
            drops[asset.id].append(BalanceDrop(last_date, exit_day, last_value))
    return drops, last_balance


def _exit_day(asset: Asset) -> Optional[date]:
    """The day a sold holding's last value is gone: a sale price is its value
    on sell_date, and without one it keeps its last value through that day."""
    if asset.sell_date is None or asset.sell_price is not None:
        return asset.sell_date
    return asset.sell_date + timedelta(days=1)


def _day_it_left(
    asset: Asset, values: list[tuple[date, float]], before: date
) -> Optional[date]:
    """The day the holding was last sold out before a date, None while held
    going into it or never held by then."""
    exit_day = _exit_day(asset)
    if exit_day is not None:
        values = [point for point in values if point[0] < exit_day] + [(exit_day, 0.0)]
    held, gone_on = False, None
    for point_date, value in values:
        if point_date >= before:
            break
        if value > _EMPTY_VALUE:
            held, gone_on = True, None
        elif held:
            held, gone_on = False, point_date
    return gone_on


async def _late_shown_buys(
    session: AsyncSession,
    assets: list[Asset],
    trades: Sequence[AssetTransaction],
    values: dict[str, list[tuple[date, float]]],
    first_snapshots: dict[uuid.UUID, date],
) -> dict[uuid.UUID, list[tuple[date, date]]]:
    """Each synced holding's buys that only a later valuation shows, as the
    day bought and the day shown. From the whole history: ``lagging_buys``
    stops at the period's end, and a payout's day may not depend on it."""
    if not assets:
        return {}
    quantities = await _snapshot_quantities(session, assets, app_today())
    late: dict[uuid.UUID, list[tuple[date, date]]] = {}
    for asset in assets:
        ledger = []
        for tx in trades:
            if tx.asset_id != asset.id or tx.kind == "split":
                continue
            quantity = Decimal(str(tx.quantity))
            cash = _native_flow(
                tx.kind, quantity, Decimal(str(tx.price)), Decimal(str(tx.fee or 0))
            )
            ledger.append((tx.date, quantity if tx.kind == "buy" else -quantity, cash))
        snapshots = _provider_snapshots(
            asset, dict(values[str(asset.id)]), quantities[asset.id], first_snapshots[asset.id]
        )
        late[asset.id] = [
            (traded_on, shown_on)
            for shown_on, cash, traded_on in snapshot_ledger_flows(ledger, snapshots)
            if cash > 0
            and shown_on > traded_on
            and (asset.sell_date is None or shown_on <= asset.sell_date)
        ]
    return late


async def _add_payouts(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    assets: list[Asset],
    flows: CashFlows,
    asset_value: Callable[[Asset, date], float],
    primary_currency: str,
    start_date: date,
    end_date: date,
) -> list[str]:
    """Count what the holdings paid out as money that left them (ADR 0100).

    Gross, on the ex-date, or on the payment date when none is recorded: the
    price drops by it that day, and the two cancel out. Kept out of
    ``_cash_flows`` so the "Invested" line, which reads the same book, never
    sees a payout. Each payout is placed on its day by the whole history and
    only then kept or left out, so every period agrees on that day. Returns
    the currencies no rate converts, whose payouts are left out rather than
    added 1:1.
    """
    asset_by_id = {asset.id: asset for asset in assets}
    today = app_today()
    rows = (
        await session.execute(
            with_credit(select(AssetIncome, left_on()))
            .where(
                AssetIncome.workspace_id == workspace_id,
                AssetIncome.asset_id.in_(asset_by_id),
                counts_in_return(today),
                # A mistyped year: no day comes before it.
                left_on() > date.min,
            )
            .order_by(left_on(), AssetIncome.id)
        )
    ).all()
    if not rows:
        return []
    paid_by = {income.asset_id for income, _ in rows}
    paying = [asset for asset in assets if asset.id in paid_by]
    trades = (
        await session.execute(
            select(AssetTransaction).where(
                AssetTransaction.asset_id.in_([asset.id for asset in paying])
            )
        )
    ).scalars().all()
    traded = {tx.asset_id for tx in trades}
    # A payout can only show on a day the holding is priced, traded or gone.
    # A synced holding is valued from its trades until its first valuation.
    valued_on = await _valuation_dates(session, paying, since=rows[0][1])
    first_snapshots = await _first_provider_snapshots(
        session,
        [a for a in paying if a.id in traded and a.valuation_method != "market_price"],
        today,
    )
    for tx in trades:
        if tx.kind != "split" and (
            asset_by_id[tx.asset_id].valuation_method == "market_price"
            or tx.date < first_snapshots.get(tx.asset_id, date.max)
        ):
            valued_on[tx.asset_id].add(tx.date)
    for asset in paying:
        exit_day = _exit_day(asset)
        if exit_day is not None:
            valued_on[asset.id].add(exit_day)
    shown_on = {asset_id: sorted(days) for asset_id, days in valued_on.items()}
    placed = [
        (income, asset_by_id[income.asset_id], left, _payout_day(left, shown_on[income.asset_id]))
        for income, left in rows
    ]

    def held_before(asset: Asset, day: date) -> bool:
        exit_day = _exit_day(asset)
        if exit_day is not None and day > exit_day:
            return False
        return asset_value(asset, day - timedelta(days=1)) > _EMPTY_VALUE

    unheld = {
        income.id
        for income, asset, left, shown in placed
        if not held_before(asset, shown or left)
    }
    # The period's values stop at its end: whether the holding was bought
    # back since takes its whole history.
    not_held = list(
        {asset.id: asset for income, asset, _, _ in placed if income.id in unheld}.values()
    )
    values = await asset_service._load_asset_native_values(
        session, not_held, up_to_date=today, use_gross=True
    )
    shown_late = await _late_shown_buys(
        session, [asset for asset in not_held if asset.id in first_snapshots], trades, values,
        first_snapshots,
    )
    drops, last_balance = await _balance_drops(
        session,
        [
            asset
            for asset in paying
            if asset.id not in traded
            and _is_synced_fixed_income(asset)
            and not _is_synced_reserve(asset)
        ],
    )

    def day_while_unheld(asset: Asset, left: date, day: date) -> Optional[date]:
        # Bought before it, but shown only by a later snapshot.
        for traded_on, buy_shown_on in shown_late.get(asset.id, ()):
            if traded_on <= left and day <= buy_shown_on:
                return buy_shown_on
        # Paid after everything was sold: it was earned while held, so it
        # counts on the day the holding left, with what the sale brought in.
        # None before the first valuation, which is already without it, and
        # when held again only after the period.
        return _day_it_left(asset, values[str(asset.id)], day)

    # Stored rates only, as the trades use.
    book = DatedRateBook(session, allow_fetch=False)
    unconverted: set[str] = set()
    # What the next balance may be lower by, all of a holding's payouts together.
    awaited: dict[uuid.UUID, float] = {}
    # Each payout with the day it left and the one it counts on (None while it
    # waits for one), the part no drop explains and, within it, the part the
    # next balance may still show.
    unexplained: list[tuple[AssetIncome, Asset, date, Optional[date], float, float]] = []
    for income, asset, left, shown in placed:
        day = shown
        if income.id in unheld:
            day = day_while_unheld(asset, left, shown or left)
            if day is None:
                continue
        # A balance with no share count already had its drops taken as money
        # out: the payout explains them, it does not come on top of them.
        near = _drops_near(drops.get(asset.id, ()), left)
        if near:
            day = near[0].on
        balance = last_balance.get(asset.id)
        uncovered, to_show = 1.0, 0.0
        if near or balance:
            converted = await book.convert_or_none(
                income.amount, income.currency, asset.currency, near[0].on if near else left
            )
            paid_out = None if converted is None else float(converted)
            rest = math.inf if paid_out is None else _explain(near, paid_out)
            if paid_out:
                uncovered = rest / paid_out
            if balance:
                if paid_out is not None:
                    paid_after = left > balance.on and income.id not in unheld
                    for fall in _drops_near(balance.falls, left):
                        awaiting = rest
                        rest = _explain([fall], rest)
                        if not paid_after or rest == awaiting:
                            continue
                        # Paid after the balance that shows this part of it: the
                        # part of the payout worth that much on the fall's day.
                        worth = await book.convert_or_none(
                            income.amount, income.currency, asset.currency, fall.on
                        )
                        part = (awaiting - rest) / float(worth or paid_out)
                        unexplained.append((income, asset, left, fall.on, part, 0.0))
                        uncovered = rest / paid_out
                    if paid_after and shown is None:
                        day = None  # What no balance shows yet waits for the next.
                if balance.awaits(left):
                    awaited[asset.id] = awaited.get(asset.id, 0.0) + rest
                    to_show = rest / paid_out if paid_out else 1.0
        if uncovered >= 1e-9:
            unexplained.append((income, asset, left, day, uncovered, to_show))
    for income, asset, left, day, uncovered, to_show in unexplained:
        asset_key = str(asset.id)
        dated = day or left
        if not start_date < dated <= end_date:
            continue
        converted = await book.convert_or_none(
            income.amount, income.currency, primary_currency, dated
        )
        if converted is None:
            unconverted.add(income.currency)  # Named while it waits, too.
            continue
        if day is None:
            continue
        balance = last_balance.get(asset.id)
        if balance and awaited.get(asset.id, 0.0) > balance.price_move + _HELD_DUST:
            uncovered -= to_show  # The next balance may be lower by it.
            if uncovered < 1e-9:
                continue
        amount = float(converted) * uncovered
        for target in (flows, flows.for_asset(asset_key)):
            if day in flows.for_asset(asset_key).trades:
                paid = target.trade_day_payouts.setdefault(day, {})
                paid[asset_key] = paid.get(asset_key, 0.0) + amount
            else:
                target.withdrawals[day] = target.withdrawals.get(day, 0.0) + amount
            target.dates.add(day)
    return sorted(unconverted)


def _intraday_trades(
    flows: CashFlows,
    dates: list[date],
    value_on: Callable[[str, date], float],
) -> dict[date, list[IntradayTrade]]:
    """The market trades of each day as moves from one mark to the next.

    Each holding starts the day at its previous valuation and is then marked
    at each of its trades' prices, in ledger order. A payout belongs to the
    units held before the day's trades, so it joins the first mark and leaves
    right after: a sale at the lower price is not a loss, and units bought
    that day earn none of it.
    """
    intraday: dict[date, list[IntradayTrade]] = {}
    for previous_date, point_date in zip(dates, dates[1:]):
        marks: dict[str, float] = {}
        for trade in flows.trades.get(point_date, ()):
            day = intraday.setdefault(point_date, [])
            last_mark = marks.get(trade.asset_key)
            first = last_mark is None
            if last_mark is None:
                last_mark = value_on(trade.asset_key, previous_date)
            paid = (
                flows.trade_day_payouts.get(point_date, {}).get(trade.asset_key, 0.0)
                if first
                else 0.0
            )
            # A trade with no price keeps the last one, less what was paid out.
            mark = (
                max(last_mark - paid, 0.0) * (1.0 - trade.written_off)
                if trade.mark is None
                else trade.mark
            )
            if paid:
                day.append(
                    IntradayTrade(mark - last_mark + paid, -paid, asset_key=trade.asset_key)
                )
                last_mark = mark
            day.append(
                IntradayTrade(mark - last_mark, trade.amount, trade.fee, trade.asset_key)
            )
            marks[trade.asset_key] = mark + trade.amount
    return intraday


async def _require_workspace_holdings(
    session: AsyncSession, workspace_id: uuid.UUID, asset_ids: list[uuid.UUID]
) -> None:
    """404 unless every id is a holding of this workspace.

    Archived holdings count (a saved view may still name one; the series
    leaves it out). Another workspace's holding answers like a missing one.
    """
    wanted = set(asset_ids)
    found = await session.scalar(
        select(func.count(Asset.id)).where(Asset.workspace_id == workspace_id, Asset.id.in_(wanted))
    )
    if found != len(wanted):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="One or more holdings not found"
        )


async def get_portfolio_performance_multi(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    primary_currency: str,
    benchmarks: list[tuple[str, str]],
    period: str = "1y",
    asset_group_ids: Optional[list[uuid.UUID]] = None,
    *,
    selected_asset_group_ids: Optional[list[uuid.UUID]] = None,
    asset_ids: Optional[list[uuid.UUID]] = None,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    provider: Optional[BenchmarkHistoryRouter] = None,
    method: PerformanceMethod = "twr",
    include_holdings: bool = False,
) -> PortfolioPerformanceRead:
    if asset_ids:
        await _require_workspace_holdings(session, workspace_id, asset_ids)
    first_provider = benchmarks[0][0] if benchmarks else None
    first_symbol = benchmarks[0][1] if benchmarks else None
    # The workspace's date, which sync uses to date each snapshot.
    last_date = end_date or app_today()
    # "max" has no fixed length: it starts at the scope's first trade, known
    # once the scope's holdings are (below).
    requested_start = (
        start_date
        or (last_date if period == "max" else period_start(period, last_date))
    )
    trend = await asset_service.get_portfolio_trend(
        session,
        workspace_id,
        user_id,
        asset_group_ids=asset_group_ids,
        primary_currency=primary_currency,
        use_gross_values=True,
        selected_asset_group_ids=selected_asset_group_ids,
        asset_ids=asset_ids,
        until=last_date,
        count_sale_day=True,
    )
    raw_trend: list[dict] = trend["trend"]
    trend_dates = [date.fromisoformat(str(row["date"])) for row in raw_trend]
    if period == "max" and trend_dates:
        # Too short to measure, but still dated from where the scope starts.
        requested_start = trend_dates[0]
    if len(raw_trend) < 2:
        return PortfolioPerformanceRead(
            benchmark_symbol=first_symbol,
            benchmark_provider=first_provider,
            method=method,
            period=period,
            start_date=requested_start,
            end_date=last_date,
            benchmarks=[
                BenchmarkPerformanceRead(
                    key=f"{provider_name}:{symbol}",
                    symbol=symbol,
                    provider=provider_name,
                )
                for provider_name, symbol in benchmarks
            ],
        )

    earliest_portfolio = trend_dates[0]
    asset_ids = [uuid.UUID(str(meta["id"])) for meta in trend["assets"]]
    first_trade = await session.scalar(
        select(func.min(AssetTransaction.date)).where(AssetTransaction.asset_id.in_(asset_ids))
    )
    if period == "max":
        # The day before the scope's first trade (or first valuation, for
        # holdings with no trades): the same opening at zero as any period
        # that reaches back past the first buy.
        requested_start = min(
            earliest_portfolio, first_trade or earliest_portfolio
        ) - timedelta(days=1)

    source_errors: dict[str, BenchmarkSourceError] = {}
    custom_id_by_key: dict[str, uuid.UUID] = {}
    for provider_name, symbol in benchmarks:
        if provider_name != "custom":
            continue
        key = f"{provider_name}:{symbol}"
        try:
            custom_id_by_key[key] = uuid.UUID(symbol)
        except ValueError:
            source_errors[key] = "no_data"

    loaded_custom: dict[str, CustomBenchmark] = {}
    if custom_id_by_key:
        custom_by_id = await custom_benchmark_service.get_custom_benchmarks_by_ids(
            session, workspace_id, list(custom_id_by_key.values())
        )
        for key, cb_id in custom_id_by_key.items():
            cb = custom_by_id.get(cb_id)
            if cb is None or not cb.components:
                source_errors[key] = "no_data"
            else:
                loaded_custom[key] = cb

    required_series: list[tuple[str, str]] = []
    seen_series: set[tuple[str, str]] = set()

    def _add_series(comp_provider: str, comp_symbol: str) -> None:
        series_key = (comp_provider, comp_symbol.upper())
        if series_key not in seen_series:
            seen_series.add(series_key)
            required_series.append(series_key)

    for provider_name, symbol in benchmarks:
        if provider_name in {"yahoo", "b3"}:
            _add_series(provider_name, symbol)
        elif provider_name == "custom":
            cb = loaded_custom.get(f"{provider_name}:{symbol}")
            if cb is not None:
                for comp in cb.components:
                    _add_series(comp.provider, comp.symbol)

    raw_histories: dict[tuple[str, str], list[BenchmarkHistoryPoint]] = {}
    raw_errors: dict[tuple[str, str], BenchmarkSourceError] = {}
    if required_series:
        benchmark_provider = provider or get_benchmark_provider()
        # Include a small look-back so weekends/holidays have an as-of baseline.
        history_start = requested_start - timedelta(days=7)
        if period == "max":
            # The All period's start is the day before the first trade: the
            # source is asked from the start of that year instead, so the
            # request does not tell it when the portfolio began.
            history_start = date(history_start.year, 1, 1)
        histories = await asyncio.gather(
            *(
                benchmark_provider.history(
                    comp_provider,
                    comp_symbol,
                    history_start,
                    last_date,
                )
                for comp_provider, comp_symbol in required_series
            ),
            return_exceptions=True,
        )
        for series_key, history in zip(required_series, histories, strict=True):
            if isinstance(history, BenchmarkProviderError):
                raw_errors[series_key] = (
                    "rate_limited"
                    if isinstance(history, BenchmarkRateLimitedError)
                    else "unavailable"
                )
                logger.warning(
                    "Benchmark source failed for %s:%s: %s",
                    series_key[0],
                    series_key[1],
                    history,
                )
            elif isinstance(history, BaseException):
                raise history
            elif len(history) < 2:
                raw_errors[series_key] = "no_data"
            else:
                raw_histories[series_key] = history

    # The portfolio's own period. A benchmark never moves it: one with a
    # shorter history is compared from its own start instead (see below).
    portfolio_start = max(requested_start, earliest_portfolio)

    inception = earliest_portfolio - timedelta(days=1)
    if (
        portfolio_start == earliest_portfolio
        and requested_start <= inception
        and first_trade == earliest_portfolio
    ):
        # The period covers the very first trade: open at zero the day before
        # so those buys count as contributions at what was paid, commissions
        # included, rather than vanishing into a market-valued opening.
        portfolio_start = inception
    assets = list(
        (
            await session.execute(
                select(Asset).where(
                    Asset.workspace_id == workspace_id,
                    Asset.id.in_(asset_ids),
                )
            )
        )
        .scalars()
        .all()
    )
    observation_starts = await _asset_observation_starts(
        session, assets, last_date, raw_trend
    )
    first_positive_dates = _first_positive_dates(assets, raw_trend)
    observation_boundary = _initial_observation_boundary(
        portfolio_start,
        last_date,
        first_positive_dates,
        observation_starts,
    )
    flows = await _cash_flows(
        session,
        assets,
        raw_trend,
        primary_currency,
        portfolio_start,
        last_date,
        use_gross_values=True,
    )

    rows_by_date = {date.fromisoformat(str(row["date"])): row for row in raw_trend}

    def asset_value(asset: Asset, target: date) -> float:
        # The trend's dates are ascending: use its last row on or before target.
        index = bisect_right(trend_dates, target)
        if index == 0:
            return 0.0
        if asset.sell_date is not None and target > asset.sell_date:
            return 0.0
        row = rows_by_date[trend_dates[index - 1]]
        return float(row.get(str(asset.id), 0.0) or 0.0)

    def snapshot(target: date) -> float:
        return sum(asset_value(asset, target) for asset in assets)

    unconverted_payouts = await _add_payouts(
        session,
        workspace_id,
        assets,
        flows,
        asset_value,
        primary_currency,
        portfolio_start,
        last_date,
    )

    # Every valuation day of the period is a point, also before the
    # observation boundary: one holding valued only recently must not erase
    # the other holdings' daily prices (issue #2506). Until it is observed it
    # sits at the trend's carried value; risk still starts at the boundary.
    # Those earlier days skip the stretch between a synced holding's trade
    # and the snapshot that first shows it: the book is missing that money
    # there, and the purchase is exposed from the valuation before it.
    pending_openings = [
        (since, point_date) for point_date, since in flows.opening_since.items()
    ]
    portfolio_dates = (
        {portfolio_start, observation_boundary, last_date}
        | {d for d in trend_dates if observation_boundary < d <= last_date}
        | {
            d
            for d in trend_dates
            if portfolio_start < d < observation_boundary
            and not any(since <= d < shown for since, shown in pending_openings)
        }
        | {d for d in flows.dates if portfolio_start < d <= last_date}
    )
    sorted_dates = sorted(portfolio_dates)
    portfolio_values = [(d, snapshot(d)) for d in sorted_dates]
    money_flows = flows.legs()
    # A total exit: money moved and nothing is left, whatever the sale
    # brought in (a write-off sells for nothing) and whatever was held
    # before (a same-day round trip from an empty portfolio).
    exits = {
        point_date
        for point_date, value in portfolio_values[1:]
        if abs(value) < _EMPTY_VALUE and point_date in flows.dates
    }
    if method == "mwr":
        # Solved on the chart's own dates once they are known, below.
        portfolio_returns = [(point_date, 0.0) for point_date, _ in portfolio_values]
    else:
        asset_by_key = {str(asset.id): asset for asset in assets}

        def value_by_key(asset_key: str, target: date) -> float:
            return asset_value(asset_by_key[asset_key], target)

        intraday = _intraday_trades(flows, sorted_dates, value_by_key)
        chained_values, contributions, fees, opening = _carry_lagging_buys(
            portfolio_values, flows.contributions, flows.fees, flows.opening, flows.lagging_buys
        )
        portfolio_returns = time_weighted_returns(
            chained_values,
            contributions,
            flows.withdrawals,
            fees=fees,
            opening=opening,
            intraday=intraday,
        )
    holdings: list[HoldingPerformanceRead] = []
    if include_holdings and method == "twr":
        holding_coverages: list[tuple[Asset, date]] = []
        for asset in assets:
            aid = str(asset.id)
            first_value = next(
                (
                    point_date
                    for point_date in sorted_dates
                    if point_date >= portfolio_start
                    and asset_value(asset, point_date) > _EMPTY_VALUE
                ),
                None,
            )
            if first_value is None:
                continue
            coverage = max(
                portfolio_start,
                observation_starts.get(aid, first_value),
            )
            if coverage > last_date:
                continue
            holding_coverages.append((asset, coverage))

        # Carino factors must use the same subperiods for every holding. Add
        # each holding's coverage date to the shared grid so every interval
        # used in attribution is measured for the whole book.
        holding_dates = sorted(
            set(sorted_dates)
            | {coverage for _, coverage in holding_coverages}
            | {last_date}
        )
        local_portfolio_intraday = _intraday_trades(flows, holding_dates, value_by_key)
        asset_lagging_buys_by_id: dict[str, list[LaggingBuy]] = {}
        for buy in flows.lagging_buys:
            asset_lagging_buys_by_id.setdefault(buy.asset_key, []).append(buy)
        local_portfolio_values, local_contributions, local_fees, local_opening = (
            _carry_lagging_buys(
                [(point_date, snapshot(point_date)) for point_date in holding_dates],
                flows.contributions,
                flows.fees,
                flows.opening,
                flows.lagging_buys,
            )
        )
        local_portfolio_returns = time_weighted_returns(
            local_portfolio_values,
            local_contributions,
            flows.withdrawals,
            fees=local_fees,
            opening=local_opening,
            intraday=local_portfolio_intraday,
        )

        for asset, coverage in holding_coverages:
            aid = str(asset.id)
            # Contributions need the full interval history from the portfolio
            # start: a holding bought on its coverage date bears that day's
            # fee even though its displayed period return starts at coverage.
            asset_flows = flows.for_asset(aid)
            asset_lagging_buys = asset_lagging_buys_by_id.get(aid, [])
            raw_holding_values = [
                (point_date, asset_value(asset, point_date))
                for point_date in holding_dates
            ]
            holding_values, asset_contributions, asset_fees, asset_opening = (
                _carry_lagging_buys(
                    raw_holding_values,
                    asset_flows.contributions,
                    asset_flows.fees,
                    asset_flows.opening,
                    asset_lagging_buys,
                )
            )
            asset_intraday = _intraday_trades(asset_flows, holding_dates, value_by_key)
            holding_returns = time_weighted_returns(
                holding_values,
                asset_contributions,
                asset_flows.withdrawals,
                fees=asset_fees,
                opening=asset_opening,
                intraday=asset_intraday,
            )
            coverage_index = holding_dates.index(coverage)
            coverage_returns = time_weighted_returns(
                holding_values[coverage_index:],
                asset_contributions,
                asset_flows.withdrawals,
                fees=asset_fees,
                opening=asset_opening,
                intraday=asset_intraday,
            )
            period_return = (
                coverage_returns[-1][1] if coverage_returns else None
            )
            contribution = _holding_contribution(
                local_portfolio_values,
                local_portfolio_returns,
                holding_values,
                holding_returns,
                portfolio_start,
                portfolio_start,
                local_opening,
                asset_opening,
                total_portfolio_returns=portfolio_returns,
                total_portfolio_start=portfolio_start,
                portfolio_contributions=local_contributions,
                portfolio_withdrawals=flows.withdrawals,
                portfolio_fees=local_fees,
                holding_contributions=asset_contributions,
                holding_withdrawals=asset_flows.withdrawals,
                holding_fees=asset_fees,
                portfolio_intraday=local_portfolio_intraday,
                holding_asset_id=aid,
            )
            start_total = local_portfolio_values[coverage_index][1]
            end_total = local_portfolio_values[-1][1]
            start_value = holding_values[coverage_index][1]
            end_value = holding_values[-1][1]
            holdings.append(
                HoldingPerformanceRead(
                    asset_id=asset.id,
                    name=asset.name,
                    ticker=asset.ticker,
                    currency=asset.currency,
                    start_date=coverage,
                    end_date=last_date,
                    coverage_reason=(
                        "period_start"
                        if coverage == portfolio_start
                        else (
                            "since_added"
                            if asset.purchase_date is not None
                            and asset.purchase_date > portfolio_start
                            else "valuation_history"
                        )
                    ),
                    period_return_pct=(
                        round(period_return, 6) if period_return is not None else None
                    ),
                    contribution_pct=(
                        round(contribution, 6) if contribution is not None else None
                    ),
                    weight_start_pct=(
                        round(start_value / start_total * 100.0, 6)
                        if start_total > _EMPTY_VALUE
                        else None
                    ),
                    weight_end_pct=(
                        round(end_value / end_total * 100.0, 6)
                        if end_total > _EMPTY_VALUE
                        else None
                    ),
                )
            )
    benchmark_returns: dict[str, list[tuple[date, float]]] = {}
    benchmark_starts: dict[str, date] = {}
    benchmark_pairs: dict[str, list[tuple[date, float]]] = {}
    shadows: dict[str, tuple[list[tuple[date, float]], dict[date, Legs]]] = {}
    # The chart shows every benchmark on every date any series has, so each
    # one is converted on all of them: a close only another benchmark adds
    # still needs that day's rate, not the last portfolio date's.
    comparison_dates = portfolio_dates | {
        point.date
        for history in raw_histories.values()
        for point in history
        if portfolio_start <= point.date <= last_date
    }
    converted_histories: dict[tuple[str, str], list[tuple[date, float]]] = {}
    for series_key, history in raw_histories.items():
        pairs = await _in_portfolio_currency(
            session, history, primary_currency, on_dates=comparison_dates
        )
        if pairs is None:
            raw_errors[series_key] = "no_fx_rate"
            continue
        converted_histories[series_key] = pairs

    for provider_name, symbol in benchmarks:
        key = f"{provider_name}:{symbol}"
        if key in source_errors:
            continue
        if provider_name in {"yahoo", "b3"}:
            series_key = (provider_name, symbol.upper())
            if series_key in raw_errors:
                source_errors[key] = raw_errors[series_key]
                continue
            pairs = converted_histories[series_key]
            close_dates = {point.date for point in raw_histories[series_key]}
            # Compared from the portfolio's start when the benchmark has a close
            # on or before it (the look-back covers weekends and holidays), else
            # from its own first close.
            benchmark_start = _component_start(pairs, portfolio_start)
            # Closes from the look-back alone would carry the last one forward
            # as a flat 0%: the benchmark needs a close inside its own window.
            if not any(benchmark_start < point_date <= last_date for point_date in close_dates):
                source_errors[key] = "no_data"
                continue
            benchmark_pairs[key] = pairs
            if method == "mwr":
                # The shadow buys what the portfolio held on the benchmark's own
                # start, then follows the money moved after it.
                held_then = _last_on_or_before(portfolio_values, benchmark_start)
                shadow_values, shadow_flows = _benchmark_shadow_portfolio(
                    pairs,
                    benchmark_start,
                    last_date,
                    held_then[1] if held_then is not None else 0.0,
                    money_flows,
                    portfolio_dates,
                    opening=flows.opening,
                    exits=exits,
                )
                returns = [(point_date, 0.0) for point_date, _ in shadow_values]
                if returns:
                    shadows[key] = (shadow_values, shadow_flows)
            else:
                returns = _benchmark_index_returns(
                    pairs,
                    benchmark_start,
                    last_date,
                    portfolio_dates,
                )
            if returns:
                benchmark_returns[key] = returns
                benchmark_starts[key] = benchmark_start
            else:
                source_errors[key] = "no_data"
        elif provider_name == "custom":
            cb = loaded_custom[key]
            comp_keys = [(comp.provider, comp.symbol.upper()) for comp in cb.components]
            comp_errors = [raw_errors[ckey] for ckey in comp_keys if ckey in raw_errors]
            if comp_errors:
                source_errors[key] = min(
                    comp_errors, key=lambda err: _BENCHMARK_ERROR_PRIORITY[err]
                )
                continue
            benchmark_start = max(
                _component_start(converted_histories[ckey], portfolio_start)
                for ckey in comp_keys
            )
            if any(
                not any(
                    benchmark_start < point.date <= last_date for point in raw_histories[ckey]
                )
                for ckey in comp_keys
            ):
                source_errors[key] = "no_data"
                continue
            rebalance_dates = {
                point.date for ckey in comp_keys for point in raw_histories[ckey]
            }
            blended_returns = _blended_benchmark_returns(
                [
                    (converted_histories[ckey], float(comp.weight) / 100.0)
                    for comp, ckey in zip(cb.components, comp_keys, strict=True)
                ],
                benchmark_start,
                last_date,
                rebalance_dates,
                valuation_dates=comparison_dates,
            )
            if not blended_returns:
                source_errors[key] = "no_data"
                continue
            synthetic_pairs = [
                (point_date, 100.0 * (1.0 + pct / 100.0)) for point_date, pct in blended_returns
            ]
            benchmark_pairs[key] = synthetic_pairs
            if method == "mwr":
                held_then = _last_on_or_before(portfolio_values, benchmark_start)
                shadow_values, shadow_flows = _benchmark_shadow_portfolio(
                    synthetic_pairs,
                    benchmark_start,
                    last_date,
                    held_then[1] if held_then is not None else 0.0,
                    money_flows,
                    portfolio_dates,
                    opening=flows.opening,
                    exits=exits,
                )
                returns = [(point_date, 0.0) for point_date, _ in shadow_values]
                if returns:
                    shadows[key] = (shadow_values, shadow_flows)
            else:
                returns = blended_returns
            if returns:
                benchmark_returns[key] = returns
                benchmark_starts[key] = benchmark_start
            else:
                source_errors[key] = "no_data"

    points = _fill_aligned_series_multi(
        portfolio_returns,
        benchmark_returns,
        portfolio_start,
        last_date,
    )
    money_weighted: Optional[MoneyWeightedSeriesRead] = None
    windows: dict[str, Optional[float]] = {}
    if method == "mwr":
        solved = await asyncio.to_thread(
            solve_on_points, points, portfolio_values, money_flows, shadows, benchmark_starts
        )
        money_weighted = solved.series
        portfolio_returns = solved.portfolio
        benchmark_returns.update(solved.benchmarks)
        windows = solved.windows
    primary_key = f"{first_provider}:{first_symbol}" if benchmarks else None
    for point in points:
        # The legacy scalar still refers to the first requested benchmark.
        # Never substitute a different successful benchmark for a failed one.
        point.benchmark = point.benchmarks.get(primary_key) if primary_key else None
    portfolio_return = portfolio_returns[-1][1] if portfolio_returns else None
    portfolio_risk = None
    risk_start = None
    if method == "twr":
        # Early performance points can be synthetic flats while the selected
        # holdings do not all have an observed valuation yet. Measuring their
        # zero returns as volatility understates the risk of the period that
        # follows, so both the portfolio and each benchmark use the same
        # observed window. MWR is one IRR path, not a series of periodic
        # portfolio returns, so classic risk statistics do not apply to it.
        risk_series: list[tuple[date, float]] = []
        for point in portfolio_returns:
            if point[0] < observation_boundary:
                continue
            # Keep the boundary as the baseline even when it falls on a
            # weekend. Later weekend snapshots only count when their return
            # changed: crypto and other 24/7 holdings must keep real moves,
            # while a carried price must not add a fake zero-return day.
            if (
                not risk_series
                or point[0].weekday() < 5
                or point[1] != risk_series[-1][1]
            ):
                risk_series.append(point)
        if risk_series:
            risk_start = risk_series[0][0]
            portfolio_risk = _risk_read(
                risk_series,
                risk_for_cumulative_series(risk_series, window_end=last_date),
            )
    benchmark_metrics: list[BenchmarkPerformanceRead] = []
    for provider_name, symbol in benchmarks:
        key = f"{provider_name}:{symbol}"
        series = benchmark_returns.get(key)
        benchmark_return = series[-1][1] if series else None
        benchmark_start = benchmark_starts.get(key)
        excess_return = None
        if benchmark_return is not None and benchmark_start is not None:
            window_return = (
                windows.get(key)
                if method == "mwr"
                else _return_since(portfolio_returns, benchmark_start)
            )
            if window_return is not None:
                excess_return = window_return - benchmark_return
        benchmark_risk = None
        pairs = benchmark_pairs.get(key)
        if (
            method == "twr"
            and risk_start is not None
            and pairs is not None
        ):
            benchmark_risk_series = _benchmark_risk_returns(
                pairs,
                {point_date for point_date, _ in risk_series},
                risk_start,
                last_date,
            )
            if benchmark_risk_series:
                benchmark_risk = _risk_read(
                    benchmark_risk_series,
                    # The last close is usually before last_date (a weekend,
                    # a holiday, today's session still open): the year is
                    # the window's, not the one up to that close.
                    risk_for_cumulative_series(
                        benchmark_risk_series, window_end=last_date
                    ),
                )
        benchmark_metrics.append(
            BenchmarkPerformanceRead(
                key=key,
                symbol=symbol,
                provider=provider_name,
                start_date=benchmark_start,
                benchmark_return=(
                    round(benchmark_return, 6) if benchmark_return is not None else None
                ),
                excess_return=(round(excess_return, 6) if excess_return is not None else None),
                source_error=source_errors.get(key),
                risk=benchmark_risk,
            )
        )
    first_metric = benchmark_metrics[0] if benchmark_metrics else None
    return PortfolioPerformanceRead(
        benchmark_symbol=first_symbol,
        benchmark_provider=first_provider,
        method=method,
        period=period,
        start_date=portfolio_start,
        valuation_start_date=observation_boundary,
        end_date=last_date,
        portfolio_return=round(portfolio_return, 6) if portfolio_return is not None else None,
        benchmark_return=first_metric.benchmark_return if first_metric else None,
        excess_return=first_metric.excess_return if first_metric else None,
        benchmarks=benchmark_metrics,
        points=points,
        holdings=holdings,
        money_weighted=money_weighted,
        risk=portfolio_risk,
        unconverted_payout_currencies=unconverted_payouts,
    )


async def get_portfolio_performance(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    primary_currency: str,
    benchmark_provider_name: str,
    benchmark_symbol: str,
    period: str = "1y",
    asset_group_ids: Optional[list[uuid.UUID]] = None,
    *,
    selected_asset_group_ids: Optional[list[uuid.UUID]] = None,
    asset_ids: Optional[list[uuid.UUID]] = None,
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    provider: Optional[BenchmarkHistoryRouter] = None,
    method: PerformanceMethod = "twr",
    include_holdings: bool = False,
) -> PortfolioPerformanceRead:
    """Backward-compatible single-benchmark entry point."""
    return await get_portfolio_performance_multi(
        session,
        workspace_id,
        user_id,
        primary_currency,
        [(benchmark_provider_name, benchmark_symbol)],
        period,
        asset_group_ids,
        selected_asset_group_ids=selected_asset_group_ids,
        asset_ids=asset_ids,
        start_date=start_date,
        end_date=end_date,
        provider=provider,
        method=method,
        include_holdings=include_holdings,
    )
