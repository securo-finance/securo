import calendar
import itertools
import re
import statistics
import uuid
from datetime import date, timedelta
from decimal import Decimal
from typing import Optional

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.models.account import Account
from app.models.recurring_transaction import RecurringTransaction
from app.models.transaction import Transaction
from app.models.workspace import Workspace
from app.schemas.forecast import (
    CadenceEnum,
    CashflowForecastResponse,
    DailyForecastPoint,
    DetectedRecurringItem,
    FlowDirectionEnum,
    ForecastSummary,
    SubscriptionStatusEnum,
)
from app.core.config import get_settings
from app.services import account_service, recurring_detector_service
from app.services._query_filters import account_counts_in_reports, line_category_id, with_category_lines
from app.services.fx_rate_service import convert_or_none
from app.services.recurring_transaction_service import get_occurrences_in_range, occurrence_rules


def _date_matches_cadence(target_date: date, anchor_date: date, cadence: CadenceEnum) -> bool:
    """Determine if a recurring item falls on target_date given anchor_date and cadence."""
    if target_date < anchor_date:
        return False

    days_diff = (target_date - anchor_date).days
    if cadence == CadenceEnum.WEEKLY:
        return days_diff % 7 == 0
    elif cadence == CadenceEnum.BI_WEEKLY:
        return days_diff % 14 == 0

    month_difference = (
        (target_date.year - anchor_date.year) * 12
        + target_date.month
        - anchor_date.month
    )
    cadence_months = {
        CadenceEnum.MONTHLY: 1,
        CadenceEnum.QUARTERLY: 3,
        CadenceEnum.SEMI_ANNUAL: 6,
        CadenceEnum.ANNUAL: 12,
    }
    if cadence in cadence_months:
        expected_day = min(
            anchor_date.day,
            calendar.monthrange(target_date.year, target_date.month)[1],
        )
        return (
            month_difference % cadence_months[cadence] == 0
            and target_date.day == expected_day
        )
    return False


# Manual recurring frequencies expressed as detector cadences. The detector
# reads 28-day gaps as monthly, so a bill every 4 weeks is that cadence to it.
# It never sees two charges of a bill every 2 or 3 years in its window, so
# those have no cadence and no detected pattern is taken for them.
_FREQUENCY_TO_CADENCE = {
    "weekly": CadenceEnum.WEEKLY,
    "biweekly": CadenceEnum.BI_WEEKLY,
    "fourweekly": CadenceEnum.MONTHLY,
    "monthly": CadenceEnum.MONTHLY,
    "quarterly": CadenceEnum.QUARTERLY,
    "semiannual": CadenceEnum.SEMI_ANNUAL,
    "yearly": CadenceEnum.ANNUAL,
}

# Days between charges of each manual frequency, to compare a rule with a
# pattern billed on another beat by what each costs a month.
_FREQUENCY_DAYS = {
    "weekly": Decimal("7"),
    "biweekly": Decimal("14"),
    "monthly": Decimal("30.4375"),
    "quarterly": Decimal("91.3125"),
    "semiannual": Decimal("182.625"),
    "yearly": Decimal("365.25"),
}
_MONTH_DAYS = Decimal("30.4375")

# How far a detected average may sit from a manual rule's amount and still be
# taken for the same bill. Utility and card bills drift a little month to
# month; a different bill on the same cadence rarely lands this close.
_SAME_BILL_AMOUNT_TOLERANCE = Decimal("0.10")

# Accounts whose balance can pay a bill today. Investments and loans are not
# spendable, and card debt is reported apart from the runway.
_LIQUID_ACCOUNT_TYPES = ("checking", "savings", "wallet")

# The discretionary burn is always the spending of this window, however little
# of it there is: one recent purchase is not a daily habit.
_BURN_WINDOW_DAYS = 90
# The history the detector reads, and where linked payments are looked for.
_DETECTION_LOOKBACK_DAYS = 180


def _names_match(detected_key: str, manual_key: str) -> bool:
    """Same merchant when one normalized name is the other, also once spacing
    and punctuation are dropped ("ebn spotify" and "ebnspotify"), or holds it
    as whole words."""
    if not detected_key or not manual_key:
        return False
    if detected_key == manual_key:
        return True
    if _compact(detected_key) == _compact(manual_key) != "":
        return True
    shorter, longer = sorted((detected_key, manual_key), key=len)
    return len(shorter) >= 3 and re.search(rf"\b{re.escape(shorter)}\b", longer) is not None


def _compact(name: str) -> str:
    return re.sub(r"[\W_]+", "", name)


def _amount_near_rule(amount: Decimal, rule: dict) -> bool:
    """Whether an amount is close enough to a manual rule's to be that bill.

    A rule with no FX rate is not scheduled at all, so nothing is its duplicate.
    """
    expected = rule["amount"]
    if not expected:
        return False
    return abs(abs(amount) - abs(expected)) <= abs(expected) * _SAME_BILL_AMOUNT_TOLERANCE


def _monthly_cost(amount: Decimal, interval_days) -> Optional[Decimal]:
    """What a charge of ``amount`` every ``interval_days`` costs a month."""
    if not interval_days or interval_days <= 0:
        return None
    return abs(amount) * _MONTH_DAYS / Decimal(str(interval_days))


def _monthly_cost_gap(amount: Decimal, interval_days, rule: dict) -> Optional[Decimal]:
    """How far what charges of ``amount`` every ``interval_days`` cost a month
    sits from what the rule does, when within the same tolerance as one amount
    against another; ``None`` when farther.

    A bill on a beat the manual frequencies cannot express (every three weeks)
    is entered as a monthly item at its average (#1622): its charges and the
    rule then differ in amount and cadence, not in what they cost a month."""
    monthly = _monthly_cost(amount, interval_days)
    if monthly is None or not rule["monthly_amount"]:
        return None
    if not _amount_near_rule(monthly, {"amount": rule["monthly_amount"]}):
        return None
    return abs(monthly - rule["monthly_amount"])


def _bears_rule_name(name_key: str, merchant: str, rule: dict) -> bool:
    """Whether a merchant carries the rule's own name."""
    return bool(rule["merchant_key"] and merchant == rule["merchant_key"]) or _names_match(
        name_key, rule["name_key"]
    )


def _claim(candidates: list[tuple[bool, Decimal, object, int, frozenset]], claimed: set[int]) -> list:
    """Pair each manual rule with at most one candidate stream of charges, and
    each charge with at most one rule: one bill is one stream. A stream that
    carries the rule's name goes first, then the one closest in monthly cost,
    then the one with more charges. A tie left after that goes by the charges'
    ids, so the pairing follows the ledger and never the order rows arrive in.
    ``candidates`` are (bears the name, monthly cost gap, stream, rule index,
    the stream's charges); rules in ``claimed`` are already taken, and the
    ones paired here join them. Returns the (stream, rule index) pairs."""
    paired = []
    taken: set = set()
    ranked = sorted(
        candidates,
        key=lambda c: (not c[0], c[1], -len(c[4]), sorted(map(str, c[4])), c[3]),
    )
    for _, _, stream, rule_index, members in ranked:
        if rule_index in claimed or members & taken:
            continue
        paired.append((stream, rule_index))
        taken |= members
        claimed.add(rule_index)
    return paired


def _matches_manual_rule(item, rule: dict, category_ids: set[uuid.UUID]) -> bool:
    """Whether a detected pattern is a bill a manual rule already schedules.

    Direction and cadence come first. Past them, the same name is enough
    whatever the amount (compared as the detector groups charges, so spacing
    and punctuation do not count and symbols do), unless the rule is on
    another account: the user's own rule is the stronger signal, and a
    detected amount can be skewed by one odd charge. A name only contained in
    the other ("amazon" in "amazon prime") needs the amount to agree too.
    Transactions not linked to the rule (imported from the bank, entered by
    hand) often carry an unrelated payee, so without a name match the same
    account, the amount and the category must agree. ``category_ids`` are the
    item's categories: its latest charge's, or when that has none (a charge
    split into category lines) those of its sample charges and their lines.
    A pattern on another cadence or amount is left to
    ``_monthly_cost_match``.

    A rule that ended still matches here: ending the item is how a person
    takes a cancelled bill out of the forecast, so its own pattern must not
    come back on its own.
    """
    if item.direction != rule["direction"] or item.cadence != rule["cadence"]:
        return False
    # A rule with no FX rate is not scheduled at all, so nothing is its duplicate.
    if not rule["amount"]:
        return False
    if (
        rule["merchant_key"]
        and recurring_detector_service.merchant_key(item.merchant_name) == rule["merchant_key"]
        and (rule["account_id"] is None or item.account_id == rule["account_id"])
    ):
        return True
    if not _amount_near_rule(item.average_amount, rule):
        return False
    if _names_match(item.normalized_key.lower(), rule["name_key"]):
        return True
    return _same_place(item.account_id, category_ids, rule)


def _same_place(account_id, category_ids: set[uuid.UUID], rule: dict) -> bool:
    return (
        rule["account_id"] is not None
        and account_id == rule["account_id"]
        and rule["category_id"] is not None
        and rule["category_id"] in category_ids
    )


def _open_to_cost_match(rule: dict) -> bool:
    """Whether a rule may take a stream of charges by monthly cost alone. An
    ended rule is no one's bill; a rule whose payments are linked to it has
    its own charges, so another stream that costs the same is another
    expense."""
    return not rule["ended"] and not rule["linked"]


def _monthly_cost_match(item, rule: dict, category_ids: set[uuid.UUID]) -> Optional[Decimal]:
    """How far a detected pattern's monthly cost sits from a manual rule on
    the same account and category, when it may be that rule's bill on another
    beat or amount (#1622); ``None`` when it may not. The cost is read at the
    pattern's usual gap, so a skipped charge does not drag it."""
    if item.direction != rule["direction"] or not rule["amount"] or not _open_to_cost_match(rule):
        return None
    if not _same_place(item.account_id, category_ids, rule):
        return None
    return _monthly_cost_gap(
        item.average_amount, item.median_interval_days or item.average_interval_days, rule
    )


async def _line_categories(
    session: AsyncSession, workspace_id: uuid.UUID, tx_ids: set[uuid.UUID],
) -> dict[uuid.UUID, set[uuid.UUID]]:
    """Categories of each transaction, its category lines' included."""
    if not tx_ids:
        return {}
    rows = await session.execute(
        with_category_lines(select(Transaction.id, line_category_id()).select_from(Transaction))
        .where(Transaction.workspace_id == workspace_id, Transaction.id.in_(tx_ids))
    )
    categories: dict[uuid.UUID, set[uuid.UUID]] = {}
    for tx_id, category_id in rows:
        if category_id is not None:
            categories.setdefault(tx_id, set()).add(category_id)
    return categories


async def _sample_categories(
    session: AsyncSession, workspace_id: uuid.UUID, items: list[DetectedRecurringItem],
) -> dict[uuid.UUID, set[uuid.UUID]]:
    """Categories of the sample charges, by transaction, for items without one."""
    sample_ids = {
        tx_id for item in items if item.category_id is None for tx_id in item.sample_transaction_ids
    }
    return await _line_categories(session, workspace_id, sample_ids)


def _paid_on_day(tx_date: date, day: int) -> bool:
    """Whether a deposit is the one due on a fixed day of the month.

    A day that falls on a weekend is paid on the Friday before or the Monday
    after, whatever the rule's own weekend setting says: banks move it either way.
    """
    for month_shift in (-1, 0, 1):
        month_index = tx_date.year * 12 + tx_date.month - 1 + month_shift
        year, month = divmod(month_index, 12)
        month += 1
        due = date(year, month, min(day, calendar.monthrange(year, month)[1]))
        if tx_date == due:
            return True
        weekday = due.weekday()
        if weekday >= calendar.SATURDAY:
            friday = due - timedelta(days=weekday - calendar.FRIDAY)
            monday = due + timedelta(days=7 - weekday)
            if tx_date in (friday, monday):
                return True
    return False


async def _semimonthly_payroll_duplicates(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    items: list[DetectedRecurringItem],
    monthly_income_days: dict[tuple[uuid.UUID, str], list[tuple[int, Decimal]]],
) -> set[str]:
    candidates: list[tuple[DetectedRecurringItem, list[tuple[int, int]]]] = []
    for item in items:
        if (
            item.direction != FlowDirectionEnum.INFLOW
            or item.cadence != CadenceEnum.BI_WEEKLY
            or item.account_id is None
            or len(item.sample_transaction_ids) < 4
        ):
            continue
        rules = monthly_income_days.get((item.account_id, item.normalized_key), [])
        # The detector folds both halves into one item at their median, so a
        # payroll split 600/400 shows up as 600, 400 or 500 depending on which
        # half was paid more often. Any pair of rules may be the halves;
        # another rule of the same name (a monthly bonus) does not hide them.
        pairs = [
            (first_day, second_day)
            for (first_day, first_amount), (second_day, second_amount)
            in itertools.combinations(rules, 2)
            if first_day != second_day
            and any(
                _amount_near_rule(item.average_amount, {"amount": amount})
                for amount in (first_amount, second_amount, (first_amount + second_amount) / 2)
            )
        ]
        if pairs:
            candidates.append((item, pairs))

    if not candidates:
        return set()
    sample_ids = {tx_id for item, _ in candidates for tx_id in item.sample_transaction_ids}
    rows = await session.execute(
        select(Transaction.id, Transaction.date, Transaction.account_id).where(
            Transaction.workspace_id == workspace_id, Transaction.id.in_(sample_ids),
        )
    )
    samples = {tx_id: (tx_date, account_id) for tx_id, tx_date, account_id in rows}

    duplicates: set[str] = set()
    for item, pairs in candidates:
        dates = {
            samples[tx_id][0] for tx_id in item.sample_transaction_ids
            if tx_id in samples and samples[tx_id][1] == item.account_id
        }
        if len(dates) != len(item.sample_transaction_ids):
            continue
        if any(_lands_on_days(dates, first_day, second_day) for first_day, second_day in pairs):
            duplicates.add(item.normalized_key)
    return duplicates


def _lands_on_days(dates: set[date], first_day: int, second_day: int) -> bool:
    """Whether deposits follow two fixed monthly days rather than a biweekly beat.

    A real biweekly schedule drifts around the month. Every deposit must land
    on exactly one of the two days, or on the business day next to one that
    fell on a weekend, and each day must be seen at least twice.
    """
    first = second = 0
    for tx_date in dates:
        on_first = _paid_on_day(tx_date, first_day)
        on_second = _paid_on_day(tx_date, second_day)
        first += int(on_first and not on_second)
        second += int(on_second and not on_first)
    return first >= 2 and second >= 2 and first + second == len(dates)


def _is_manual_bill_payment(name_key: str, amount: Decimal, rule: dict) -> bool:
    """Whether a single unlinked debit is a payment of a manual outflow rule.
    An ended rule's payments are still its own: the bill was cancelled, so
    they are not everyday spending either."""
    return (
        rule["direction"] == FlowDirectionEnum.OUTFLOW
        and _amount_near_rule(amount, rule)
        and _names_match(name_key, rule["name_key"])
    )


def _manual_bill_candidates(
    rows: list[tuple[Transaction, str, str, Decimal]],
    categories: dict[uuid.UUID, set[uuid.UUID]],
    manual_rules: list[dict],
    today: date,
) -> list[tuple[bool, Decimal, object, int, frozenset]]:
    """Runs of burn-window debits that may be a manual outflow rule's bill
    under another payee, too irregular for the detector (every three weeks,
    #1622), as ``_claim`` candidates whose stream is the run's charge ids.

    Two or more charges of one merchant on the rule's account and in its
    category (``categories``: each row's, category lines included), whose
    usual amount and gap cost a month what the rule does. Only the charges
    near that usual amount are the bill: another purchase from the same
    merchant stays everyday spending. A run that has stopped, by the
    detector's own lapse rule, is no rule's bill now."""
    groups: dict[tuple[uuid.UUID, str], list[tuple[Transaction, str, Decimal]]] = {}
    for t, merchant, name_key, amount in rows:
        if merchant and categories.get(t.id):
            groups.setdefault((t.account_id, merchant), []).append((t, name_key, amount))
    candidates: list[tuple[bool, Decimal, object, int, frozenset]] = []
    for (account_id, merchant), group in groups.items():
        for rule_index, rule in enumerate(manual_rules):
            if (
                rule["direction"] != FlowDirectionEnum.OUTFLOW
                or not _open_to_cost_match(rule)
                or rule["account_id"] != account_id
                or rule["category_id"] is None
            ):
                continue
            charges = [c for c in group if rule["category_id"] in categories[c[0].id]]
            if not charges:
                continue
            usual = {"amount": statistics.median(amount for _, _, amount in charges)}
            charges = [c for c in charges if _amount_near_rule(c[2], usual)]
            dates = sorted({t.date for t, _, _ in charges})
            if len(dates) < 2:
                continue
            gap = statistics.median(
                (later - earlier).days for earlier, later in itertools.pairwise(dates)
            )
            if (today - dates[-1]).days > gap * recurring_detector_service.LAPSE_INTERVALS:
                continue
            cost_gap = _monthly_cost_gap(statistics.median(c[2] for c in charges), gap, rule)
            if cost_gap is None:
                continue
            members = frozenset(t.id for t, _, _ in charges)
            named = any(_bears_rule_name(name_key, merchant, rule) for _, name_key, _ in charges)
            candidates.append((named, cost_gap, members, rule_index, members))
    return candidates


async def generate_cashflow_forecast(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    horizon_days: int = 90,
    include_discretionary_burn: bool = True,
    reference_date: Optional[date] = None,
) -> CashflowForecastResponse:
    """Generate day-by-day predictive cashflow simulation and liquidity runway metrics."""
    # The workspace's own calendar, like the account balances and dashboard,
    # so the starting balance and the simulation agree on which day is today.
    today = reference_date or app_today()
    end_date = today + timedelta(days=horizon_days)

    # 1. Start from the same current balance the account screen shows: the
    # transaction-based balance for manual accounts, the provider balance for
    # connected ones. The stored balance column is only the opening balance
    # for manual accounts.
    workspace = await session.get(Workspace, workspace_id)
    base_currency = workspace.default_currency if workspace else get_settings().default_currency
    accounts = await account_service.get_accounts(session, workspace_id)

    # The runway measures when the money that pays bills runs out, so it starts
    # from liquid funds alone. Card debt is not due today and netting it off
    # can put a solvent user at zero; new card purchases still reach the burn.
    # Amounts with no FX rate are left out and reported instead of counted 1:1
    # (#574).
    starting_liquid_balance = Decimal("0.00")
    credit_card_balance = Decimal("0.00")
    unconverted_currencies: set[str] = set()
    seen_shared_lines: set[str] = set()
    for acc in accounts:
        # A flagged account keeps its rows and balance visible elsewhere, but
        # its money does not participate in this implicit rollup.
        if acc.get("exclude_from_reports"):
            continue
        is_card = acc["type"] == "credit_card"
        if not is_card and acc["type"] not in _LIQUID_ACCOUNT_TYPES:
            continue
        # Cards on one consolidated credit line each carry the whole line's
        # debt, so the line is counted once, as on the dashboard.
        shared_line = acc.get("shared_balance_group") if is_card else None
        if shared_line:
            if shared_line in seen_shared_lines:
                continue
            seen_shared_lines.add(shared_line)
        balance_val, _ = await convert_or_none(
            session,
            Decimal(str(acc["current_balance"])),
            acc["currency"],
            base_currency,
            today,
        )
        if balance_val is None:
            unconverted_currencies.add(acc["currency"])
            continue
        if is_card:
            credit_card_balance += balance_val
        else:
            starting_liquid_balance += balance_val

    starting_liquid_balance = starting_liquid_balance.quantize(Decimal("0.01"))
    credit_card_balance = credit_card_balance.quantize(Decimal("0.01"))

    # 2. Fetch manual recurring transactions in workspace. A rule attached to
    # a flagged account is invisible here, while an accountless rule still
    # projects (the workspace is the boundary, not the account join).
    rec_query = (
        select(RecurringTransaction)
        .outerjoin(Account, RecurringTransaction.account_id == Account.id)
        .where(
            and_(
                RecurringTransaction.workspace_id == workspace_id,
                RecurringTransaction.is_active.is_(True),
                or_(Account.id.is_(None), Account.exclude_from_reports.is_(False)),
            )
        )
    )
    rec_result = await session.execute(rec_query)
    manual_recurrings = list(rec_result.scalars().all())

    # 3. Detect historical recurring patterns. Transactions already linked to
    # an active manual recurring record are left out: the manual rule schedules
    # them, and their payee may not match the manual description.
    manual_recurring_ids = {r.id for r in manual_recurrings}
    detected_res = await recurring_detector_service.detect_recurring_patterns(
        session,
        workspace_id,
        min_occurrences=2,
        lookback_days=_DETECTION_LOOKBACK_DAYS,
        reference_date=today,
        exclude_recurring_ids=manual_recurring_ids,
        forecast_participation=True,
    )
    unconverted_currencies.update(detected_res.unconverted_currencies)

    # Manual recurrings follow the same schedule the dashboard projects:
    # frequency, end date, intended day and weekend adjustment all apply.
    # {date: [(name, direction, amount)]}
    manual_events: dict[date, list[tuple[str, FlowDirectionEnum, Decimal]]] = {}
    # Rules with posted payments linked to them in the history the detector
    # reads, today included. A pending placeholder the scheduler made for a
    # synced account is not a payment yet.
    linked_rule_ids = set((await session.execute(
        select(Transaction.recurring_transaction_id).distinct().where(
            Transaction.workspace_id == workspace_id,
            Transaction.recurring_transaction_id.in_(manual_recurring_ids),
            account_counts_in_reports(),
            Transaction.status == "posted",
            Transaction.date >= today - timedelta(days=_DETECTION_LOOKBACK_DAYS),
            Transaction.date <= today,
        )
    )).scalars()) if manual_recurring_ids else set()
    # What each manual rule looks like to the detector, to drop detected
    # patterns that are the same bill under another payee name.
    manual_rules: list[dict] = []
    monthly_income_days: dict[tuple[uuid.UUID, str], list[tuple[int, Decimal]]] = {}
    for r in manual_recurrings:
        direction = FlowDirectionEnum.INFLOW if r.type == "credit" else FlowDirectionEnum.OUTFLOW
        amount, _ = await convert_or_none(
            session, Decimal(str(r.amount)), r.currency, base_currency, today
        )
        name_key = (
            recurring_detector_service.normalize_merchant_name(r.description).lower()
            if r.description else ""
        )
        manual_rules.append(
            {
                "name_key": name_key,
                "merchant_key": recurring_detector_service.merchant_key(r.description) if r.description else "",
                "direction": direction,
                "amount": amount,
                "cadence": _FREQUENCY_TO_CADENCE.get(r.frequency),
                "monthly_amount": (
                    _monthly_cost(amount, _FREQUENCY_DAYS[r.frequency])
                    if amount and r.frequency in _FREQUENCY_DAYS else None
                ),
                "account_id": r.account_id,
                "category_id": r.category_id,
                # Set once its occurrences are read below.
                "ended": False,
                "linked": r.id in linked_rule_ids,
            }
        )
        if amount is None:
            unconverted_currencies.add(r.currency)
            continue
        if (
            direction == FlowDirectionEnum.INFLOW
            and r.account_id is not None
            and name_key
            and r.frequency == "monthly"
            and (r.end_date is None or r.end_date > today)
            and r.next_occurrence <= today + timedelta(days=31)
        ):
            monthly_income_days.setdefault((r.account_id, name_key), []).append(
                (r.day_of_month or r.start_date.day, amount)
            )
        occurrences = get_occurrences_in_range(
            start=r.next_occurrence,
            frequency=r.frequency,
            end_date=r.end_date,
            range_start=today,
            range_end=end_date + timedelta(days=1),
            intended_day=r.day_of_month or r.start_date.day,
            **occurrence_rules(r),
        )
        # A rule past its end date that schedules nothing more is not the
        # bill of anything that goes on. Its last date moved past a weekend
        # can still fall on or after today, so the dates decide, not the end.
        manual_rules[-1]["ended"] = (
            r.end_date is not None and r.end_date < today and not occurrences
        )
        for occ_date in occurrences:
            manual_events.setdefault(occ_date, []).append(
                (r.description or "Scheduled Recurring", direction, amount)
            )

    # Detected items: [(name, direction, amount, next_date, cadence)]
    # A pending item is a little late, not gone: its history already leaves
    # the burn below, so dropping it from the schedule would make the expense
    # vanish. Pending outflows stay scheduled at their next expected date,
    # labelled pending. Pending inflows are left out, so a late paycheck
    # cannot hide a shortfall. Lapsed items have stopped and stay out.
    schedule_items = []
    semimonthly_duplicates = await _semimonthly_payroll_duplicates(
        session, workspace_id, detected_res.items, monthly_income_days,
    )
    sample_categories = await _sample_categories(session, workspace_id, detected_res.items)
    # Rules a detected pattern or a run of burn charges already stands for:
    # each takes one stream of charges (#1622). A lapsed pattern has stopped,
    # so it stands for no rule.
    claimed_rules: set[int] = set()
    duplicates: set[int] = set()
    cost_candidates: list[tuple[bool, Decimal, object, int, frozenset]] = []
    for item_index, item in enumerate(detected_res.items):
        if item.direction == FlowDirectionEnum.INFLOW and item.normalized_key in semimonthly_duplicates:
            duplicates.add(item_index)
            continue
        if item.status == SubscriptionStatusEnum.LAPSED:
            continue
        category_ids = {item.category_id} if item.category_id else {
            category_id
            for tx_id in item.sample_transaction_ids
            for category_id in sample_categories.get(tx_id, ())
        }
        matched = [
            rule_index for rule_index, rule in enumerate(manual_rules)
            if _matches_manual_rule(item, rule, category_ids)
        ]
        if matched:
            duplicates.add(item_index)
            claimed_rules.update(matched)
            continue
        merchant = recurring_detector_service.merchant_key(item.merchant_name)
        for rule_index, rule in enumerate(manual_rules):
            cost_gap = _monthly_cost_match(item, rule, category_ids)
            if cost_gap is not None:
                named = _bears_rule_name(item.normalized_key.lower(), merchant, rule)
                cost_candidates.append(
                    (named, cost_gap, item_index, rule_index, frozenset({("item", item_index)}))
                )

    # 4. Historical debits for the daily baseline discretionary burn
    burn_rows: list[tuple[Transaction, str, str, Decimal]] = []
    if include_discretionary_burn:
        hist_start = today - timedelta(days=_BURN_WINDOW_DAYS)
        reportable = recurring_detector_service.pnl_transaction_amounts(
            workspace_id, forecast_participation=True
        )
        hist_query = (
            select(Transaction, reportable.c.amount)
            .join(reportable, reportable.c.transaction_id == Transaction.id)
            .where(
                and_(
                    Transaction.workspace_id == workspace_id,
                    Transaction.source != "opening_balance",
                    Transaction.date >= hist_start,
                    Transaction.date < today,
                    Transaction.type == "debit",
                    Transaction.status == "posted",
                )
            )
        )
        hist_result = await session.execute(hist_query)
        hist_txs = hist_result.all()

        # Filter out recurring items from discretionary calculation
        # merchant_key of the raw name on both sides: a detected merchant's other
        # spellings ("EBN*SPOTIFY", "EBN *SPOTIFY") are the same recurring charge.
        # normalized_key is already normalized; normalizing it again strips more.
        detected_outflow_keys = {
            recurring_detector_service.merchant_key(item.merchant_name)
            for item in detected_res.items
            if item.direction == FlowDirectionEnum.OUTFLOW
        }
        for t, pnl_amount in hist_txs:
            if t.recurring_transaction_id in manual_recurring_ids:
                continue
            raw_name = t.payee or t.description
            merchant = recurring_detector_service.merchant_key(raw_name)
            if merchant in detected_outflow_keys:
                continue
            # Manual rules match on whole words, so keep the spaced form here.
            name_key = recurring_detector_service.normalize_merchant_name(raw_name).lower()
            amount = await recurring_detector_service.amount_in_currency(
                session, t, base_currency, Decimal(str(pnl_amount))
            )
            if amount is None:
                unconverted_currencies.add(t.currency)
                continue
            if any(_is_manual_bill_payment(name_key, amount, rule) for rule in manual_rules):
                continue
            burn_rows.append((t, merchant, name_key, amount))
        burn_categories = {t.id: {t.category_id} for t, *_ in burn_rows if t.category_id}
        burn_categories.update(await _line_categories(
            session, workspace_id, {t.id for t, *_ in burn_rows if t.category_id is None},
        ))
        cost_candidates += _manual_bill_candidates(burn_rows, burn_categories, manual_rules, today)

    # Detected patterns and burn runs compete for the same rules, the one
    # carrying the rule's name first.
    manual_bill_rows: set[uuid.UUID] = set()
    for stream, _ in _claim(cost_candidates, claimed_rules):
        if isinstance(stream, int):
            duplicates.add(stream)
        else:
            manual_bill_rows |= stream

    for item_index, item in enumerate(detected_res.items):
        if item_index in duplicates:
            continue
        if item.status == SubscriptionStatusEnum.PENDING:
            if item.direction != FlowDirectionEnum.OUTFLOW:
                continue
            name = f"{item.merchant_name} (pending)"
        elif item.status == SubscriptionStatusEnum.ACTIVE:
            name = item.merchant_name
        else:
            continue
        schedule_items.append(
            (
                name,
                item.direction,
                item.average_amount,
                item.next_expected_date,
                item.cadence,
            )
        )

    daily_discretionary_burn = Decimal("0.00")
    if include_discretionary_burn:
        burn_total = sum(
            (amount for t, *_, amount in burn_rows if t.id not in manual_bill_rows),
            Decimal("0.00"),
        )
        daily_discretionary_burn = (burn_total / Decimal(_BURN_WINDOW_DAYS)).quantize(Decimal("0.01"))

    # 5. Day-by-day simulation loop
    daily_points: list[DailyForecastPoint] = []
    current_balance = starting_liquid_balance
    lowest_balance = starting_liquid_balance
    lowest_date = today

    total_inflow = Decimal("0.00")
    total_outflow = Decimal("0.00")
    total_discretionary = Decimal("0.00")

    runway_days: Optional[int] = None
    has_shortfall = False
    first_shortfall_date: Optional[date] = None

    for day_idx in range(horizon_days + 1):
        sim_date = today + timedelta(days=day_idx)
        day_inflow = Decimal("0.00")
        day_outflow = Decimal("0.00")
        day_events = []

        # Find recurring items matching today
        day_items = list(manual_events.get(sim_date, []))
        for name, direction, amount, anchor, cadence in schedule_items:
            if _date_matches_cadence(sim_date, anchor, cadence):
                day_items.append((name, direction, amount))
        for name, direction, amount in day_items:
            if direction == FlowDirectionEnum.INFLOW:
                day_inflow += amount
                day_events.append(f"+{amount:.2f} {name}")
            else:
                day_outflow += amount
                day_events.append(f"-{amount:.2f} {name}")

        day_burn = daily_discretionary_burn if day_idx > 0 else Decimal("0.00")
        day_net = (day_inflow - day_outflow - day_burn).quantize(Decimal("0.01"))
        start_bal = current_balance
        end_bal = (start_bal + day_net).quantize(Decimal("0.01"))

        total_inflow += day_inflow
        total_outflow += day_outflow
        if day_idx > 0:
            total_discretionary += day_burn

        if end_bal < lowest_balance:
            lowest_balance = end_bal
            lowest_date = sim_date

        if end_bal < Decimal("0.00") and not has_shortfall:
            has_shortfall = True
            first_shortfall_date = sim_date
            if runway_days is None:
                runway_days = day_idx

        daily_points.append(
            DailyForecastPoint(
                date=sim_date,
                starting_balance=start_bal,
                recurring_inflow=day_inflow.quantize(Decimal("0.01")),
                recurring_outflow=day_outflow.quantize(Decimal("0.01")),
                discretionary_burn=day_burn.quantize(Decimal("0.01")),
                net_change=day_net,
                ending_balance=end_bal,
                events=day_events,
            )
        )
        current_balance = end_bal

    net_cashflow = (current_balance - starting_liquid_balance).quantize(Decimal("0.01"))

    summary = ForecastSummary(
        horizon_days=horizon_days,
        start_date=today,
        end_date=end_date,
        starting_liquid_balance=starting_liquid_balance,
        credit_card_balance=credit_card_balance,
        projected_ending_balance=current_balance,
        lowest_projected_balance=lowest_balance,
        lowest_balance_date=lowest_date,
        total_projected_inflow=total_inflow.quantize(Decimal("0.01")),
        total_projected_outflow=total_outflow.quantize(Decimal("0.01")),
        total_projected_discretionary=total_discretionary.quantize(Decimal("0.01")),
        net_cashflow=net_cashflow,
        runway_days=runway_days,
        has_shortfall_risk=has_shortfall,
        first_shortfall_date=first_shortfall_date,
        unconverted_currencies=sorted(unconverted_currencies),
    )

    return CashflowForecastResponse(
        workspace_id=workspace_id,
        summary=summary,
        daily_trajectory=daily_points,
    )
