import calendar
import math
import re
import statistics
import unicodedata
import uuid
from datetime import date, timedelta
from decimal import Decimal
from typing import Optional

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.core.config import get_settings
from app.models.transaction import Transaction
from app.models.workspace import Workspace
from app.schemas.forecast import (
    CadenceEnum,
    DetectedRecurringItem,
    FlowDirectionEnum,
    RecurringDetectionResponse,
    SubscriptionStatusEnum,
)
from app.services._query_filters import (
    counts_as_pnl,
    counts_in_rollup,
    line_amount,
    line_category_id,
    with_category_lines,
)
from app.services.fx_rate_service import convert_or_none

# Common subscription & utility indicators
SUBSCRIPTION_KEYWORDS = {
    "netflix", "spotify", "apple", "google", "prime", "amazon prime", "hulu",
    "disney", "youtube", "patreon", "github", "openai", "chatgpt", "midjourney",
    "claude", "anthropic", "adobe", "figma", "notion", "slack", "zoom", "dropbox",
    "aws", "digitalocean", "heroku", "vercel", "cloudflare", "hosting", "domain",
    "gym", "fitness", "crossfit", "planet fitness", "equinox",
    "internet", "broadband", "verizon", "att", "tmobile", "comcast", "xfinity",
    "electric", "water", "utility", "insurance", "geico", "state farm", "progressive",
    "rent", "lease", "mortgage", "subscription", "membership", "sub", "recurring"
}

NOISE_PREFIX_REGEX = re.compile(
    r"^(pos\s+debit|pos\s+purchase|ach\s+debit|ach\s+credit|debit\s+card\s+purchase|"
    r"direct\s+debit|recurring\s+payment|pre-authorized\s+payment|card\s+purchase|"
    r"purchase\s+authorized\s+on\s+\d{2}/\d{2}|payment\s+to|transfer\s+to|sq\s*\*|tst\s*\*|"
    r"sp\s*\*|amzn\s+mktp(\s+[a-z]{2})?\s*\*?|paypal\s*\*|intl\s+pos)\s*",
    re.IGNORECASE,
)


# Fewest charges that make a cadence believable. Two charges a week apart are
# as likely to be two unrelated purchases as a weekly bill, while a yearly
# bill can only show up twice in any sensible lookback.
MIN_OCCURRENCES_BY_CADENCE = {
    CadenceEnum.WEEKLY: 4,
    CadenceEnum.BI_WEEKLY: 3,
    CadenceEnum.MONTHLY: 3,
    CadenceEnum.QUARTERLY: 2,
    CadenceEnum.SEMI_ANNUAL: 2,
    CadenceEnum.ANNUAL: 2,
}


# Stricter thresholds for patterns Securo turns into recurring records on its
# own when transactions land (ADR 0077). A wrong record costs the person a
# deletion, so a pattern has to be plain: a recognised cadence, enough
# charges, amounts that barely move, and a charge recent enough to still be
# running. The suggestions on the forecast keep the looser thresholds above.
AUTO_CREATE_CADENCES = frozenset(
    {
        CadenceEnum.WEEKLY,
        CadenceEnum.MONTHLY,
        CadenceEnum.QUARTERLY,
        CadenceEnum.SEMI_ANNUAL,
        CadenceEnum.ANNUAL,
    }
)
AUTO_CREATE_MIN_OCCURRENCES = {
    CadenceEnum.WEEKLY: 5,
    CadenceEnum.MONTHLY: 3,
    CadenceEnum.QUARTERLY: 3,
    CadenceEnum.SEMI_ANNUAL: 2,
    CadenceEnum.ANNUAL: 2,
}
# Every charge within this fraction of the median: a fixed rent or a
# subscription sits at 0, a utility bill moves a little, a supermarket's
# purchases move a lot.
AUTO_CREATE_AMOUNT_BAND = Decimal("0.20")
# Two charges closer than this fraction of the cadence are two purchases, not
# one bill (similar but distinct purchases at the same place).
AUTO_CREATE_MIN_GAP_FRACTION = 0.5
# The last charge no older than this many cadences: older, it may have stopped.
AUTO_CREATE_MAX_CADENCES_SINCE_LAST = 1.5
# History read for the cadences two charges can show (semiannual, annual): the
# last one up to 1.5 cadences ago and the one before it a cadence earlier
# (up to 385 days for a yearly bill), which a single year never holds.
AUTO_CREATE_LONG_CADENCES = frozenset({CadenceEnum.SEMI_ANNUAL, CadenceEnum.ANNUAL})
AUTO_CREATE_LONG_LOOKBACK_DAYS = 940


def within_amount_band(amounts: list[Decimal], band: Decimal = AUTO_CREATE_AMOUNT_BAND) -> bool:
    """Every amount within `band` of the median, as a fraction of it."""
    if not amounts:
        return False
    ordered = sorted(amounts)
    middle = len(ordered) // 2
    median = ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2
    if median <= 0:
        return False
    return all(abs(amount - median) <= band * median for amount in amounts)


def meets_auto_create_thresholds(
    cadence: CadenceEnum,
    expected_interval: float,
    dates: list[date],
    amounts: list[Decimal],
    today: date,
    *,
    still_running: bool = True,
) -> bool:
    """Whether a pattern is plain enough to become a recurring record unasked.

    ``still_running=False`` drops the recency check only: an existing record
    whose charges stopped a while ago is still the pattern it was made from."""
    if cadence not in AUTO_CREATE_CADENCES:
        return False
    if len(dates) < AUTO_CREATE_MIN_OCCURRENCES[cadence]:
        return False
    gaps = [(dates[i] - dates[i - 1]).days for i in range(1, len(dates))]
    if any(gap < expected_interval * AUTO_CREATE_MIN_GAP_FRACTION for gap in gaps):
        return False
    if still_running and (today - dates[-1]).days > expected_interval * AUTO_CREATE_MAX_CADENCES_SINCE_LAST:
        return False
    return within_amount_band(amounts)


DATE_AND_ID_CLEANUP_REGEX = re.compile(r"(\b\d{2}/\d{2}\b|\b\d{4}-\d{2}-\d{2}\b|#\s*\w+|\b\d{4,}\b|\*+)", re.IGNORECASE)
# Trailing city/state/country abbreviations like 'CA', 'NY', 'CA USA'
TRAILING_PLACE_REGEX = re.compile(r"\s+[A-Z]{2}(\s+[A-Z]{2,3})?$")


def normalize_merchant_name(raw_name: Optional[str]) -> str:
    """Normalize a raw transaction description or payee into a canonical merchant key."""
    if not raw_name:
        return "Unknown"

    cleaned = NOISE_PREFIX_REGEX.sub("", raw_name.strip())
    # A space, not nothing: "EBN*SPOTIFY" must keep "spotify" as a word for the
    # whole-word match against a manual rule named "Spotify".
    spaced = DATE_AND_ID_CLEANUP_REGEX.sub(" ", cleaned).strip()
    # Decide on the place suffix from the name without those spaces, so the
    # grouping key stays the same for "ACME*US" and "ACMEUS" (no suffix) and
    # for "ACME CA*" and "ACME CA" (suffix dropped).
    if TRAILING_PLACE_REGEX.search(DATE_AND_ID_CLEANUP_REGEX.sub("", cleaned)):
        spaced = TRAILING_PLACE_REGEX.sub("", spaced)
    cleaned = re.sub(r"\s+", " ", spaced).strip()
    return cleaned if len(cleaned) >= 2 else raw_name.strip()


def merchant_key(raw_name: Optional[str]) -> str:
    """Key that groups one merchant's charges: the normalized name, lowercased,
    without spacing and punctuation. Banks print the same merchant with
    different spacing and punctuation ("EBN*SPOTIFY", "EBN   *SPOTIFY",
    "Apple.Com/Bill", "Applecombill"), which would otherwise split it into
    patterns too sparse to detect. Emoji and other symbols stay: "Café ☕" and
    "Café 🍕" are two places someone told apart on purpose."""
    name = normalize_merchant_name(raw_name).lower()
    key = "".join(char for char in name if char.isalnum() or _is_merchant_symbol(char))
    return key or name


def _is_merchant_symbol(char: str) -> bool:
    """Emoji and other symbols, with the skin-tone modifiers that make 👍🏽 and
    👍🏿 two names (Unicode files those as Sk, with the accents a bank may print)."""
    return unicodedata.category(char) == "So" or "\U0001f3fb" <= char <= "\U0001f3ff"


# A pattern has stopped once this many usual gaps pass without a charge.
LAPSE_INTERVALS = 2.2


def calculate_cadence(average_interval: float) -> tuple[CadenceEnum, float]:
    """Classify the interval into a standard financial recurrence cadence."""
    if 5.5 <= average_interval <= 8.5:
        return CadenceEnum.WEEKLY, 7.0
    elif 12.0 <= average_interval <= 17.0:
        return CadenceEnum.BI_WEEKLY, 14.0
    elif 25.0 <= average_interval <= 35.0:
        return CadenceEnum.MONTHLY, 30.4375
    elif 80.0 <= average_interval <= 105.0:
        return CadenceEnum.QUARTERLY, 91.25
    elif 170.0 <= average_interval <= 200.0:
        return CadenceEnum.SEMI_ANNUAL, 182.5
    elif 345.0 <= average_interval <= 385.0:
        return CadenceEnum.ANNUAL, 365.25
    return CadenceEnum.IRREGULAR, average_interval


def is_likely_subscription(merchant_name: str, direction: FlowDirectionEnum) -> bool:
    """Detect if a merchant pattern matches recurring consumer/business subscriptions."""
    if direction != FlowDirectionEnum.OUTFLOW:
        return False
    lower_name = merchant_name.lower()
    return any(keyword in lower_name for keyword in SUBSCRIPTION_KEYWORDS)


def _add_calendar_months(value: date, months: int, anchor_day: int) -> date:
    month_index = value.year * 12 + value.month - 1 + months
    year, zero_based_month = divmod(month_index, 12)
    month = zero_based_month + 1
    day = min(anchor_day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def compute_next_occurrence(
    last_date: date,
    cadence: CadenceEnum,
    avg_interval: float,
    anchor_day: Optional[int] = None,
) -> date:
    """Predict the next expected billing date while preserving its calendar-day anchor."""
    if cadence == CadenceEnum.WEEKLY:
        return last_date + timedelta(days=7)
    elif cadence == CadenceEnum.BI_WEEKLY:
        return last_date + timedelta(days=14)

    calendar_months = {
        CadenceEnum.MONTHLY: 1,
        CadenceEnum.QUARTERLY: 3,
        CadenceEnum.SEMI_ANNUAL: 6,
        CadenceEnum.ANNUAL: 12,
    }
    if cadence in calendar_months:
        return _add_calendar_months(
            last_date,
            calendar_months[cadence],
            anchor_day or last_date.day,
        )

    return last_date + timedelta(days=max(1, int(round(avg_interval))))


def pnl_transaction_amounts(workspace_id: uuid.UUID, *, forecast_participation: bool = False):
    """One reportable amount per transaction, excluding only non-P/L category parts.

    ``forecast_participation`` is the forecast's internal opt-in: it also drops
    accounts flagged out of rollups, through the same category-line helper the
    reports use. The standalone detector keeps the original visible behavior.
    """
    pnl_filter = (
        counts_in_rollup(line_category_id())
        if forecast_participation
        else counts_as_pnl(line_category_id())
    )
    return (
        with_category_lines(
            select(
                Transaction.id.label("transaction_id"),
                func.sum(line_amount()).label("amount"),
            ).select_from(Transaction)
        )
        .where(Transaction.workspace_id == workspace_id, pnl_filter)
        .group_by(Transaction.id)
        .subquery()
    )


async def amount_in_currency(
    session: AsyncSession, tx: Transaction, currency: str, amount: Optional[Decimal] = None
) -> Optional[Decimal]:
    """A transaction's magnitude in ``currency``, or None when no rate exists.

    Converted from the native amount because ``amount_primary`` is in the
    owner's primary currency, which need not be the workspace's, and is NULL
    when no rate was available. Only stored rates are read: history can hold
    many dates, and a provider call for each would stall the request.
    """
    converted, _ = await convert_or_none(
        session,
        abs(Decimal(str(tx.amount))) if amount is None else abs(amount),
        tx.currency,
        currency,
        tx.date,
        allow_fetch=False,
    )
    return converted


async def detect_recurring_patterns(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    min_occurrences: int = 3,
    lookback_days: int = 365,
    reference_date: Optional[date] = None,
    exclude_recurring_ids: Optional[set[uuid.UUID]] = None,
    account_ids: Optional[set[uuid.UUID]] = None,
    auto_create_only: bool = False,
    still_running: bool = True,
    *,
    forecast_participation: bool = False,
) -> RecurringDetectionResponse:
    """Scan workspace transactions and identify recurring bills, subscriptions, and regular inflows.

    Transactions linked to a recurring record in ``exclude_recurring_ids`` are
    skipped, so a caller that already schedules those records does not see
    them detected a second time under a different payee name.

    ``account_ids`` reads only those accounts' transactions. With
    ``auto_create_only`` a pattern must also pass
    ``meets_auto_create_thresholds`` (ADR 0077) on its whole charges, the
    amounts a record made from it repeats, not only their counted parts.
    ``still_running=False`` lifts that check's recency limit, for a caller
    asking whether an existing record still stands rather than making one.
    ``forecast_participation`` is internal to the cash-flow forecast: flagged
    accounts are removed before clustering, averaging, minimum-occurrence and
    merchant-key decisions. The standalone detector keeps the default view.

    Amounts are in the workspace currency. Transactions with no FX rate are
    left out of them and their currency is reported, rather than adding
    foreign amounts 1:1.
    """
    today = reference_date or app_today()
    start_date = today - timedelta(days=lookback_days)
    workspace = await session.get(Workspace, workspace_id)
    base_currency = workspace.default_currency if workspace else get_settings().default_currency
    unconverted_currencies: set[str] = set()

    # Same exclusions the reports use (transfers, ignored rows, settlement
    # debits), plus opening balances: one per account, so accounts created a
    # month apart would otherwise look like a monthly bill.
    reportable = pnl_transaction_amounts(workspace_id, forecast_participation=forecast_participation)
    query = (
        select(Transaction, reportable.c.amount)
        .join(reportable, reportable.c.transaction_id == Transaction.id)
        .where(
            and_(
                Transaction.workspace_id == workspace_id,
                Transaction.source != "opening_balance",
                Transaction.date >= start_date,
                Transaction.date <= today,
                Transaction.status == "posted",
            )
        )
        .order_by(Transaction.date.asc())
    )
    if account_ids is not None:
        query = query.where(Transaction.account_id.in_(account_ids))
    result = await session.execute(query)
    rows = result.all()
    transactions = [tx for tx, _ in rows]
    reportable_amounts = {tx.id: Decimal(str(amount)) for tx, amount in rows}

    # Cluster transactions by (normalized_name, direction)
    clusters: dict[tuple[str, FlowDirectionEnum], list[Transaction]] = {}
    for tx in transactions:
        if exclude_recurring_ids and tx.recurring_transaction_id in exclude_recurring_ids:
            continue
        raw_name = tx.payee or tx.description
        if not raw_name:
            continue
        direction = FlowDirectionEnum.INFLOW if tx.type == "credit" else FlowDirectionEnum.OUTFLOW
        key = (merchant_key(raw_name), direction)
        clusters.setdefault(key, []).append(tx)

    detected_items: list[DetectedRecurringItem] = []
    total_monthly_sub_cost = Decimal("0.00")
    total_annual_sub_cost = Decimal("0.00")
    active_subs_count = 0

    for (_cluster_key, direction), tx_list in clusters.items():
        if len(tx_list) < min_occurrences:
            continue

        # Sort dates
        sorted_txs = sorted(tx_list, key=lambda t: t.date)
        # Spellings vary inside a cluster; name it after the latest charge, in the
        # same form callers compare against (normalize_merchant_name, lowercased).
        norm_key = normalize_merchant_name(sorted_txs[-1].payee or sorted_txs[-1].description).lower()
        dates = [t.date for t in sorted_txs]

        # Calculate interval deltas
        intervals = [(dates[i] - dates[i - 1]).days for i in range(1, len(dates))]
        # Filter zero-day double charges if any
        positive_intervals = [i for i in intervals if i > 0]
        if not positive_intervals:
            continue

        avg_interval = sum(positive_intervals) / len(positive_intervals)
        cadence, expected_interval = calculate_cadence(avg_interval)

        if cadence == CadenceEnum.IRREGULAR:
            continue
        if len(sorted_txs) < max(min_occurrences, MIN_OCCURRENCES_BY_CADENCE[cadence]):
            continue

        amounts: list[Decimal] = []
        for tx in sorted_txs:
            amount = await amount_in_currency(session, tx, base_currency, reportable_amounts[tx.id])
            if amount is None:
                unconverted_currencies.add(tx.currency)
            else:
                amounts.append(amount)
        if not amounts:
            continue
        if auto_create_only:
            whole: list[Decimal] = []
            for tx in sorted_txs:
                amount = await amount_in_currency(session, tx, base_currency)
                if amount is None:
                    break
                whole.append(amount)
            if len(whole) != len(sorted_txs) or not meets_auto_create_thresholds(
                cadence, expected_interval, dates, whole, today, still_running=still_running
            ):
                continue

        # Interval variance & standard deviation
        interval_variance = sum((i - expected_interval) ** 2 for i in positive_intervals) / len(positive_intervals)
        interval_std = math.sqrt(interval_variance)

        # Amount metrics. The expected amount is the median, so one outlier
        # (a bonus month, a refund, a one-off fee) does not move it. The
        # consistency score reads the spread around the mean, relative to the
        # mean: measured around the median, a scatter of unrelated purchases
        # that mostly sit above the middle looks steadier than it is.
        avg_amount = statistics.median(amounts).quantize(Decimal("0.01"))
        mean_amount = float(sum(amounts)) / len(amounts)
        amount_variance = sum((float(a) - mean_amount) ** 2 for a in amounts) / len(amounts)
        amount_std = math.sqrt(amount_variance)

        # Confidence Scoring: (0.0 to 1.0)
        # Interval consistency component
        interval_consistency = max(0.1, 1.0 - min(1.0, interval_std / max(1.0, expected_interval)))
        # Amount consistency component
        amount_consistency = max(0.1, 1.0 - min(1.0, amount_std / max(1.0, mean_amount)))

        confidence = round(0.65 * interval_consistency + 0.35 * amount_consistency, 2)
        if confidence < 0.40:
            continue

        first_date = dates[0]
        last_date = dates[-1]
        anchor_day = first_date.day
        next_date = compute_next_occurrence(last_date, cadence, avg_interval, anchor_day)

        # Advance next_date if it has already passed
        while next_date < today:
            next_date = compute_next_occurrence(next_date, cadence, avg_interval, anchor_day)

        # Status evaluation
        days_since_last = (today - last_date).days
        if days_since_last > (expected_interval * LAPSE_INTERVALS):
            status = SubscriptionStatusEnum.LAPSED
        elif days_since_last > (expected_interval * 1.5):
            status = SubscriptionStatusEnum.PENDING
        else:
            status = SubscriptionStatusEnum.ACTIVE

        # Annual cost projection
        if cadence == CadenceEnum.WEEKLY:
            annual_impact = avg_amount * Decimal("52")
        elif cadence == CadenceEnum.BI_WEEKLY:
            annual_impact = avg_amount * Decimal("26")
        elif cadence == CadenceEnum.MONTHLY:
            annual_impact = avg_amount * Decimal("12")
        elif cadence == CadenceEnum.QUARTERLY:
            annual_impact = avg_amount * Decimal("4")
        elif cadence == CadenceEnum.SEMI_ANNUAL:
            annual_impact = avg_amount * Decimal("2")
        else:
            annual_impact = avg_amount

        annual_impact = annual_impact.quantize(Decimal("0.01"))
        is_sub = is_likely_subscription(norm_key, direction) or (
            direction == FlowDirectionEnum.OUTFLOW and cadence in (CadenceEnum.MONTHLY, CadenceEnum.ANNUAL)
        )

        if is_sub and status == SubscriptionStatusEnum.ACTIVE:
            active_subs_count += 1
            monthly_equiv = (annual_impact / Decimal("12")).quantize(Decimal("0.01"))
            total_monthly_sub_cost += monthly_equiv
            total_annual_sub_cost += annual_impact

        item = DetectedRecurringItem(
            merchant_name=sorted_txs[-1].payee or sorted_txs[-1].description or norm_key,
            normalized_key=norm_key,
            direction=direction,
            cadence=cadence,
            average_interval_days=round(avg_interval, 1),
            median_interval_days=float(statistics.median(positive_intervals)),
            occurrence_count=len(sorted_txs),
            first_seen_date=first_date,
            last_seen_date=last_date,
            next_expected_date=next_date,
            average_amount=avg_amount,
            currency=base_currency,
            confidence_score=confidence,
            is_subscription=is_sub,
            status=status,
            estimated_annual_impact=annual_impact,
            category_id=sorted_txs[-1].category_id,
            account_id=sorted_txs[-1].account_id,
            sample_transaction_ids=[t.id for t in sorted_txs[-5:]],
        )
        detected_items.append(item)

    # Sort items: active subscriptions first, then by next expected date
    detected_items.sort(key=lambda x: (0 if x.status == SubscriptionStatusEnum.ACTIVE else 1, x.next_expected_date))

    return RecurringDetectionResponse(
        workspace_id=workspace_id,
        total_detected=len(detected_items),
        active_subscriptions_count=active_subs_count,
        total_monthly_subscription_cost=total_monthly_sub_cost,
        total_annual_subscription_cost=total_annual_sub_cost,
        items=detected_items,
        unconverted_currencies=sorted(unconverted_currencies),
    )
