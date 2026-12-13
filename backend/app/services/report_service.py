import calendar
import dataclasses
import uuid
from bisect import bisect_left, bisect_right
from collections import deque
from datetime import date, timedelta
from decimal import Decimal
from typing import NamedTuple, Optional

from sqlalchemy import String, and_, case, func, literal, not_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.core.config import get_settings
from app.core.shared_scope import in_bound_workspace, invited_group_member_ids
from app.models.account import Account
from app.models.asset import ASSET_PRICE_DECIMALS, Asset
from app.models.transaction import Transaction
from app.models.category import Category
from app.models.user import User
from app.services.viewer_currency import ViewerCurrency, viewer_currency
from app.services._query_filters import (
    is_card_refund,
    is_money_back,
    money_back_ids,
    pnl_direction,
    _others_share_in_primary,
    _viewer_member_ids,
    counts_as_pnl,
    counts_as_user_pnl,
    forecast_owner_share_fractions,
    line_amount,
    line_amount_primary,
    line_category_id,
    line_primary_or_amount,
    reporting_date_col,
    resolve_viewer_category_map,
    user_pnl_parts,
    credit_lines,
    share_by_line,
    user_pnl_ratio,
    viewer_shares_in_primary,
    with_category_lines,
    reporting_date_value,
    member_split_rows,
)
from app.services.admin_service import get_credit_card_accounting_mode
from app.services.category_defaults import DEFAULT_CATEGORIES, name_variants
from app.services.reimbursement_netting import reimbursement_offset_parts
from app.services.account_service import get_account_name
from app.services.asset_service import (
    _fill_forward_at,
    _load_asset_native_values,
    counts_in_history,
    held_on,
)
from app.services.fx_rate_service import DatedRateBook
from app.schemas.report import (
    CashFlowScenarioResult,
    CashFlowTimingChange,
    CategoryTrendItem,
    ReportBreakdown,
    ReportCompositionItem,
    ReportDataPoint,
    ReportMeta,
    ReportResponse,
    ReportSummary,
)
from app.services import financial_month, invoice_forecast_service
from app.services.financial_month import FinancialMonthRule
from app.services.dashboard_service import (
    _account_balance_at,
    _account_balances_at,
    _get_forecast_transactions,
    _held_by_provider_balance,
    _held_by_provider_balance_expr,
    _get_open_accounts,
    _open_on,
)

CATEGORY_TREND_TOP_N = 11

_ACCOUNT_TYPE_COLORS: dict[str, str] = {
    "checking": "#6366F1",
    "savings": "#3B82F6",
    "credit_card": "#F43F5E",
    "loan": "#F43F5E",
    "investment": "#8B5CF6",
    "wallet": "#F59E0B",
}
_ASSET_TYPE_COLORS: dict[str, str] = {
    "real_estate": "#0EA5E9",
    "vehicle": "#14B8A6",
    "valuable": "#F59E0B",
    "investment": "#8B5CF6",
    "other": "#6B7280",
}

# The direction the income & expense read gives a credit that is money back
# on spending (#1177): it nets its category's expenses.
MONEY_BACK = "money_back"


def _report_start_date(
    today: date,
    months: int,
    period: str | None = None,
    days: int | None = None,
    financial_year_start_month: int = 1,
    start_date: date | None = None,
    rule: FinancialMonthRule = financial_month.DEFAULT_RULE,
) -> date:
    """Resolve historical report start date.

    An explicit ``start_date`` wins over every other selector so a caller can
    pin the window to a calendar range. `days` requests an exact rolling window
    ending today (inclusive), instead of the month-aligned window the `months`
    ranges use.
    """
    if start_date is not None:
        return start_date

    if days:
        return today - timedelta(days=days - 1)

    # Month presets count financial months by key and start where one starts.
    current = financial_month.key_date(financial_month.month_of(rule, today))
    if period == "ytd":
        if not 1 <= financial_year_start_month <= 12:
            raise ValueError("financial_year_start_month must be between 1 and 12")
        year = current.year - (current.month < financial_year_start_month)
        return financial_month.span_of_key(rule, f"{year}-{financial_year_start_month:02d}").start

    # A financial month steps back by keys: 30-day blocks overshoot the short
    # February of a rule keyed by the month a span ends in. The calendar month
    # keeps the day arithmetic it has always used.
    if rule != financial_month.DEFAULT_RULE:
        key = financial_month.shift_key(f"{current.year}-{current.month:02d}", -months)
        return financial_month.span_of_key(rule, key).start
    start = current - timedelta(days=months * 30)
    return financial_month.span_of_key(rule, f"{start.year}-{start.month:02d}").start


async def _get_report_assets(
    session: AsyncSession, workspace_id: uuid.UUID, since: date,
    account_ids: Optional[list[uuid.UUID]] = None,
    asset_group_ids: Optional[list[uuid.UUID]] = None,
) -> tuple[list[Asset], dict[str, list[tuple[date, float]]]]:
    """Assets held on ``since`` or later, with their whole native value series.

    The series is whole, not cut at the report's end: a market-priced holding's
    past values come from replaying its whole ledger, so cutting rows at the end
    could change an earlier value. It is the series the Assets page chart loads
    (ledger replay for market-priced holdings, stored amounts otherwise), and one
    load serves every snapshot of a report.
    """
    stmt = select(Asset).where(
        Asset.workspace_id == workspace_id,
        counts_in_history(),
        held_on(since),
    )
    if account_ids is not None:
        stmt = stmt.where(Asset.group_id.in_(asset_group_ids or []))
    assets = list((await session.execute(stmt)).scalars().all())
    return assets, await _load_asset_native_values(session, assets)


async def _net_worth_at(
    session: AsyncSession, workspace_id: uuid.UUID, cutoff: date,
    primary_currency: str = "USD",
    account_ids: Optional[list[uuid.UUID]] = None,
    asset_group_ids: Optional[list[uuid.UUID]] = None,
    accounts: Optional[list[Account]] = None,
    assets: Optional[tuple[list[Asset], dict[str, list[tuple[date, float]]]]] = None,
    balances: Optional[dict[tuple[uuid.UUID, date], float]] = None,
    rates: Optional[DatedRateBook] = None,
    last_items: Optional[dict[str, tuple[float, Decimal, ReportCompositionItem]]] = None,
) -> ReportDataPoint:
    """Compute a single net worth snapshot at a given date, converted to primary currency.

    Under a Collection filter (``account_ids`` set), only those accounts are
    summed and only assets in the collection's wallets (``asset_group_ids``)
    are included.

    ``accounts`` lets a caller that already fetched the account list for
    this workspace/filter pass it in, instead of re-querying
    it for every snapshot in a multi-point trend. Omit it to fetch as before.

    ``assets`` is the same for the assets: a caller building a multi-point
    trend passes the ``_get_report_assets`` result for the whole range in,
    instead of reloading the value series for every snapshot. Omit it to load
    them here.

    ``balances`` is the same for the account balances: the
    ``_account_balances_at`` read for the whole trend, keyed by account and
    cutoff, so a twelve-point report does not repeat every account's sum once
    per point (issue #584). A pair missing from it falls back to the
    single-account read.

    ``rates`` is the same for the exchange rates: one book for the whole trend
    reads each currency's series once, where a conversion per account and per
    asset at every point used to read ``fx_rates`` again each time, which made
    a daily year take tens of seconds (issue #866).

    ``last_items`` keeps each holding's latest amount and composition item
    across the snapshots of a trend, starting empty. A holding in the primary
    currency whose value did not change since the previous snapshot reuses its
    item: hundreds of holdings over a daily year built one per holding and day.
    """
    if rates is None:
        rates = DatedRateBook(session)
    if accounts is None:
        accounts = await _get_open_accounts(session, workspace_id, account_ids, closed_after=cutoff)
    # Same set the dashboard summary counts for this date (_open_on).
    accounts = [a for a in accounts if _open_on(a, cutoff)]

    accounts_total = 0.0
    liabilities_total = 0.0
    composition: list[ReportCompositionItem] = []

    # Cards on one consolidated credit line (same shared_balance_group) each
    # carry the whole line's debt, so they are summed as one item, the same way
    # the dashboard's _total_balance_by_currency does. Only credit cards: an
    # account retyped to checking keeps its group but no longer shares the debt.
    grouped: dict[str, list[Account]] = {}
    for account in accounts:
        shared = account.shared_balance_group if account.type == "credit_card" else None
        grouped.setdefault(shared or str(account.id), []).append(account)

    for key, group in grouped.items():
        account = group[0]
        bal = 0.0
        for member in group:
            cached = balances.get((member.id, cutoff)) if balances is not None else None
            bal += (
                cached
                if cached is not None
                else await _account_balance_at(session, member, cutoff)
            )
        if len(group) > 1 and account.shared_balance_group:
            # Each card's balance at the cutoff is the shared debt today minus
            # that card's own activity since, so the duplicates to strip are
            # today's shared debt once per extra card.
            today = app_today()
            cached_shared = balances.get((account.id, today)) if balances is not None else None
            current_shared = (
                cached_shared
                if cached_shared is not None
                else await _account_balance_at(session, account, today)
            )
            bal -= current_shared * (len(group) - 1)
        label = " + ".join(get_account_name(member) for member in group)
        converted, _ = await rates.convert(
            Decimal(str(abs(bal))), account.currency, primary_currency, cutoff
        )
        converted_val = float(converted)
        # The sign decides the bucket, for every account type: a card or loan
        # in credit (overpaid, refunded after the bill) is money the user
        # holds, and counting it as debt would subtract it from net worth.
        if bal < 0:
            liabilities_total += converted_val
            if converted_val > 0:
                composition.append(ReportCompositionItem(
                    key=key,
                    label=label,
                    value=round(converted_val, 2),
                    color=_ACCOUNT_TYPE_COLORS.get(account.type, "#6B7280"),
                    group="liabilities",
                ))
        else:
            accounts_total += converted_val
            if converted_val > 0:
                composition.append(ReportCompositionItem(
                    key=key,
                    label=label,
                    value=round(converted_val, 2),
                    color=_ACCOUNT_TYPE_COLORS.get(account.type, "#6B7280"),
                    group="accounts",
                ))

    # Per-asset composition at the cutoff date, from the same series as the
    # Assets page and dashboard (ledger replay for market-priced holdings). An
    # asset sold after the cutoff was still held on it.
    if assets is None:
        assets = await _get_report_assets(
            session, workspace_id, cutoff, account_ids, asset_group_ids
        )
    report_assets, asset_values = assets
    # Decimal until the one final rounding: sub-cent holdings must add up
    # exactly the way the wallet rollup does.
    assets_sum = Decimal("0")
    for asset in report_assets:
        # The preloaded list was selected with held_on(since): re-apply it for
        # this cutoff.
        if asset.sell_date is not None and asset.sell_date <= cutoff:
            continue
        key = str(asset.id)
        amount = _fill_forward_at(asset, asset_values[key], cutoff) or 0.0
        if amount > 0:
            last = last_items.get(key) if last_items is not None else None
            if last is not None and last[0] == amount:
                assets_sum += last[1]
                composition.append(last[2])
                continue
            converted, _ = await rates.convert(
                Decimal(str(amount)), asset.currency, primary_currency, cutoff,
                decimals=ASSET_PRICE_DECIMALS,
            )
            converted_val = round(float(converted), 2)
            assets_sum += converted
            item = ReportCompositionItem(
                key=key,
                label=asset.display_label,
                value=converted_val,
                color=_ASSET_TYPE_COLORS.get(asset.type, "#6B7280"),
                group="assets",
            )
            composition.append(item)
            # In another currency the day's rate changes the value too.
            if last_items is not None and asset.currency == primary_currency:
                last_items[key] = (amount, converted, item)

    assets_total = float(assets_sum.quantize(Decimal("0.01")))
    net_worth = accounts_total + assets_total - liabilities_total

    return ReportDataPoint(
        date=cutoff.isoformat(),
        value=round(net_worth, 2),
        breakdowns={
            "accounts": round(accounts_total, 2),
            "assets": round(assets_total, 2),
            "liabilities": round(liabilities_total, 2),
        },
        composition=composition,
    )


def _format_date_label(
    d: date, interval: str, rule: FinancialMonthRule = financial_month.DEFAULT_RULE
) -> str:
    """Format a date point based on interval granularity.

    Monthly and yearly buckets are named by financial month key (ADR 0105).
    """
    if interval == "daily":
        return d.isoformat()
    elif interval == "weekly":
        iso_year, iso_week, _ = d.isocalendar()
        return f"{iso_year}-W{iso_week:02d}"
    elif interval == "monthly":
        return financial_month.month_of(rule, d).key
    elif interval == "yearly":
        return financial_month.month_of(rule, d).key[:4]
    return d.isoformat()


def _date_points(
    start: date,
    end: date,
    interval: str,
    rule: FinancialMonthRule = financial_month.DEFAULT_RULE,
) -> list[date]:
    """Generate date points between start and end for the given interval."""
    points: list[date] = []
    current = start

    if interval == "daily":
        while current <= end:
            points.append(current)
            current += timedelta(days=1)
    elif interval == "weekly":
        while current <= end:
            points.append(current)
            current += timedelta(weeks=1)
    elif interval == "monthly":
        # One snapshot per month: its last day, capped at end
        for month in financial_month.months_between(rule, start, end):
            points.append(min(month.end, end))
    elif interval == "yearly":
        # One point per financial year: the start's anniversary, kept inside
        # that year. A shifted rule's year can begin in December, so stepping
        # twelve months alone would land twice in one year and skip another.
        first_year = int(financial_month.month_of(rule, start).key[:4])
        for offset in range(end.year - first_year + 2):
            year = first_year + offset
            first = financial_month.span_of_key(rule, f"{year:04d}-01").start
            if first > end:
                break
            last = financial_month.span_of_key(rule, f"{year:04d}-12").end
            point = min(max(_add_months(start, 12 * offset), first), last)
            if point <= end:
                points.append(point)
    else:
        # Default to monthly
        return _date_points(start, end, "monthly", rule)

    # Ensure the last point uses `end` so the final snapshot reflects today's data.
    # If the last generated point is in the same period as `end`, replace it;
    # otherwise append `end` as a new point.
    if points and points[-1] < end:
        if _format_date_label(points[-1], interval, rule) == _format_date_label(
            end, interval, rule
        ):
            points[-1] = end  # same label, use today's cutoff
        else:
            points.append(end)

    return points


async def get_report_data_range(
    session: AsyncSession,
    workspace_id: uuid.UUID,
) -> tuple[date | None, date | None]:
    """The span of transaction data the workspace actually has (issue #765).

    Feeds the Reports page year picker: the UI lists one entry per year
    between the lower bound and the current year. Buckets by the same
    reporting date the reports aggregate on, so a year only shows up when
    the reports can actually display it. Opening balances are excluded,
    their dates are synthetic. Ignored transactions and transactions in
    ignored categories are excluded too, as every report tab drops them.
    """
    accounting_mode = await get_credit_card_accounting_mode(session)
    result = await session.execute(
        select(
            func.min(reporting_date_col(accounting_mode)),
            func.max(reporting_date_col(accounting_mode)),
        )
        .outerjoin(Category, Transaction.category_id == Category.id)
        .where(
            Transaction.workspace_id == workspace_id,
            Transaction.source != "opening_balance",
            Transaction.is_ignored.is_(False),
            or_(Transaction.category_id.is_(None), Category.is_ignored.is_(False)),
        )
    )
    min_date, max_date = result.one()
    return min_date, max_date


async def get_net_worth_report(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    months: int = 12,
    interval: str = "monthly",
    currency: str = "USD",
    account_ids: Optional[list[uuid.UUID]] = None,
    asset_group_ids: Optional[list[uuid.UUID]] = None,
    period: str | None = None,
    financial_year_start_month: int = 1,
    start_date: date | None = None,
    end_date: date | None = None,
) -> ReportResponse:
    """Build a full ReportResponse for net worth over time."""
    # A wallet-only collection (wallets, no accounts) still filters.
    if asset_group_ids is not None and account_ids is None:
        account_ids = []
    real_today = app_today()
    axis_end = end_date or real_today
    rule = await financial_month.load_rule(session, workspace_id)
    start = _report_start_date(
        axis_end, months, period, financial_year_start_month=financial_year_start_month,
        start_date=start_date, rule=rule,
    )

    # Get user's primary currency
    user = await session.get(User, user_id)
    primary_currency = user.primary_currency if user else get_settings().default_currency

    points = _date_points(start, axis_end, interval, rule)

    # Fetch the account list once, including accounts closed during the
    # period; each point below keeps the ones still open on its date.
    accounts = await _get_open_accounts(session, workspace_id, account_ids, closed_after=start)

    # Load the assets once for the whole range.
    assets = await _get_report_assets(
        session, workspace_id, start, account_ids, asset_group_ids,
    )

    # Read every balance the snapshots need in one pass, instead of one sum per
    # account per snapshot (issue #584). Today is in the set for a shared
    # credit line's current debt, which each snapshot of it nets out.
    balances = await _account_balances_at(
        session, accounts, sorted({*points, start, app_today()}),
    )

    # One rate book for every snapshot (issue #866).
    rates = DatedRateBook(session)
    last_items: dict[str, tuple[float, Decimal, ReportCompositionItem]] = {}

    # Compute snapshot at each date point
    trend: list[ReportDataPoint] = []
    # Whether the headline (the last snapshot) counted an amount 1:1. Earlier
    # points or the baseline may have needed a fallback the headline did not.
    headline_estimated = False
    for point in points:
        rates.estimated = False
        dp = await _net_worth_at(
            session, workspace_id, point, primary_currency, account_ids, asset_group_ids,
            accounts=accounts, assets=assets, balances=balances, rates=rates,
            last_items=last_items,
        )
        dp.date = _format_date_label(point, interval, rule)
        dp.change = round(dp.value - trend[-1].value, 2) if trend else None
        trend.append(dp)
        headline_estimated = rates.estimated

    # Current snapshot (last point) for summary; baseline at period start for delta
    current = trend[-1] if trend else ReportDataPoint(
        date="", value=0, breakdowns={"accounts": 0, "assets": 0, "liabilities": 0}
    )
    # The first trend point's *actual* cutoff (`points[0]`, before its `.date`
    # was overwritten with a formatted label) equals `start` for every
    # interval except monthly and yearly, which snap to the period's end. Only
    # reuse it then: an approximate match would silently swap in the wrong
    # day's snapshot.
    if trend and points[0] == start:
        baseline = trend[0]
    else:
        baseline = await _net_worth_at(
            session, workspace_id, start, primary_currency, account_ids, asset_group_ids,
            accounts=accounts, assets=assets, balances=balances, rates=rates,
        )
    previous = baseline if trend else current

    change_amount = current.value - previous.value
    change_percent = (
        (change_amount / abs(previous.value) * 100)
        if previous.value != 0
        else None
    )

    summary = ReportSummary(
        primary_value=current.value,
        change_amount=round(change_amount, 2),
        change_percent=round(change_percent, 2) if change_percent is not None else None,
        # A balance or holding in the headline with no rate to the primary
        # currency was counted 1:1, the estimate the dashboard flags (#1165).
        fx_fallback=headline_estimated,
        breakdowns=[
            ReportBreakdown(
                key="accounts",
                label="Accounts",
                value=current.breakdowns.get("accounts", 0),
                color="#6366F1",
            ),
            ReportBreakdown(
                key="assets",
                label="Assets",
                value=current.breakdowns.get("assets", 0),
                color="#F59E0B",
            ),
            ReportBreakdown(
                key="liabilities",
                label="Liabilities",
                value=current.breakdowns.get("liabilities", 0),
                color="#F43F5E",
            ),
        ],
    )

    meta = ReportMeta(
        type="net_worth",
        series_keys=["accounts", "assets", "liabilities"],
        currency=primary_currency,
        interval=interval,
    )

    # Reuse the selected end date's per-item composition for the response-level
    # `composition` field (final snapshot for the donut).
    composition = trend[-1].composition if trend else []

    return ReportResponse(summary=summary, trend=trend, meta=meta, composition=composition)


def _interval_label_expr(
    interval: str,
    date_col=None,
    rule: FinancialMonthRule = financial_month.DEFAULT_RULE,
    window: tuple[date, date] | None = None,
):
    """SQL expression that groups transaction dates into interval buckets.

    A financial month rule needs `window`, the first and last date the query
    reads.
    """
    col = date_col if date_col is not None else Transaction.date
    if rule != financial_month.DEFAULT_RULE and interval not in ("daily", "weekly"):
        assert window is not None
        unit = "year" if interval == "yearly" else "month"
        return financial_month.key_expression(rule, col, *window, unit=unit)
    if interval == "daily":
        return func.to_char(col, 'YYYY-MM-DD')
    elif interval == "weekly":
        return func.concat(
            func.extract('isoyear', col).cast(String),
            '-W',
            func.lpad(func.extract('week', col).cast(String), 2, '0'),
        )
    elif interval == "yearly":
        return func.to_char(col, 'YYYY')
    else:  # monthly (default)
        return func.to_char(col, 'YYYY-MM')


# How far apart the two legs of one unpaired movement may be booked, the
# same window transfer detection uses for its suggestions.
MIRRORED_LEG_DAYS = 2


def _as_date(value) -> date:
    return value if isinstance(value, date) else date.fromisoformat(str(value)[:10])


def _without_mirrored_legs(rows):
    """Drop the two legs of one movement that were never paired.

    A card bill paid from a tracked account and imported from two statements
    is a debit on the account and a credit on the card, both in a
    `treat_as_transfer` category and neither with a `transfer_pair_id`. They
    are the same money, so neither is an investment contribution nor a
    withdrawal (#1551). A credit and a debit cancel when they share the
    category and the amount, sit on different accounts and are booked within
    `MIRRORED_LEG_DAYS`. Pairs are a maximum matching, so the result does not
    depend on row order. Rows are (category id, name, color, type, amount,
    account id, booking date, ...); the rest come back without account and
    date, with any column after them kept.

    Legs of one group on the same account and day are interchangeable, so
    they are matched as one class with a count: a thousand identical legs
    are one node, not a thousand (#319).
    """
    groups: dict[tuple, tuple[dict, dict]] = {}
    for index, row in enumerate(rows):
        key = (row[0], round(abs(float(row[4] or 0)), 2))
        credits, debits = groups.setdefault(key, ({}, {}))
        side = credits if row[3] == "credit" else debits
        side.setdefault((_as_date(row[6]), str(row[5])), []).append(index)

    dropped: set[int] = set()
    for credits, debits in groups.values():
        credit_keys = sorted(credits)
        debit_keys = sorted(debits)
        debit_days = [day for day, _ in debit_keys]
        window = timedelta(days=MIRRORED_LEG_DAYS)
        fits = [
            [
                j
                for j in range(
                    bisect_left(debit_days, day - window),
                    bisect_right(debit_days, day + window),
                )
                if debit_keys[j][1] != account
            ]
            for day, account in credit_keys
        ]
        pairs = _max_leg_pairs(
            [len(credits[k]) for k in credit_keys],
            [len(debits[k]) for k in debit_keys],
            fits,
        )
        for (i, j), count in pairs.items():
            dropped.update(credits[credit_keys[i]][:count])
            del credits[credit_keys[i]][:count]
            dropped.update(debits[debit_keys[j]][:count])
            del debits[debit_keys[j]][:count]
    return [row[:5] + tuple(row[7:]) for index, row in enumerate(rows) if index not in dropped]


# Accounts that owe money: a credit on one pays the debt down, so it is never
# money taken out of an investment (#251).
_DEBT_ACCOUNT_TYPES = frozenset({"credit_card", "loan"})
# The default "Transfers" category in every language: money moved between the
# user's own accounts, not set aside or taken out of an investment (#251).
_TRANSFER_CATEGORY_NAMES = frozenset(name_variants(DEFAULT_CATEGORIES["transfers"]))


def _investment_move_group(
    txn_type: str,
    account_type: str | None,
    category_name: str | None,
    *,
    category_source: str | None = None,
    category_source_key: str | None = None,
    pays_debt: bool = False,
):
    """The Money Map group of a one-sided movement, or None when it is not one.

    A debit is a contribution and a credit a withdrawal (#1418), except a
    one-sided leg in the default Transfers category, which only moves money
    between accounts, and a credit on a card or loan, which pays a bill. A
    debit in a category that `pays_debt` (the workspace books it on a card or
    loan as the bill's credit) pays a bill too, whose other leg was never
    imported.
    """
    if category_source is None and category_source_key in DEFAULT_CATEGORIES:
        if category_source_key == "transfers":
            return None
    elif category_source_key is None and category_name in _TRANSFER_CATEGORY_NAMES:
        return None
    if txn_type != "credit":
        return None if pays_debt else "investments"
    if account_type in _DEBT_ACCOUNT_TYPES:
        return None
    return "withdrawals"


def _max_leg_pairs(
    credit_sizes: list[int], debit_sizes: list[int], fits: list[list[int]]
) -> dict[tuple[int, int], int]:
    """How many legs of credit class i pair with debit class j, at most.

    Maximum flow (Dinic) from the credit classes to the debit classes, each
    with its number of legs as capacity. Iterative, so a large group never
    runs into the recursion limit.
    """
    n_credits = len(credit_sizes)
    source = n_credits + len(debit_sizes)
    sink = source + 1
    graph: list[list[int]] = [[] for _ in range(sink + 1)]
    to: list[int] = []
    cap: list[int] = []

    def add(u: int, v: int, w: int) -> int:
        graph[u].append(len(to))
        to.append(v)
        cap.append(w)
        graph[v].append(len(to))
        to.append(u)
        cap.append(0)
        return len(to) - 2

    for i, size in enumerate(credit_sizes):
        add(source, i, size)
    for j, size in enumerate(debit_sizes):
        add(n_credits + j, sink, size)
    pair_edges = {
        (i, j): add(i, n_credits + j, credit_sizes[i])
        for i, js in enumerate(fits)
        for j in js
    }

    while True:
        level = [-1] * len(graph)
        level[source] = 0
        queue = deque([source])
        while queue:
            u = queue.popleft()
            for e in graph[u]:
                if cap[e] > 0 and level[to[e]] < 0:
                    level[to[e]] = level[u] + 1
                    queue.append(to[e])
        if level[sink] < 0:
            break
        next_edge = [0] * len(graph)
        path: list[int] = []
        u = source
        while True:
            if u == sink:
                push = min(cap[e] for e in path)
                for e in path:
                    cap[e] -= push
                    cap[e ^ 1] += push
                path.clear()
                u = source
                continue
            edges = graph[u]
            while next_edge[u] < len(edges):
                e = edges[next_edge[u]]
                if cap[e] > 0 and level[to[e]] == level[u] + 1:
                    break
                next_edge[u] += 1
            if next_edge[u] < len(edges):
                e = edges[next_edge[u]]
                path.append(e)
                u = to[e]
                continue
            if not path:
                break
            # Dead end: back up and skip the edge that led here.
            level[u] = -1
            u = to[path.pop() ^ 1]
            next_edge[u] += 1

    pairs: dict[tuple[int, int], int] = {}
    for (i, j), e in pair_edges.items():
        flow = credit_sizes[i] - cap[e]
        if flow > 0:
            pairs[(i, j)] = flow
    return pairs


class _ForecastEntry(NamedTuple):
    """One row the income-expenses forecast adds, in the viewer's currency.

    ``parts`` is the per-category split of a forecast transaction, each with
    its category and its share of the row; a recurring projection carries its
    own ``category_id`` and no parts. ``fraction`` is the viewer's share of
    the row, and ``amount`` is already converted.
    """

    date: date
    group: str
    amount: float
    fraction: float
    category_id: Optional[uuid.UUID]
    parts: Optional[list[tuple[Optional[uuid.UUID], Optional[Category], Decimal]]]


async def get_income_expenses_report(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    months: int = 12,
    interval: str = "monthly",
    currency: str = "USD",
    account_ids: Optional[list[uuid.UUID]] = None,
    period: str | None = None,
    days: int | None = None,
    financial_year_start_month: int = 1,
    start_date: date | None = None,
    end_date: date | None = None,
    include_forecasts: bool = False,
) -> ReportResponse:
    """Build income/expenses; explicit custom windows include actuals only.

    ``include_forecasts`` keeps the estimates for an explicit window that
    comes from a preset (This Month, Last Month, a window stepped back).
    """
    filtered = account_ids is not None
    acct_filter = [Transaction.account_id.in_(account_ids)] if filtered else []
    real_today = app_today()
    axis_end = end_date or real_today
    rule = await financial_month.load_rule(session, workspace_id)
    start = _report_start_date(
        axis_end,
        months,
        period=period,
        days=days,
        financial_year_start_month=financial_year_start_month,
        start_date=start_date,
        rule=rule,
    )

    # Get user's primary currency + global reporting mode
    user = await session.get(User, user_id)
    primary_currency = user.primary_currency if user else get_settings().default_currency
    viewer = await viewer_currency(session, primary_currency)
    accounting_mode = await get_credit_card_accounting_mode(session)
    report_date = reporting_date_col(accounting_mode)

    label_expr = _interval_label_expr(
        interval, report_date, rule, (start, axis_end)
    ).label('period')

    # Use amount_primary when available, fall back to amount. Every query
    # summing it joins the category lines, so a split transaction counts part
    # by part (and its transfer-like parts drop out alone).
    amount_expr = line_primary_or_amount(viewer)
    # A credit filed in a spending category is money back on it (#1177): it
    # is read as a debit with the amount negated, so it nets that category.
    direction = case(
        (is_money_back(line_category_id()), literal(MONEY_BACK)), else_=Transaction.type
    )

    # One read of the window feeds the summary and the per-category trend
    # below: this query already groups the same rows by period and category,
    # and the summary's totals are its rollup (issue #584). The window used to
    # be aggregated twice, once for each of them.
    cat_trend_result = await session.execute(
        with_category_lines(
            select(
                label_expr,
                Category.id,
                Category.name,
                Category.color,
                direction,
                func.sum(amount_expr),
            ).select_from(Transaction)
        )
        .outerjoin(Category, line_category_id() == Category.id)
        .where(
            Transaction.workspace_id == workspace_id,
            report_date >= start,
            report_date <= axis_end,
            # The two types the summary counts: "credit" is income and "debit"
            # is expenses, and any other stored value belongs to neither. The
            # sparkline and the donut read this query, so a row the summary
            # leaves out must not reach them or both read higher (#345).
            Transaction.type.in_(("credit", "debit")),
            Transaction.source != "opening_balance",
            Transaction.status == "posted",
            counts_as_user_pnl(line_category_id()),
            *acct_filter,
        )
        .group_by(label_expr, Category.id, Category.name, Category.color, direction)
    )
    cat_trend_rows = list(cat_trend_result.all())

    # Build the actual (posted-only) data map. Forecast rows are kept in a
    # separate map below so the report can expose the same distinction as
    # balances: actual income/expenses never silently absorb pending entries.
    # The parts are summed in Decimal, as the database did, so the totals come
    # out exactly what the aggregate returned before.
    period_totals: dict[str, list[Decimal]] = {}
    for period_label, _cat_id, _cat_name, _cat_color, txn_type, total_amount in cat_trend_rows:
        running = period_totals.setdefault(period_label, [Decimal(0), Decimal(0), Decimal(0)])
        slot = {"credit": 0, "debit": 1, MONEY_BACK: 2}[txn_type]
        running[slot] += Decimal(total_amount or 0)
    data_map: dict[str, tuple[float, float]] = {}
    for period_label, (income_total, expense_total, money_back_total) in period_totals.items():
        data_map[period_label] = (
            float(income_total), abs(float(expense_total)) - abs(float(money_back_total)),
        )

    # Subtract non-owner shares of the user's own splits per period — the
    # user shouldn't be charged for the parts they're owed back. Each row's
    # shares come off at the rate stored on that row, as on the dashboard
    # (owner_split_offset_pnl), not at today's rate.
    from app.models.transaction_split import TransactionSplit as _TS_

    owner_columns = (
        Transaction.id,
        Transaction.category_id,
        Transaction.type,
        Transaction.currency,
        Transaction.amount,
        Transaction.amount_primary,
        Transaction.date,
    )
    from app.models.group_settlement import GroupSettlement as _GS_

    split_filters = (
        Transaction.workspace_id == workspace_id,
        report_date >= start,
        report_date <= axis_end,
        Transaction.source != "opening_balance",
        Transaction.status == "posted",
        counts_as_user_pnl(Transaction.category_id),
    )
    owner_filters = (Transaction.user_id == user_id, *split_filters)
    owner_offset_rows = [] if filtered else [
        *(await session.execute(
            select(label_expr, *owner_columns, func.sum(_TS_.share_amount))
            .select_from(_TS_)
            .join(Transaction, _TS_.transaction_id == Transaction.id)
            .where(*owner_filters, _TS_.group_member_id.notin_(_viewer_member_ids(user_id)))
            .group_by(label_expr, *owner_columns)
        )).all(),
        # A credit's settled part is money paid back, not income, as on the
        # dashboard (_owner_split_rows).
        *(await session.execute(
            select(label_expr, *owner_columns, func.sum(_GS_.amount))
            .select_from(_GS_)
            .join(Transaction, _GS_.receiver_transaction_id == Transaction.id)
            .where(*owner_filters, Transaction.type == "credit")
            .group_by(label_expr, *owner_columns)
        )).all(),
        # Another member's split expense counts the viewer's share.
        *await member_split_rows(
            session, user_id, split_filters, viewer, lead=(label_expr,)
        ),
    ]
    # Reimbursement allocations come off the same way, each side in its own
    # row's period (see `reimbursement_netting`). A negative part adds to its
    # total: the excess of an anchor paid back more than in full.
    reimbursement_offsets = [] if filtered else await reimbursement_offset_parts(
        session, user_id, start, axis_end,
        use_effective_date=accounting_mode == "accrual",
        primary_currency=primary_currency,
        workspace_id=workspace_id,
        end_inclusive=True,
        label_expr=label_expr,
        # The actuals above count posted rows up to the window's end, so the
        # offsets reach as far.
        cutoff=axis_end,
    )
    # A money-back credit was counted as a negated debit (#1177), so what
    # comes off it comes off there too, negated.
    settled_lines = await credit_lines(
        session, [row[1] for row in owner_offset_rows if row[3] == "credit"]
    )
    money_back = await money_back_ids(
        session,
        [row[2] for row in owner_offset_rows if row[3] == "credit"]
        + [cat for lines in settled_lines.values() for cat, _amount, _counts in lines]
        + [
            part.category_id for part in reimbursement_offsets
            if part.type == part.row_type == "credit"
        ],
    )
    reimbursement_offsets = [
        dataclasses.replace(part, type="debit", amount=-part.amount)
        if part.type == part.row_type == "credit" and part.category_id in money_back
        else part
        for part in reimbursement_offsets
    ]
    owner_rates: dict[tuple[str, date], Optional[Decimal]] = {}
    # (period, category_id, type, share in primary), reused by the category
    # trend below so both views take off the same amounts.
    owner_offsets: list[tuple[str, Optional[uuid.UUID], str, float]] = []
    # Signed shares are summed per period before the zero floor, so the
    # result does not depend on the order the rows come back in.
    period_offsets: dict[str, tuple[float, float]] = {}
    # Money back left per period, and per category and period, once its own
    # offsets are off. Others' shares never take spending below zero, but
    # money back does (#1177), so this is how far below it a total can go.
    returned: dict[str, float] = {}
    returned_by_category: dict[tuple[str, str], float] = {}

    def give_back(period: str, category_id: Optional[uuid.UUID], amount: float) -> None:
        returned[period] = returned.get(period, 0.0) + amount
        key = (str(category_id) if category_id else "uncategorized", period)
        returned_by_category[key] = returned_by_category.get(key, 0.0) + amount

    for period_label, cat_id, _name, _color, txn_type, total_amount in cat_trend_rows:
        if txn_type == MONEY_BACK:
            give_back(period_label, cat_id, abs(float(total_amount or 0)))
    for row in owner_offset_rows:
        period, category_id, tx_type = row[0], row[2], row[3]
        share = await _others_share_in_primary(
            session, tuple(row[1:]), primary_currency, owner_rates
        )
        if share is None:
            continue
        lines = settled_lines.get(row[1]) if tx_type == "credit" else None
        for part_category_id, part_share in share_by_line(category_id, share, lines):
            part_type = tx_type
            if tx_type == "credit" and part_category_id in money_back:
                part_type, part_share = "debit", -part_share
                give_back(period, part_category_id, float(part_share))
            owner_offsets.append((period, part_category_id, part_type, float(part_share)))
            off_income, off_expenses = period_offsets.get(period, (0.0, 0.0))
            if part_type == "credit":
                off_income += float(part_share)
            elif part_type == "debit":
                off_expenses += float(part_share)
            period_offsets[period] = (off_income, off_expenses)
    for part in reimbursement_offsets:
        off_income, off_expenses = period_offsets.get(part.label, (0.0, 0.0))
        if part.type == "credit":
            off_income += float(part.amount)
        else:
            if part.row_type == "credit":
                give_back(part.label, part.category_id, float(part.amount))
            off_expenses += float(part.amount)
        period_offsets[part.label] = (off_income, off_expenses)
    for period, (off_income, off_expenses) in period_offsets.items():
        existing_income, existing_expenses = data_map.get(period, (0.0, 0.0))
        data_map[period] = (
            max(0.0, existing_income - off_income),
            max(min(0.0, -returned.get(period, 0.0)), existing_expenses - off_expenses),
        )

    # Layer in the viewer's share from group splits — concert tickets
    # paid by a friend show up as the viewer's expense in their P/L
    # picture, just like in /transactions and the dashboard. Group by
    # currency so we can FX-convert each bucket to primary correctly.
    from app.models.transaction_split import TransactionSplit

    # The viewer's memberships, self-member included: their share of an
    # invited member's expense counts here too (#1305). Rows the viewer
    # created stay out via `user_id != user_id`, so an in-Pessoal
    # transaction never surfaces in Trabalho's report.
    viewer_member_ids = invited_group_member_ids(user_id)
    # Each share is read in the viewer's currency at its row's date, the
    # value the transactions list shows for the projected row (#269).
    shared_filters = (
        TransactionSplit.group_member_id.in_(viewer_member_ids),
        Transaction.user_id != user_id,
        Transaction.workspace_id != workspace_id,
        in_bound_workspace(Transaction.workspace_id),
        report_date >= start,
        report_date <= axis_end,
        # The same two types the summary sums, so a row with an unknown
        # stored type adds to neither (#345).
        Transaction.type.in_(("credit", "debit")),
        Transaction.source != "opening_balance",
        Transaction.status == "posted",
        counts_as_user_pnl(Transaction.category_id),
    )
    shared_by_period = {} if filtered else await viewer_shares_in_primary(
        session, (label_expr,), shared_filters, primary_currency, viewer
    )
    from app.services.fx_rate_service import convert as fx_convert
    for (period,), (share_income, share_expenses) in shared_by_period.items():
        existing_income, existing_expenses = data_map.get(period, (0.0, 0.0))
        data_map[period] = (
            existing_income + float(share_income),
            existing_expenses + float(share_expenses),
        )

    # Custom windows report only actuals, including when they end today.
    # Presets retain their existing full-month estimates, also when the page
    # sends them as explicit dates (issue #1408).
    include_forecasts = include_forecasts or (start_date is None and end_date is None)
    forecast_map: dict[str, tuple[float, float]] = {}

    # Add the window's recurring projections, forecast rows and open claims
    # (consistent with the dashboard). Each source answers a half-open range,
    # so the whole window is one read per source: walking month by month
    # re-read the same recurring rules for every month and returned no rows on
    # most of them (issue #584).
    from app.services.dashboard_service import _get_recurring_projections

    # Months up to the window's end: a window stepped back ends before today,
    # and its summary must not pick up the months after it.
    # Daily and weekly series stay on the calendar (ADR 0105).
    span_rule = financial_month.DEFAULT_RULE if interval in ("daily", "weekly") else rule
    window_end = financial_month.month_of(span_rule, axis_end).end + timedelta(days=1)
    # One read of the window feeds the summary and the category composition
    # below. Composition covers whole months, so the read starts on the first
    # day of the window's first month; the summary drops the rows before its
    # own start, which a day-window can put mid-month.
    forecast_entries: list[_ForecastEntry] = []
    claims = []
    if include_forecasts and start <= axis_end:
        forecast_start = financial_month.month_of(span_rule, start).start
        projections = await _get_recurring_projections(
            session, workspace_id, forecast_start, window_end, account_ids,
            accounting_mode=accounting_mode,
        )
        projected_money_back = await money_back_ids(
            session, [proj["category_id"] for proj in projections if proj["type"] == "credit"]
        )
        for proj in projections:
            refund = proj["type"] == "credit" and proj["category_id"] in projected_money_back
            # Convert to primary currency
            converted, _ = await fx_convert(
                session, Decimal(str(proj["amount"])), proj["currency"], primary_currency,
            )
            # The projection's own date: in accrual a card charge is due on
            # its bill's date, which can sit days after the month's cursor.
            forecast_entries.append(_ForecastEntry(
                date=proj["date"],
                group="income" if proj["type"] == "credit" and not refund else "expenses",
                amount=-float(converted) if refund else float(converted),
                fraction=1.0,
                category_id=proj["category_id"],
                parts=None,
            ))
        forecast_transactions = await _get_forecast_transactions(
            session, workspace_id, forecast_start, window_end, account_ids,
            range_date_col=report_date,
        )
        forecast_fractions = (
            {} if filtered
            else await forecast_owner_share_fractions(
                session, user_id, forecast_transactions, primary_currency=primary_currency
            )
        )
        for tx in forecast_transactions:
            parts = user_pnl_parts(tx)
            if not parts:
                continue
            stamped = await viewer.convert(
                session, tx.user_id, tx.amount_primary, tx.date,
                currency=tx.currency, amount=tx.amount,
            )
            if stamped is not None:
                amount = abs(float(stamped))
            else:
                converted, _ = await fx_convert(
                    session, Decimal(str(abs(tx.amount))), tx.currency, primary_currency,
                )
                amount = abs(float(converted))
            # A credit's parts in spending categories are money back on
            # them (#1177): they go to expenses with the ratio negated.
            by_group: dict[str, list] = {}
            for part_category_id, category, ratio in parts:
                group = "income" if pnl_direction(tx.type, category) == "income" else "expenses"
                signed = ratio if tx.type == "debit" or group == "income" else -ratio
                by_group.setdefault(group, []).append((part_category_id, category, signed))
            for group, group_parts in by_group.items():
                forecast_entries.append(_ForecastEntry(
                    date=reporting_date_value(tx, accounting_mode),
                    group=group,
                    amount=amount,
                    fraction=float(forecast_fractions.get(tx.id, 1)),
                    category_id=None,
                    parts=group_parts,
                ))

        # Invoices still owed, at the date they were promised for. Only
        # the unallocated balance, so a claim and the payment that
        # settles it never both land in the same month. Skipped when the
        # report is narrowed to particular accounts: a claim has no
        # account until somebody pays it.
        # `is None`, not falsy: a collection holding only wallets narrows
        # the report to an empty set of bank accounts, and an empty list
        # means filtered to nothing rather than not filtered at all.
        if account_ids is None:
            claims = list(await invoice_forecast_service.claims_in_range(
                session, workspace_id, forecast_start, window_end
            ))

    for entry in forecast_entries:
        if entry.date < start:
            continue
        amount = entry.amount
        if entry.parts:
            # A split forecast row adds its parts back up, as the summary
            # has always counted it.
            ratio = sum((part_ratio for _id, _cat, part_ratio in entry.parts), Decimal("0"))
            amount *= float(ratio) * entry.fraction
        else:
            amount *= entry.fraction
        label = _format_date_label(entry.date, interval, rule)
        existing_income, existing_expenses = forecast_map.get(label, (0.0, 0.0))
        if entry.group == "income":
            forecast_map[label] = (existing_income + amount, existing_expenses)
        else:
            forecast_map[label] = (existing_income, existing_expenses + amount)

    for claim in claims:
        if claim.due_date < start:
            continue
        converted, _ = await fx_convert(
            session, claim.amount, claim.currency, primary_currency,
        )
        claim_amount = abs(float(converted))
        label = _format_date_label(claim.due_date, interval, rule)
        existing_income, existing_expenses = forecast_map.get(label, (0.0, 0.0))
        if claim.direction == "receivable":
            forecast_map[label] = (existing_income + claim_amount, existing_expenses)
        else:
            forecast_map[label] = (existing_income, existing_expenses + claim_amount)

    # Generate all expected date points and map to results
    points = _date_points(start, axis_end, interval, rule)
    trend: list[ReportDataPoint] = []
    total_income = 0.0
    total_expenses = 0.0
    for point in points:
        label = _format_date_label(point, interval, rule)
        income, expenses = data_map.get(label, (0.0, 0.0))
        forecast_income, forecast_expenses = forecast_map.get(label, (0.0, 0.0))
        net = round(income - expenses, 2)
        total_income += income
        total_expenses += expenses
        trend.append(ReportDataPoint(
            date=label,
            value=net,
            breakdowns={
                "income": round(income, 2),
                "expenses": round(expenses, 2),
                "projectedIncome": round(forecast_income, 2),
                "projectedExpenses": round(forecast_expenses, 2),
            },
        ))

    # A daily preset's visible axis ends today, but the monthly forecast query
    # can still contain future installments/generate-ahead rows in the current
    # month. Keep those rows in the projected summary even when they have no
    # historical point to render yet.
    projected_income = sum(income for income, _ in forecast_map.values())
    projected_expenses = sum(expenses for _, expenses in forecast_map.values())

    total_net = round(total_income - total_expenses, 2)

    # Compare last point vs first point net income
    current_net = trend[-1].value if trend else 0.0
    previous_net = trend[0].value if len(trend) > 1 else 0.0
    change_amount = current_net - previous_net
    change_percent = (
        (change_amount / abs(previous_net) * 100)
        if previous_net != 0
        else None
    )

    summary = ReportSummary(
        primary_value=total_net,
        change_amount=round(change_amount, 2),
        change_percent=round(change_percent, 2) if change_percent is not None else None,
        breakdowns=[
            ReportBreakdown(
                key="income",
                label="Income",
                value=round(total_income, 2),
                color="#10B981",
            ),
            ReportBreakdown(
                key="expenses",
                label="Expenses",
                value=round(total_expenses, 2),
                color="#F43F5E",
            ),
            ReportBreakdown(
                key="projectedIncome",
                label="Projected Income",
                value=round(projected_income, 2),
                color="#34D399",
            ),
            ReportBreakdown(
                key="projectedExpenses",
                label="Projected Expenses",
                value=round(projected_expenses, 2),
                color="#FB7185",
            ),
            ReportBreakdown(
                key="netIncome",
                label="Net Income",
                value=total_net,
                color="#6366F1",
            ),
        ],
    )

    meta = ReportMeta(
        type="income_expenses",
        series_keys=["income", "expenses", "projectedIncome", "projectedExpenses"],
        currency=primary_currency,
        interval=interval,
    )

    # Collect composition into a mutable map so projections can be added.
    # The P&L entries are filled once the category trend has taken the owner
    # shares off period by period, so a slice carries the same zero floor as
    # the summary and the sparkline total (#264).
    # Key: (cat_key, group) -> {label, color, value}
    comp_map: dict[tuple[str, str], dict] = {}

    # Investment-style outflows: transactions in `treat_as_transfer` categories
    # are excluded from P&L by counts_as_user_pnl (an investment application's
    # counterpart is an Asset/Holding, not spending). But for the cashflow Sankey
    # we surface them as their own "investments" group — money set aside, distinct
    # from spending and from leftover surplus (mirrors how Sure shows an
    # "Investment Contributions" node). Paired account transfers stay excluded via
    # the transfer_pair_id filter, so only one-sided movements appear here:
    # debits are contributions, credits are withdrawals, which the Sankey draws
    # as a source of money beside income (#1418). Rows, not sums: the two legs
    # of one movement that were never paired are dropped first. What is left
    # of a bill payment or a plain transfer stays out (#251).
    inv_result = await session.execute(
        with_category_lines(
            select(
                Category.id,
                Category.name,
                Category.color,
                Transaction.type,
                # Legs pair on the stored amount: converted at each leg's own
                # date, two equal legs a day apart differ by the rate move.
                line_primary_or_amount(),
                Transaction.account_id,
                # Legs pair by when they were booked; the reporting date only
                # picks the period.
                Transaction.date,
                Account.type,
                amount_expr,
                Category.source,
                Category.source_key,
            ).select_from(Transaction)
        )
        .join(Category, line_category_id() == Category.id)
        .outerjoin(Account, Transaction.account_id == Account.id)
        .where(
            Transaction.workspace_id == workspace_id,
            report_date >= start,
            report_date <= axis_end,
            Transaction.source != "opening_balance",
            Transaction.status == "posted",
            Transaction.transfer_pair_id.is_(None),
            Transaction.is_ignored.is_(False),
            Transaction.exclude_from_pnl.is_(False),
            Category.treat_as_transfer.is_(True),
            Category.is_ignored.is_(False),
            *acct_filter,
        )
    )
    one_sided = _without_mirrored_legs(list(inv_result.all()))
    # Categories that pay a debt: on a card or loan, at any date, the
    # workspace books them mostly as credits, the bill payments' card legs.
    # A purchase put in an investment category is a debit there, so it
    # never turns that category's contributions off, and neither does a
    # purchase refunded in full.
    debit_cat_ids = {row[0] for row in one_sided if row[3] != "credit"}
    debt_cat_ids: set[uuid.UUID] = set()
    if debit_cat_ids:
        is_credit = case((Transaction.type == "credit", 1), else_=0)
        debt_cat_ids = set(
            (
                await session.execute(
                    with_category_lines(select(line_category_id()).select_from(Transaction))
                    .join(Account, Transaction.account_id == Account.id)
                    .where(
                        Transaction.workspace_id == workspace_id,
                        Account.type.in_(_DEBT_ACCOUNT_TYPES),
                        line_category_id().in_(debit_cat_ids),
                        # Only rows the report counts are evidence; a
                        # paired card credit still is.
                        Transaction.source != "opening_balance",
                        Transaction.status == "posted",
                        Transaction.is_ignored.is_(False),
                        Transaction.exclude_from_pnl.is_(False),
                        # A refund the bank names gives a purchase back; it
                        # pays no bill.
                        not_(is_card_refund()),
                    )
                    .group_by(line_category_id())
                    .having(func.sum(is_credit) * 2 > func.count())
                )
            ).scalars()
        )
    moves: dict[tuple[uuid.UUID, str], list] = {}
    for cat_id, cat_name, cat_color, txn_type, _stored, account_type, total_amount, cat_source, cat_source_key in (
        one_sided
    ):
        group = _investment_move_group(
            txn_type,
            account_type,
            cat_name,
            category_source=cat_source,
            category_source_key=cat_source_key,
            pays_debt=cat_id in debt_cat_ids,
        )
        if group is None:
            continue
        entry = moves.setdefault((cat_id, group), [cat_name, cat_color, 0.0])
        entry[2] += abs(float(total_amount or 0))
    for (cat_id, group), (cat_name, cat_color, amount) in moves.items():
        if round(amount, 2) <= 0:
            continue
        comp_map[(str(cat_id), group)] = {
            "label": cat_name or "Investments",
            "color": cat_color or "#0EA5E9",
            "value": amount,
        }

    # Per-category trend (sparklines) for the full date range, read above
    # together with the summary totals.

    # Collect into dict[(cat_key, group)] -> {label, color, total, periods}
    cat_trend_map: dict[tuple[str, str], dict] = {}
    for row in cat_trend_rows:
        period_label, cat_id, cat_name, cat_color, txn_type, total_amount = row
        amount = abs(float(total_amount or 0))
        if amount <= 0:
            continue
        if txn_type == MONEY_BACK:
            amount = -amount
        cat_key = str(cat_id) if cat_id else "uncategorized"
        group = "income" if txn_type == "credit" else "expenses"
        map_key = (cat_key, group)
        if map_key not in cat_trend_map:
            cat_trend_map[map_key] = {
                "label": cat_name if cat_name else "Uncategorized",
                "color": cat_color if cat_color else "#6B7280",
                "total": 0.0,
                "periods": {},
            }
        cat_trend_map[map_key]["total"] += amount
        cat_trend_map[map_key]["periods"][period_label] = (
            cat_trend_map[map_key]["periods"].get(period_label, 0.0) + amount
        )

    # Subtract non-owner shares of own splits per (period, category) — keeps
    # the per-category trend consistent with the share-only summary, with the
    # same per-row amounts the summary took off.
    # Summed per category and per (category, period) before the zero floor,
    # like the summary, so row order cannot change the result.
    cat_offsets: dict[tuple[str, str], dict[str, float]] = {}
    for period_label, cat_id, tx_type, offset in owner_offsets:
        if tx_type not in ("debit", "credit"):
            continue
        cat_key = str(cat_id) if cat_id else "uncategorized"
        map_key = (cat_key, "expenses" if tx_type == "debit" else "income")
        if map_key not in cat_trend_map:
            continue
        by_period = cat_offsets.setdefault(map_key, {})
        by_period[period_label] = by_period.get(period_label, 0.0) + offset
    # Reimbursement parts come off both groups. The excess of an anchor paid
    # back more than in full adds to the other group, where its category may
    # have had nothing yet.
    added = {p.category_id for p in reimbursement_offsets if p.amount < 0} - {None}
    added_categories: dict = {}
    if added:
        rows = await session.execute(select(Category).where(Category.id.in_(added)))
        added_categories = {category.id: category for category in rows.scalars()}
    for part in reimbursement_offsets:
        cat_key = str(part.category_id) if part.category_id else "uncategorized"
        map_key = (cat_key, "income" if part.type == "credit" else "expenses")
        if map_key not in cat_trend_map:
            if part.amount >= 0:
                continue
            category = added_categories.get(part.category_id)
            cat_trend_map[map_key] = {
                "label": category.name if category else "Uncategorized",
                "color": category.color if category else "#6B7280",
                "total": 0.0,
                "periods": {},
            }
        by_period = cat_offsets.setdefault(map_key, {})
        by_period[part.label] = by_period.get(part.label, 0.0) + float(part.amount)
    # The total is the sum of the floored periods, the same boundary the
    # summary uses, so the series and its total always agree.
    for map_key, by_period in cat_offsets.items():
        entry = cat_trend_map[map_key]
        for period_label, offset in by_period.items():
            cur_period = entry["periods"].get(period_label, 0.0)
            # The floor the summary uses: money back can take spending below it.
            floor = (
                min(0.0, -returned_by_category.get((map_key[0], period_label), 0.0))
                if map_key[1] == "expenses"
                else 0.0
            )
            entry["periods"][period_label] = max(floor, cur_period - offset)
        entry["total"] = sum(entry["periods"].values())

    # Layer in the viewer's share of splits they did not pay for, the same
    # cross-workspace rows the summary above adds (#242). The author guard
    # and the current-workspace exclusion mirror it: a row that lives in the
    # reported workspace is already counted whole in the composition below.
    # Each share is read as the summary reads it, so a slice adds up to its
    # drill-down (#269).
    shared_by_category = {} if filtered else await viewer_shares_in_primary(
        session,
        (label_expr, Transaction.category_id),
        shared_filters,
        primary_currency,
        viewer,
    )
    shared_category_ids = {cat for (_p, cat) in shared_by_category if cat is not None}
    shared_category_map = (
        await resolve_viewer_category_map(session, shared_category_ids, workspace_id)
        if shared_category_ids
        else {}
    )
    unmapped_foreign_ids = {
        cid for cid in shared_category_ids if shared_category_map.get(cid) is None
    }
    shared_category_meta = (
        {
            cat_id: (name, color)
            for cat_id, name, color in (
                await session.execute(
                    select(Category.id, Category.name, Category.color).where(
                        Category.id.in_(unmapped_foreign_ids)
                    )
                )
            ).all()
        }
        if unmapped_foreign_ids
        else {}
    )
    shared_slices = [
        (period_label, cat_id, txn_type, value)
        for (period_label, cat_id), totals in shared_by_category.items()
        for txn_type, value in zip(("credit", "debit"), totals)
    ]
    for period_label, cat_id, txn_type, value in shared_slices:
        # Signed: a share of money back comes off its category (#1177).
        amount = float(value)
        if not amount:
            continue
        mapped_cat = shared_category_map.get(cat_id) if cat_id is not None else None
        if mapped_cat is not None:
            cat_key = str(mapped_cat.id)
            label = mapped_cat.name
            color = mapped_cat.color or "#6B7280"
        else:
            cat_name, cat_color = shared_category_meta.get(cat_id, (None, None))
            cat_key = str(cat_id) if cat_id else "uncategorized"
            label = cat_name or "Uncategorized"
            color = cat_color or "#6B7280"
        group = "income" if txn_type == "credit" else "expenses"

        comp_key = (cat_key, group)
        if comp_key not in cat_trend_map:
            cat_trend_map[comp_key] = {
                "label": label,
                "color": color,
                "total": 0.0,
                "periods": {},
            }
        cat_trend_map[comp_key]["total"] += amount
        cat_trend_map[comp_key]["periods"][period_label] = (
            cat_trend_map[comp_key]["periods"].get(period_label, 0.0) + amount
        )

    # Add the forecast rows read above to the composition and the category
    # trend. Composition covers whole months, so it keeps every row of that
    # read, including the ones before the summary's own start.
    cat_cache: dict[str, dict] = {}
    for entry in forecast_entries:
        period_label = _format_date_label(entry.date, interval, rule)
        if entry.parts:
            tx_amount = entry.amount * entry.fraction
            parts = [
                (part_category_id, part_category, tx_amount * float(ratio))
                for part_category_id, part_category, ratio in entry.parts
            ]
            # A part carries its own category, loaded with the row.
            lookup_category = False
        else:
            parts = [(entry.category_id, None, entry.amount * entry.fraction)]
            lookup_category = True
        for part_category_id, part_category, forecast_amount in parts:
            cat_id_str = str(part_category_id) if part_category_id else "uncategorized"
            if cat_id_str != "uncategorized" and cat_id_str not in cat_cache:
                if lookup_category:
                    cat_row = await session.execute(
                        select(Category.name, Category.color)
                        .where(Category.id == part_category_id)
                    )
                    row = cat_row.one_or_none()
                    cat_cache[cat_id_str] = {
                        "label": row[0] if row else "Uncategorized",
                        "color": row[1] if row else "#6B7280",
                    }
                else:
                    cat_cache[cat_id_str] = {
                        "label": part_category.name if part_category else "Uncategorized",
                        "color": part_category.color if part_category else "#6B7280",
                    }
            info = cat_cache.get(cat_id_str, {"label": "Uncategorized", "color": "#6B7280"})

            comp_key = (cat_id_str, entry.group)
            if comp_key not in cat_trend_map:
                cat_trend_map[comp_key] = {
                    "label": info["label"],
                    "color": info["color"],
                    "total": 0.0,
                    "periods": {},
                }
            cat_trend_map[comp_key]["total"] += forecast_amount
            cat_trend_map[comp_key]["periods"][period_label] = (
                cat_trend_map[comp_key]["periods"].get(period_label, 0.0)
                + forecast_amount
            )

    # Drop the categories with nothing left once every layer is in. A
    # composition slice reads the same total the sparkline shows, so the
    # donut and the trend cannot disagree.
    for map_key, entry in list(cat_trend_map.items()):
        if entry["total"] <= 0:
            cat_trend_map.pop(map_key)
            continue
        comp_map[map_key] = {
            "label": entry["label"],
            "color": entry["color"],
            "value": entry["total"],
        }

    # Build final composition list from map
    composition: list[ReportCompositionItem] = []
    for (cat_key, group), info in comp_map.items():
        if info["value"] <= 0:
            continue
        composition.append(ReportCompositionItem(
            key=cat_key,
            label=info["label"],
            value=round(info["value"], 2),
            color=info["color"],
            group=group,
        ))

    # Build period labels from the same points used by the trend
    period_labels = [_format_date_label(p, interval, rule) for p in points]

    # Top 6 + Other per group
    category_trend: list[CategoryTrendItem] = []
    for group in ("expenses", "income"):
        group_items = [
            (k, v) for (k, g), v in cat_trend_map.items() if g == group
        ]
        group_items.sort(key=lambda x: x[1]["total"], reverse=True)
        top = group_items[:CATEGORY_TREND_TOP_N]
        rest = group_items[CATEGORY_TREND_TOP_N:]

        for cat_key, info in top:
            series = [
                ReportDataPoint(
                    date=pl,
                    value=round(info["periods"].get(pl, 0.0), 2),
                    breakdowns={},
                )
                for pl in period_labels
            ]
            category_trend.append(CategoryTrendItem(
                key=cat_key,
                label=info["label"],
                color=info["color"],
                total=round(info["total"], 2),
                group=group,
                series=series,
            ))

        if rest:
            other_total = sum(v["total"] for _, v in rest)
            other_periods: dict[str, float] = {}
            for _, v in rest:
                for pl, amt in v["periods"].items():
                    other_periods[pl] = other_periods.get(pl, 0.0) + amt
            series = [
                ReportDataPoint(
                    date=pl,
                    value=round(other_periods.get(pl, 0.0), 2),
                    breakdowns={},
                )
                for pl in period_labels
            ]
            category_trend.append(CategoryTrendItem(
                key="other",
                label="Other",
                color="#6B7280",
                total=round(other_total, 2),
                group=group,
                series=series,
            ))

    # Populate each trend point's composition from the per-period category data,
    # so the frontend can show a per-period donut when a bar is clicked.
    for dp in trend:
        for (cat_key, group), info in cat_trend_map.items():
            v = info["periods"].get(dp.date, 0.0)
            if v > 0:
                dp.composition.append(ReportCompositionItem(
                    key=cat_key,
                    label=info["label"],
                    value=round(v, 2),
                    color=info["color"],
                    group=group,
                ))

    return ReportResponse(
        summary=summary, trend=trend, meta=meta,
        composition=composition, category_trend=category_trend,
    )


def _add_months(d: date, months: int) -> date:
    """Advance a date by N months, clamping the day to the target month's length."""
    new_month = d.month + months
    new_year = d.year + (new_month - 1) // 12
    new_month = ((new_month - 1) % 12) + 1
    last_day = calendar.monthrange(new_year, new_month)[1]
    new_day = min(d.day, last_day)
    return date(new_year, new_month, new_day)


_BASELINE_MAX_LOOKBACK_MONTHS = 12
_PAST_HISTORY_MONTHS = 1


async def _get_baseline_projection(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    today: date,
    end: date,
    primary_currency: str,
    to_primary,
    account_ids: Optional[list[uuid.UUID]] = None,
    accounting_mode: str = "cash",
    viewer: Optional[ViewerCurrency] = None,
) -> tuple[list[dict], int]:
    """Estimate future flows by averaging the user's recent transaction history.

    Replaces deterministic recurring projections when baseline mode is on:
    sums all non-ignored, P&L-counting transactions inside the look-back
    window, splits into mean daily inflow and outflow, then emits one
    synthetic flow per day from today+1 to end.

    The look-back window is **adaptive**: capped at
    ``_BASELINE_MAX_LOOKBACK_MONTHS`` (12) but shrunk to the user's earliest
    qualifying transaction date when they have less history. This means a
    user with 4 months of activity gets a 4-month average; a user with
    3 years gets a 12-month average. More history → more stable estimate;
    less history → still works, just noisier.

    Symmetric for income and expense — fixes the "no recurring salary set
    up, chart looks catastrophic" case as well as the "no recurring expenses
    set up, chart looks rosy" case.

    Returns ``(projections, lookback_days)`` so the caller can surface the
    actual window used in the response (zero when there's no history).
    """
    acct_filter = [Transaction.account_id.in_(account_ids)] if account_ids is not None else []
    # Cash-flow timing ignores invoice attribution, unlike general reporting.
    movement_date = Transaction.effective_date if accounting_mode == "accrual" else Transaction.date
    report_date = func.coalesce(Transaction.reporting_date_override, movement_date)
    cap_start = _add_months(today, -_BASELINE_MAX_LOOKBACK_MONTHS)
    earliest_result = await session.execute(
        with_category_lines(select(func.min(report_date)).select_from(Transaction))
        .join(Account, Transaction.account_id == Account.id)
        .where(
            Transaction.workspace_id == workspace_id,
            Account.is_closed == False,
            report_date <= today,
            Transaction.source != "opening_balance",
            Transaction.status == "posted",
            counts_as_pnl(line_category_id()),
            *acct_filter,
        )
    )
    earliest_date = earliest_result.scalar_one_or_none()
    if earliest_date is None:
        return [], 0
    window_start = max(earliest_date, cap_start)

    rows = await session.execute(
        with_category_lines(
            select(
                Transaction.type,
                line_amount(),
                line_amount_primary(viewer),
                Transaction.currency,
            ).select_from(Transaction)
        )
        .join(Account, Transaction.account_id == Account.id)
        .where(
            Transaction.workspace_id == workspace_id,
            Account.is_closed == False,
            report_date >= window_start,
            report_date <= today,
            Transaction.source != "opening_balance",
            Transaction.status == "posted",
            counts_as_pnl(line_category_id()),
            *acct_filter,
        )
    )
    total_inflow_primary = 0.0
    total_outflow_primary = 0.0
    for tx_type, amt, amt_primary, ccy in rows.all():
        if amt_primary is not None:
            amount = float(amt_primary)
        else:
            amount = await to_primary(Decimal(str(amt or 0)), ccy)
        if amount == 0:
            continue
        if tx_type == "credit":
            total_inflow_primary += abs(amount)
        else:
            total_outflow_primary += abs(amount)

    lookback_days = max((today - window_start).days, 1)
    daily_inflow = total_inflow_primary / lookback_days
    daily_outflow = total_outflow_primary / lookback_days

    projections: list[dict] = []
    if daily_inflow == 0 and daily_outflow == 0:
        return projections, lookback_days

    cursor = today + timedelta(days=1)
    while cursor <= end:
        if daily_inflow > 0:
            projections.append({
                "date": cursor,
                "amount": daily_inflow,
                "currency": primary_currency,
                "type": "credit",
                "category_id": None,
            })
        if daily_outflow > 0:
            projections.append({
                "date": cursor,
                "amount": daily_outflow,
                "currency": primary_currency,
                "type": "debit",
                "category_id": None,
            })
        cursor = cursor + timedelta(days=1)
    return projections, lookback_days


class InvalidCashFlowTimingChange(ValueError):
    pass


def _cash_flow_timing_scenario(
    timing: CashFlowTimingChange,
    today: date,
    end: date,
    projected_today: float,
    daily_balance: dict[date, float],
    balance_flows: dict[date, dict[str, float]],
) -> CashFlowScenarioResult:
    if not (today < timing.from_date <= end and today < timing.to_date <= end):
        raise InvalidCashFlowTimingChange("cash_flow_scenario_dates_outside_forecast")
    if timing.from_date == timing.to_date or timing.amount == 0:
        raise InvalidCashFlowTimingChange("cash_flow_scenario_requires_change")

    direction = "inflow" if timing.amount > 0 else "outflow"
    available = Decimal(str(round(balance_flows.get(timing.from_date, {}).get(direction, 0), 2)))
    if abs(timing.amount) > available:
        raise InvalidCashFlowTimingChange("cash_flow_scenario_exceeds_scheduled_amount")

    lowest = Decimal(str(round(projected_today, 2)))
    lowest_date = today
    runway_date = today if lowest < 0 else None
    for day in sorted(d for d in daily_balance if today < d <= end):
        balance = Decimal(str(round(daily_balance[day], 2)))
        if timing.from_date <= day:
            balance -= timing.amount
        if timing.to_date <= day:
            balance += timing.amount
        if balance < lowest:
            lowest, lowest_date = balance, day
        if runway_date is None and balance < 0:
            runway_date = day
    return CashFlowScenarioResult(
        runway_date=runway_date, lowest_balance=lowest, lowest_balance_date=lowest_date,
    )


async def get_cash_flow_report(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    months: int = 6,
    interval: str = "daily",
    currency: str = "USD",
    baseline: bool = False,
    account_ids: Optional[list[uuid.UUID]] = None,
    timing_change: CashFlowTimingChange | None = None,
) -> ReportResponse:
    """Cash flow chart with a short past window plus a forward projection.

    Past window (from the 1st of the month ``_PAST_HISTORY_MONTHS`` months
    back, to today) shows actual booked transactions so the user has a visible
    "this is real" anchor next to the forecast. Forward window walks from
    today to the last day of the month ``months`` months ahead,
    applying either deterministic recurring projections (default) or a
    historical-mean baseline (when ``baseline=True``) — see
    ``_get_baseline_projection`` for the latter.

    Respects the global ``credit_card_accounting_mode`` setting. A manual
    ``reporting_date_override`` wins in either mode; otherwise cash uses the
    provider date and accrual uses the credit-card effective date. Pending rows
    retain their manually selected bill date for forecast timing. Posted balance
    reconstruction keeps the mode's original movement date, not the override.
    """
    from app.services.dashboard_service import _balance_at, _get_recurring_projections
    from app.services.fx_rate_service import get_rate

    acct_filter = [Transaction.account_id.in_(account_ids)] if account_ids is not None else []
    today = app_today()
    # Whole months on both edges, so the first and last monthly bars aren't
    # partial. Monthly bars are financial months; the daily and weekly series
    # stay on the calendar (ADR 0105).
    rule = (
        await financial_month.load_rule(session, workspace_id)
        if interval == "monthly" else financial_month.DEFAULT_RULE
    )
    current_key = financial_month.month_of(rule, today).key
    chart_start = financial_month.span_of_key(
        rule, financial_month.shift_key(current_key, -_PAST_HISTORY_MONTHS)
    ).start
    end = financial_month.span_of_key(
        rule, financial_month.shift_key(current_key, months)
    ).end

    user = await session.get(User, user_id)
    primary_currency = user.primary_currency if user else get_settings().default_currency

    accounting_mode = await get_credit_card_accounting_mode(session)
    accrual = accounting_mode == "accrual"

    # "Saldo Atual" shown in the hero card. The walk is anchored at this
    # value (not at balance-at-chart_start) so opening-balance transactions
    # inside the past-history window can't introduce drift.
    current_balance = await _balance_at(
        session, workspace_id, today, primary_currency_hint=primary_currency,
        account_ids=account_ids,
    )

    rate_cache: dict[str, Decimal] = {primary_currency: Decimal("1")}

    async def _to_primary(amount: Decimal, ccy: str) -> float:
        if ccy == primary_currency:
            return float(amount)
        rate = rate_cache.get(ccy)
        if rate is None:
            rate = await get_rate(session, ccy, primary_currency)
            rate_cache[ccy] = rate
        return float((amount * rate).quantize(Decimal("0.01")))

    # Another member's rows are stamped in their display currency (ADR 0032).
    viewer = await viewer_currency(session, primary_currency)

    async def _row_primary(tx: Transaction) -> float:
        stamped = await viewer.convert(
            session, tx.user_id, tx.amount_primary, tx.date,
            currency=tx.currency, amount=tx.amount,
        )
        if stamped is not None:
            return abs(float(stamped))
        return await _to_primary(Decimal(str(abs(tx.amount))), tx.currency)

    flows: dict[date, dict[str, float]] = {}
    balance_flows: dict[date, dict[str, float]] = {}

    def _add_flow(d: date, amount: float, is_credit: bool) -> None:
        bucket = flows.setdefault(d, {"inflow": 0.0, "outflow": 0.0})
        if is_credit:
            bucket["inflow"] += amount
        else:
            bucket["outflow"] += amount

    def _add_balance_flow(d: date, amount: float, is_credit: bool) -> None:
        bucket = balance_flows.setdefault(d, {"inflow": 0.0, "outflow": 0.0})
        if is_credit:
            bucket["inflow"] += amount
        else:
            bucket["outflow"] += amount

    balance_date_col = Transaction.effective_date if accrual else Transaction.date
    # Posted invoice attribution does not change cash-flow movement timing.
    flow_date_col = func.coalesce(Transaction.reporting_date_override, balance_date_col)

    # Reporting buckets follow the user override. Balance reconstruction
    # follows the original movement date to avoid applying a posted row twice.
    def _posted_lines(*conditions):
        return session.execute(
            with_category_lines(
                select(
                    flow_date_col,
                    balance_date_col,
                    Transaction.type,
                    line_amount(),
                    line_amount_primary(viewer),
                    Transaction.currency,
                    _held_by_provider_balance_expr().label("held"),
                ).select_from(Transaction)
            )
            .join(Account, Transaction.account_id == Account.id)
            .where(
                Transaction.workspace_id == workspace_id,
                Account.is_closed == False,
                Transaction.source != "opening_balance",
                Transaction.status == "posted",
                counts_as_pnl(line_category_id()),
                *acct_filter,
                *conditions,
            )
        )

    async def _line_primary(amt, amt_primary, ccy) -> float:
        if amt_primary is not None:
            return abs(float(amt_primary))
        return abs(await _to_primary(Decimal(str(amt or 0)), ccy))

    posted_result = await _posted_lines(
        or_(
            and_(flow_date_col >= chart_start, flow_date_col <= end),
            and_(balance_date_col > chart_start, balance_date_col <= end),
        ),
    )
    # A card's provider balance already holds its future installments. Cash
    # flow shows when money leaves, so each one the walk applies on its date
    # is taken out of the starting balance at the amount the walk applies
    # (``held_applied``), and the ones the walk dates past the chart are taken
    # out below; the debt is not counted from today and again on each date.
    held_applied = 0.0
    for report_date, balance_date, tx_type, amt, amt_primary, ccy, held in posted_result.all():
        amount_primary = await _line_primary(amt, amt_primary, ccy)
        if amount_primary == 0:
            continue
        if chart_start <= report_date <= end:
            _add_flow(report_date, amount_primary, tx_type == "credit")
        if chart_start < balance_date <= end:
            _add_balance_flow(balance_date, amount_primary, tx_type == "credit")
            if held and balance_date > today:
                held_applied += amount_primary if tx_type == "credit" else -amount_primary

    # 2. Pending rows are forecast rows. They never enter the past/actual
    # section, including pending credit-card purchases in accrual mode.
    # A manual bill date retains its existing forecast timing in either mode;
    # reporting overrides only move attribution, not the projected movement.
    # Pending rows whose forecast date is already past still belong to the
    # payable position today, so carry them into the forward projected walk
    # instead of silently dropping them.
    forecast_balance_date_col = case(
        (
            Transaction.status == "pending",
            func.coalesce(Transaction.effective_bill_date, balance_date_col),
        ),
        else_=balance_date_col,
    )
    forecast_report_date_col = func.coalesce(
        Transaction.reporting_date_override, forecast_balance_date_col,
    )
    pending_current_delta = 0.0
    pending_by_id: dict[uuid.UUID, Transaction] = {}
    for range_date_col in (forecast_report_date_col, forecast_balance_date_col):
        rows = await _get_forecast_transactions(
            session, workspace_id, date.min, end + timedelta(days=1), account_ids,
            range_date_col=range_date_col,
        )
        pending_by_id.update((tx.id, tx) for tx in rows)
    pending_forecast = list(pending_by_id.values())
    for tx in pending_forecast:
        pnl_ratio = user_pnl_ratio(tx)
        if tx.status != "pending" or not pnl_ratio:
            continue
        balance_date = tx.effective_bill_date or (tx.effective_date if accrual else tx.date)
        report_date = tx.reporting_date_override or balance_date
        amount_primary = await _row_primary(tx) * float(pnl_ratio)
        if not amount_primary:
            continue
        if today < report_date <= end:
            _add_flow(report_date, amount_primary, tx.type == "credit")
        if balance_date <= today:
            # Connected providers may already include pending rows.
            if not (tx.account and tx.account.connection_id):
                pending_current_delta += (
                    amount_primary if tx.type == "credit" else -amount_primary
                )
        elif balance_date <= end:
            _add_balance_flow(balance_date, amount_primary, tx.type == "credit")
            if _held_by_provider_balance(tx):
                held_applied += amount_primary if tx.type == "credit" else -amount_primary

    # In accrual mode, a posted card purchase made today is already part of a
    # manual card's liability, while its cash impact belongs on the future bill
    # date. Move that posted amount back into the projected starting position
    # before the booked future flow is applied. Pending rows intentionally do
    # not use this adjustment: their posted-only current balance has excluded
    # them and the generic pending handling above is sufficient.
    if accrual:
        for tx in pending_forecast:
            pnl_ratio = user_pnl_ratio(tx)
            if tx.status != "posted" or not pnl_ratio:
                continue
            if not tx.account or tx.account.type != "credit_card" or tx.date > today:
                continue
            balance_date = tx.effective_date
            if balance_date <= today or balance_date > end:
                continue
            # Only the part the booked flow above counts is moved back.
            amount_primary = await _row_primary(tx) * float(pnl_ratio)
            if tx.type == "debit":
                current_balance += amount_primary
            else:
                current_balance -= amount_primary

    # The held rows the walk dates past the chart leave the start too, valued
    # exactly as the walk would value them were the chart longer: the same
    # counted lines, stamps and fallback rate. A row in a category treated as
    # a transfer never leaves on its date, so it stays in the start, and a
    # shorter chart moves no money between the start and the walk.
    held_out = held_applied
    for _, _, tx_type, amt, amt_primary, ccy, held in (
        await _posted_lines(_held_by_provider_balance_expr(), balance_date_col > end)
    ).all():
        amount_primary = await _line_primary(amt, amt_primary, ccy)
        held_out += amount_primary if tx_type == "credit" else -amount_primary
    for tx in await _get_forecast_transactions(
        session, workspace_id, end + timedelta(days=1), date.max, account_ids,
        range_date_col=forecast_balance_date_col,
        where=(Transaction.status == "pending", _held_by_provider_balance_expr()),
    ):
        pnl_ratio = user_pnl_ratio(tx)
        if not pnl_ratio:
            continue
        amount_primary = await _row_primary(tx) * float(pnl_ratio)
        held_out += amount_primary if tx.type == "credit" else -amount_primary
    # Cents, as the balance shows: a float residual of a debt the installments
    # cancel must not start the runway below zero.
    current_balance = round(current_balance - held_out, 2)

    # 3. Forward projection. Default: deterministic recurring rules.
    #    Baseline mode: replace them with a historical-mean estimate so the
    #    chart reflects the user's actual recent lifestyle, not just what
    #    they've explicitly marked as recurring.
    cat_totals: dict[tuple[str, str], dict] = {}
    cat_cache: dict[str, dict] = {}
    baseline_lookback_days = 0

    if baseline:
        projections, baseline_lookback_days = await _get_baseline_projection(
            session, workspace_id, today, end, primary_currency, _to_primary, account_ids,
            accounting_mode, viewer,
        )
    else:
        projections = await _get_recurring_projections(
            session, workspace_id, today + timedelta(days=1), end + timedelta(days=1),
            account_ids,
        )

    for proj in projections:
        d = proj["date"]
        if d <= today or d > end:
            continue
        amount_primary = await _to_primary(
            Decimal(str(proj["amount"])), proj["currency"]
        )
        if amount_primary == 0:
            continue
        _add_flow(d, amount_primary, proj["type"] == "credit")
        _add_balance_flow(d, amount_primary, proj["type"] == "credit")

        cat_id = proj["category_id"]
        if cat_id:
            cat_id_str = str(cat_id)
        else:
            cat_id_str = "baseline" if baseline else "uncategorized"
        group = "income" if proj["type"] == "credit" else "expenses"
        if cat_id and cat_id_str not in cat_cache:
            cat_row = await session.execute(
                select(Category.name, Category.color).where(Category.id == cat_id)
            )
            row = cat_row.one_or_none()
            cat_cache[cat_id_str] = {
                "label": row[0] if row else "Uncategorized",
                "color": row[1] if row else "#6B7280",
            }
        elif cat_id_str == "baseline" and cat_id_str not in cat_cache:
            # Frontend translates via reports.baseline; label is the fallback.
            cat_cache[cat_id_str] = {"label": "Baseline", "color": "#94A3B8"}
        info = cat_cache.get(cat_id_str, {"label": "Uncategorized", "color": "#6B7280"})
        key = (cat_id_str, group)
        if key not in cat_totals:
            cat_totals[key] = {"label": info["label"], "color": info["color"], "value": 0.0}
        cat_totals[key]["value"] += amount_primary

    # 3b. Invoices still owed, on the day they were promised for. An
    #     invoice is a claim rather than a movement, which is why it never
    #     reached this chart before: until matching could say that an open
    #     invoice and a pending bank credit were the same money, adding
    #     both would have inflated every projection in the product.
    #
    #     Only the unallocated balance is carried, so a claim and the
    #     payment that settles it never both appear. Skipped when the
    #     chart is narrowed to particular accounts: a claim has no account
    #     until somebody pays it.
    # `is None`, not falsy: a collection holding only wallets narrows
    # the report to an empty set of bank accounts, and an empty list
    # means filtered to nothing rather than not filtered at all.
    if account_ids is None:
        for claim in await invoice_forecast_service.claims_in_range(
            session, workspace_id, today + timedelta(days=1), end + timedelta(days=1)
        ):
            claim_primary = await _to_primary(claim.amount, claim.currency)
            if claim_primary == 0:
                continue
            _add_flow(claim.due_date, abs(claim_primary), claim.direction == "receivable")
            _add_balance_flow(
                claim.due_date, abs(claim_primary), claim.direction == "receivable"
            )

    # 4. Walk day-by-day. The actual section is anchored at today's
    # authoritative balance. The forward projected section starts from that
    # balance plus pending payables already dated today or earlier.
    #    balance (``current_balance`` from ``_balance_at``) rather than at
    #    ``chart_starting_balance``: opening-balance transactions are excluded
    #    from the past-actuals query, so a forward walk seeded from
    #    ``chart_starting_balance`` would drift if any opening balance falls
    #    inside the past-history window. Anchoring at today eliminates that
    #    class of bug and keeps the past trend visually correct.
    daily_balance: dict[date, float] = {today: current_balance}
    daily_inflow: dict[date, float] = {}
    daily_outflow: dict[date, float] = {}

    # Today's own inflow/outflow bucket (for tooltip), but the balance at
    # end-of-today is already current_balance regardless of today's flows
    # (they're folded into the authoritative number from _balance_at).
    today_bucket = flows.get(today, {"inflow": 0.0, "outflow": 0.0})
    daily_inflow[today] = today_bucket["inflow"]
    daily_outflow[today] = today_bucket["outflow"]

    # Backward walk: balance(d-1) = balance(d) - net_flow(d).
    running = current_balance
    cursor_d = today
    while cursor_d > chart_start:
        bucket = balance_flows.get(cursor_d, {"inflow": 0.0, "outflow": 0.0})
        running -= bucket["inflow"] - bucket["outflow"]
        cursor_d = cursor_d - timedelta(days=1)
        daily_balance[cursor_d] = running
        prev_bucket = flows.get(cursor_d, {"inflow": 0.0, "outflow": 0.0})
        daily_inflow[cursor_d] = prev_bucket["inflow"]
        daily_outflow[cursor_d] = prev_bucket["outflow"]

    # Forward walk: balance(d+1) = balance(d) + net_flow(d+1). Pending rows
    # already due are part of the projected starting position, not a second
    # dated flow in the future.
    #
    # The walk also tracks the runway: the first day the projected balance
    # drops below zero, and the lowest point of the horizon. Both are taken
    # from the daily walk so a dip inside a week or month still counts when
    # the chart is aggregated to a coarser interval.
    projected_today = current_balance + pending_current_delta
    running = projected_today
    lowest_balance, lowest_balance_date = running, today
    runway_date: date | None = today if running < 0 else None
    cursor_d = today
    while cursor_d < end:
        cursor_d = cursor_d + timedelta(days=1)
        balance_bucket = balance_flows.get(cursor_d, {"inflow": 0.0, "outflow": 0.0})
        running += balance_bucket["inflow"] - balance_bucket["outflow"]
        daily_balance[cursor_d] = running
        report_bucket = flows.get(cursor_d, {"inflow": 0.0, "outflow": 0.0})
        daily_inflow[cursor_d] = report_bucket["inflow"]
        daily_outflow[cursor_d] = report_bucket["outflow"]
        if running < lowest_balance:
            lowest_balance, lowest_balance_date = running, cursor_d
        if runway_date is None and running < 0:
            runway_date = cursor_d

    scenario = (
        _cash_flow_timing_scenario(
            timing_change, today, end, projected_today, daily_balance, balance_flows,
        )
        if timing_change is not None else None
    )

    # 5. Aggregate to interval.
    points = _date_points(chart_start, end, interval, rule)
    trend: list[ReportDataPoint] = []

    if interval == "daily":
        for p in points:
            bal = daily_balance.get(p, running)
            inf = daily_inflow.get(p, 0.0)
            outf = daily_outflow.get(p, 0.0)
            trend.append(ReportDataPoint(
                date=_format_date_label(p, "daily"),
                value=round(bal, 2),
                breakdowns={"inflow": round(inf, 2), "outflow": round(outf, 2)},
            ))
    else:
        groups: dict[str, dict] = {}
        cur = chart_start
        while cur <= end:
            label = _format_date_label(cur, interval, rule)
            g = groups.setdefault(
                label,
                {"balance": daily_balance.get(cur, running), "last_d": cur,
                 "inflow": 0.0, "outflow": 0.0},
            )
            if cur >= g["last_d"]:
                g["balance"] = daily_balance.get(cur, running)
                g["last_d"] = cur
            g["inflow"] += daily_inflow.get(cur, 0.0)
            g["outflow"] += daily_outflow.get(cur, 0.0)
            cur = cur + timedelta(days=1)

        seen: set[str] = set()
        for p in points:
            label = _format_date_label(p, interval, rule)
            if label in seen:
                continue
            seen.add(label)
            g = groups.get(label)
            if g is None:
                continue
            trend.append(ReportDataPoint(
                date=label,
                value=round(g["balance"], 2),
                breakdowns={
                    "inflow": round(g["inflow"], 2),
                    "outflow": round(g["outflow"], 2),
                },
            ))

    # 6. Summary. "Projected income/expenses" sums only the forward portion,
    #    not the past actuals that the chart now also includes.
    ending_balance = trend[-1].value if trend else round(current_balance, 2)
    forward_inflow = 0.0
    forward_outflow = 0.0
    for d, bucket in flows.items():
        if today < d <= end:
            forward_inflow += bucket["inflow"]
            forward_outflow += bucket["outflow"]
    total_inflow = round(forward_inflow, 2)
    total_outflow = round(forward_outflow, 2)
    change_amount = round(ending_balance - current_balance, 2)
    change_percent = (
        (change_amount / abs(current_balance) * 100) if current_balance != 0 else None
    )

    summary = ReportSummary(
        primary_value=ending_balance,
        change_amount=change_amount,
        change_percent=round(change_percent, 2) if change_percent is not None else None,
        breakdowns=[
            ReportBreakdown(
                key="startingBalance", label="Starting Balance",
                value=round(current_balance, 2), color="#6366F1",
            ),
            ReportBreakdown(
                key="projectedIncome", label="Projected Income",
                value=total_inflow, color="#10B981",
            ),
            ReportBreakdown(
                key="projectedExpenses", label="Projected Expenses",
                value=total_outflow, color="#F43F5E",
            ),
            ReportBreakdown(
                key="endingBalance", label="Ending Balance",
                value=ending_balance, color="#8B5CF6",
            ),
        ],
    )

    meta = ReportMeta(
        type="cash_flow",
        series_keys=["balance"],
        currency=primary_currency,
        interval=interval,
        forecast_start_date=_format_date_label(today, interval, rule),
        baseline_active=baseline,
        baseline_lookback_days=baseline_lookback_days if baseline else None,
        scenario=scenario,
        runway_date=runway_date.isoformat() if runway_date else None,
        lowest_balance=round(lowest_balance, 2),
        lowest_balance_date=lowest_balance_date.isoformat(),
        held_installments=round(-held_out, 2) if held_out < 0 else None,
    )

    composition: list[ReportCompositionItem] = []
    for (cat_key, group), info in cat_totals.items():
        if info["value"] <= 0:
            continue
        composition.append(ReportCompositionItem(
            key=cat_key,
            label=info["label"],
            value=round(info["value"], 2),
            color=info["color"],
            group=group,
        ))

    return ReportResponse(
        summary=summary, trend=trend, meta=meta,
        composition=composition, category_trend=[],
    )
