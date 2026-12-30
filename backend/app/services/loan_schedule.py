"""Loan payment schedule computed from the contract terms, on read.

Nothing here writes to the ledger. The schedule is what the contract says,
the account's transactions are what actually happened, and the summary
compares the two (ahead or behind, projected payoff from the real balance).
"""

import calendar
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Optional

from app.core.money import MoneyOutOfRange, quantize_bounded_conversion

LOAN_KINDS = ("mortgage", "auto", "personal", "student", "other")
# How the contract quotes its rate. Brazilian contracts usually quote a monthly
# rate or an effective yearly one; US loans quote a nominal yearly rate (APR).
RATE_PERIODS = ("monthly", "yearly_effective", "yearly_nominal")
# price: constant payment (French amortization). sac: constant principal, the
# payment falls every month (Sistema de Amortização Constante).
AMORTIZATION_METHODS = ("price", "sac")
MAX_TERM_MONTHS = 600

_CENT = Decimal("0.01")
# A projection that ends within this much of zero is treated as paid off: the
# contract payment is rounded to cents, so a remainder of a few cents is noise.
_PAYOFF_TOLERANCE = Decimal("1.00")
_MAX_PROJECTION_MONTHS = 1200


def _cents(value: Decimal) -> Decimal:
    return quantize_bounded_conversion(value, "amount", rounding=ROUND_HALF_UP)


def _readjusted_percent(factor: Decimal) -> Decimal:
    pct = (factor - 1) * 100
    if not pct.is_finite():
        raise MoneyOutOfRange("Calculated loan readjustment must be a finite number")
    try:
        return pct.quantize(Decimal("0.000001"))
    except InvalidOperation as exc:
        raise MoneyOutOfRange("Calculated loan readjustment exceeds supported range") from exc


def monthly_rate(rate_percent: Decimal, rate_period: str) -> Decimal:
    rate = Decimal(rate_percent) / 100
    if rate_period == "monthly":
        return rate
    if rate_period == "yearly_nominal":
        return rate / 12
    # Effective yearly rate: the monthly rate that compounds to it over a year.
    return (1 + rate) ** (Decimal(1) / Decimal(12)) - 1


def add_months(start: date, months: int) -> date:
    month_index = start.month - 1 + months
    year = start.year + month_index // 12
    month = month_index % 12 + 1
    return date(year, month, min(start.day, calendar.monthrange(year, month)[1]))


@dataclass(frozen=True)
class Readjustment:
    """A correction of an indexed contract, such as a yearly inflation index.

    From its date on, the outstanding balance and the payment (Price) or the
    fixed principal (SAC) are multiplied by 1 + percent / 100, the way an
    index-linked contract corrects both. A negative percent is a deflation.
    """

    date: date
    percent: Decimal


@dataclass(frozen=True)
class Installment:
    number: int
    due_date: date
    payment: Decimal
    interest: Decimal
    principal: Decimal
    balance: Decimal
    # The combined percent of the readjustments applied before this
    # installment's interest, None when none falls on it, and those
    # readjustments themselves.
    readjusted_by: Optional[Decimal] = None
    readjustments: tuple[Readjustment, ...] = ()
    # What the contract fixes before this installment's readjustments: the
    # payment (Price) or the principal (SAC). The last installment's own payment
    # or principal also absorbs the rounding of the ones before it; this does not.
    contract_amount_before: Decimal = Decimal("0")
    # What the contract owes before this installment and its readjustments.
    balance_before: Decimal = Decimal("0")


def _factor(readjustments: Sequence[Readjustment]) -> Decimal:
    factor = Decimal(1)
    for readjustment in readjustments:
        factor *= 1 + Decimal(readjustment.percent) / 100
        if not factor.is_finite():
            raise MoneyOutOfRange("Calculated loan readjustment must be a finite number")
    return factor


def build_schedule(
    *,
    principal: Decimal,
    rate_percent: Decimal,
    rate_period: str,
    term_months: int,
    first_payment_date: date,
    method: str,
    readjustments: Sequence[Readjustment] = (),
) -> list[Installment]:
    rate = monthly_rate(rate_percent, rate_period)
    pending = sorted(readjustments, key=lambda readjustment: readjustment.date)
    principal = Decimal(principal)
    if method == "price":
        if rate == 0:
            fixed_payment = _cents(principal / term_months)
        else:
            fixed_payment = _cents(principal * rate / (1 - (1 + rate) ** -term_months))
    else:
        fixed_principal = _cents(principal / term_months)

    schedule: list[Installment] = []
    balance = principal
    for number in range(1, term_months + 1):
        due_date = add_months(first_payment_date, number - 1)
        # A readjustment dated on or before this installment corrects the
        # balance it accrues interest on, and the payment it asks for.
        applied: list[Readjustment] = []
        while pending and pending[0].date <= due_date:
            applied.append(pending.pop(0))
        factor = _factor(applied)
        amount_before = fixed_payment if method == "price" else fixed_principal
        balance_before = _cents(balance)
        readjusted_by = None
        if factor != 1:
            readjusted_by = _readjusted_percent(factor)
            balance = _cents(balance * factor)
            if method == "price":
                fixed_payment = _cents(fixed_payment * factor)
            else:
                fixed_principal = _cents(fixed_principal * factor)
        interest = _cents(balance * rate)
        if number == term_months:
            # The last installment absorbs the rounding of the earlier ones.
            principal_part = balance
        elif method == "price":
            principal_part = fixed_payment - interest
        else:
            principal_part = fixed_principal
        balance = balance - principal_part
        schedule.append(
            Installment(
                number=number,
                due_date=due_date,
                payment=_cents(interest + principal_part),
                interest=interest,
                principal=principal_part,
                balance=_cents(balance),
                readjusted_by=readjusted_by,
                # Kept even when they cancel out, so the ones already in force today
                # can be told from the ones not yet (summarize).
                readjustments=tuple(applied),
                contract_amount_before=amount_before,
                balance_before=balance_before,
            )
        )
    return schedule


@dataclass(frozen=True)
class LoanSummary:
    payments_due: int
    remaining_payments: int
    next_payment: Optional[Installment]
    scheduled_balance: Decimal
    # Positive when the real balance is below the contract's: ahead of schedule.
    ahead_by: Decimal
    total_interest: Decimal
    total_paid: Decimal
    payoff_date: date
    projected_payoff_date: Optional[date]
    paid_off: bool
    # From the real balance rather than the contract's: what the next
    # installment splits into and how many payments are left at this pace.
    # They differ from next_payment and remaining_payments once extra payments
    # or a missed one move the balance away from the contract.
    projected_next_payment: Optional[Installment] = None
    projected_remaining_payments: Optional[int] = None
    # The interest those payments still carry, with the readjustments the
    # contract records and no later one.
    projected_remaining_interest: Optional[Decimal] = None
    # Those payments one by one: the schedule that remains at this pace. Empty
    # when the payment does not cover the interest or the payoff lies beyond
    # the projection's horizon.
    projected_installments: tuple[Installment, ...] = ()


def _next_payment_at_balance(
    installment: Installment,
    contract_amount: Decimal,
    actual_balance: Decimal,
    method: str,
    rate: Decimal,
    payoff_tolerance: Decimal = _PAYOFF_TOLERANCE,
) -> Optional[Installment]:
    """The next installment split on the real balance instead of the contract's.

    The payment in force stays what the contract asks; only its split into
    interest and principal follows what is really owed. The last payment takes
    all that is left, up to `payoff_tolerance` above the regular amount, as the
    contract's last installment does. None when the payment does not cover the
    interest.
    """
    interest = _cents(actual_balance * rate)
    if method == "price":
        principal = min(contract_amount - interest, actual_balance)
        if principal <= 0:
            return None
    else:
        principal = min(contract_amount, actual_balance)
    if actual_balance - principal <= payoff_tolerance:
        principal = actual_balance
    return replace(
        installment,
        payment=_cents(interest + principal),
        interest=interest,
        principal=principal,
        balance=_cents(actual_balance - principal),
    )


def _last_rounding(schedule: list[Installment], cutoff: date, method: str, rate: Decimal) -> Decimal:
    """The rounding the contract's last installment takes over its regular amount.

    A loan on schedule leaves that much, not zero, for its last month. The
    contract is rebuilt without the readjustments dated after `cutoff`, which
    would scale that rounding: today for the projection, which is in today's
    money, and the next due date for the next payment.
    """
    in_force = [r for row in schedule for r in row.readjustments if r.date <= cutoff]
    if len(in_force) < sum(len(row.readjustments) for row in schedule):
        schedule = build_schedule(
            principal=schedule[0].balance_before,
            rate_percent=rate * 100,
            rate_period="monthly",
            term_months=len(schedule),
            first_payment_date=schedule[0].due_date,
            method=method,
            readjustments=in_force,
        )
    last = schedule[-1]
    regular = _cents(last.contract_amount_before * _factor(last.readjustments))
    return (last.payment if method == "price" else last.principal) - regular


def _rows_at_balance(
    schedule: list[Installment],
    start: int,
    actual_balance: Decimal,
    method: str,
    rate: Decimal,
    today: date,
) -> tuple[list[Installment], bool]:
    """The installments that take the real balance to zero, from `schedule[start]` on.

    Each one asks what the contract asks on its date, readjustments included,
    and splits it on what is really owed, as `_next_payment_at_balance` does.
    The first one's readjustments dated by `today` are already in the real
    balance; every later one is not yet. Past the contract's term the last
    regular amount goes on, from the first due date on or after `today`. The flag is False when the payment does not cover
    the interest, or when the payoff lies beyond `_MAX_PROJECTION_MONTHS`; the
    rows then stop there.
    """
    last = schedule[-1]
    # Past the term, the rows go on from the first due date on or after today,
    # not from the month after the term, which may lie long behind.
    while start >= len(schedule) and add_months(schedule[0].due_date, start) < today:
        start += 1
    # How much over the regular amount the last payment may take, as the
    # contract's last installment does. The first row's comes from the contract
    # with the readjustments in force by its date, as the next payment's always
    # has. Every later row takes the readjustments recorded ahead, so the whole
    # contract's applies, with no rebuild per row.
    first_due = add_months(schedule[0].due_date, start)
    first_tolerance = max(_PAYOFF_TOLERANCE, _last_rounding(schedule, first_due, method, rate))
    later_tolerance = max(_PAYOFF_TOLERANCE, _last_rounding(schedule, last.due_date, method, rate))

    rows: list[Installment] = []
    balance = actual_balance
    for index in range(start, start + _MAX_PROJECTION_MONTHS):
        if index < len(schedule):
            template = schedule[index]
            ahead = [r for r in template.readjustments if r.date > today] if index == start else template.readjustments
            balance = _cents(balance * _factor(ahead))
        else:
            # Past the term the last regular amount goes on, with the
            # readjustments of the last installment kept in it.
            template = replace(
                last,
                number=index + 1,
                due_date=add_months(schedule[0].due_date, index),
                readjusted_by=None,
                readjustments=(),
                contract_amount_before=_cents(last.contract_amount_before * _factor(last.readjustments)),
            )
        amount = _cents(template.contract_amount_before * _factor(template.readjustments))
        tolerance = first_tolerance if index == start else later_tolerance
        row = _next_payment_at_balance(template, amount, balance, method, rate, tolerance)
        if row is None:
            return rows, False
        rows.append(row)
        balance = row.balance
        if balance <= 0:
            return rows, True
    return rows, False


def project_payments_between_with_reason(
    schedule: list[Installment],
    *,
    starting_balance: Decimal,
    balance_date: date,
    today: date,
    method: str,
    rate: Decimal,
) -> tuple[list[Installment], Optional[str]]:
    """Like `project_payments_between`, also returning why projection stopped early or empty."""
    if not schedule or starting_balance <= 0 or balance_date >= today:
        return [], "no_due_dates"
    start = sum(1 for row in schedule if row.due_date <= balance_date)
    # Past the term, the rows go on from the first due date strictly after
    # balance_date, not from the month right after the term, which may lie
    # long before balance_date.
    if start >= len(schedule):
        months_ahead = (
            (balance_date.year - schedule[0].due_date.year) * 12
            + (balance_date.month - schedule[0].due_date.month)
        )
        start = max(start, months_ahead)
        while add_months(schedule[0].due_date, start) <= balance_date:
            start += 1
    last = schedule[-1]
    first_due = add_months(schedule[0].due_date, start)
    if first_due > today:
        return [], "no_due_dates"
    first_tolerance = max(_PAYOFF_TOLERANCE, _last_rounding(schedule, first_due, method, rate))
    later_tolerance = max(_PAYOFF_TOLERANCE, _last_rounding(schedule, last.due_date, method, rate))

    rows: list[Installment] = []
    balance = Decimal(starting_balance)
    stopped_below_interest = False
    for index in range(start, start + _MAX_PROJECTION_MONTHS):
        due_date = add_months(schedule[0].due_date, index)
        if due_date > today:
            break
        prev_balance = balance
        applied_readjustments: tuple[Readjustment, ...] = ()
        readjusted_by: Optional[Decimal] = None
        if index < len(schedule):
            template = schedule[index]
            ahead = (
                [r for r in template.readjustments if r.date > balance_date]
                if index == start
                else list(template.readjustments)
            )
            factor = _factor(ahead)
            if factor != 1:
                readjusted_by = _readjusted_percent(factor)
                balance = _cents(balance * factor)
            applied_readjustments = tuple(ahead)
        else:
            template = replace(
                last,
                number=index + 1,
                due_date=due_date,
                readjusted_by=None,
                readjustments=(),
                contract_amount_before=_cents(last.contract_amount_before * _factor(last.readjustments)),
            )
        amount = _cents(template.contract_amount_before * _factor(template.readjustments))
        tolerance = first_tolerance if index == start else later_tolerance
        row = _next_payment_at_balance(template, amount, balance, method, rate, tolerance)
        if row is None:
            stopped_below_interest = True
            break
        rows.append(
            replace(
                row,
                balance_before=prev_balance,
                readjusted_by=readjusted_by,
                readjustments=applied_readjustments,
            )
        )
        balance = row.balance
        if balance <= 0:
            break
    if stopped_below_interest:
        return rows, "payment_below_interest"
    if (
        balance > 0
        and len(rows) == _MAX_PROJECTION_MONTHS
        and add_months(schedule[0].due_date, start + _MAX_PROJECTION_MONTHS) <= today
    ):
        return rows, "projection_limit"
    if not rows:
        return rows, "no_due_dates"
    return rows, None


def project_payments_between(
    schedule: list[Installment],
    *,
    starting_balance: Decimal,
    balance_date: date,
    today: date,
    method: str,
    rate: Decimal,
) -> list[Installment]:
    """Projected installments due after `balance_date` and on or before `today`.

    Starts from `starting_balance` (the actual debt on `balance_date`),
    applies each installment's contract payment and any readjustment dated
    after `balance_date`, and stops once `today` is passed, the debt reaches
    zero, or the contract payment no longer covers interest.
    """
    rows, _reason = project_payments_between_with_reason(
        schedule,
        starting_balance=starting_balance,
        balance_date=balance_date,
        today=today,
        method=method,
        rate=rate,
    )
    return rows


def readjustment_deltas(
    balance: Decimal,
    readjustments: Sequence[Readjustment],
) -> list[tuple[date, Decimal]]:
    """Per-readjustment debt deltas on their effective dates.

    Walks `readjustments` in chronological order from `balance`, recording the
    step change on each readjustment's own date. Any rounding difference
    between stepping one by one and applying the combined factor is absorbed by
    the final readjustment so the ending balance equals
    `_cents(balance * _factor(readjustments))`.
    """
    if not readjustments or balance <= 0:
        return []
    ordered = sorted(readjustments, key=lambda r: r.date)
    target = _cents(Decimal(balance) * _factor(ordered))
    steps: list[tuple[date, Decimal]] = []
    running = Decimal(balance)
    for idx, readjustment in enumerate(ordered):
        if idx == len(ordered) - 1:
            next_balance = target
        else:
            next_balance = _cents(
                running * (Decimal(1) + Decimal(readjustment.percent) / 100)
            )
        delta = next_balance - running
        if delta != Decimal("0.00"):
            steps.append((readjustment.date, delta))
        running = next_balance
    return steps


def in_force_readjustments(
    schedule: list[Installment],
    *,
    balance: Decimal,
    balance_date: date,
    today: date,
    after_due_date: Optional[date] = None,
) -> list[tuple[date, Decimal]]:
    """Per-date debt deltas from unapplied readjustments in (`balance_date`, `today`].

    Normally (`after_due_date` omitted), every installment due on or before
    `today` has already been projected, so only readjustments attached to the
    next upcoming installment (`due_date > today`) remain unapplied.

    When projection halted early on a payment-below-interest coverage check,
    pass `after_due_date` (the last projected installment's due date, or
    `balance_date` if none were projected) so every effective readjustment on
    unprojected installments (`due_date > after_due_date`) with
    `balance_date < r.date <= today` is preserved on its effective date.
    """
    if not schedule or balance <= 0 or balance_date >= today:
        return []
    cutoff = today if after_due_date is None else after_due_date
    in_force = [
        r
        for row in schedule
        if row.due_date > cutoff
        for r in row.readjustments
        if balance_date < r.date <= today
    ]
    return readjustment_deltas(balance, in_force)


def summarize(
    schedule: list[Installment],
    *,
    actual_balance: Decimal,
    today: date,
    method: str,
    rate: Decimal,
) -> LoanSummary:
    due = [row for row in schedule if row.due_date < today]
    upcoming = [row for row in schedule if row.due_date >= today]
    current = upcoming[0] if upcoming else schedule[-1]
    # The readjustments in force today, without the ones dated after it, which
    # the real balance cannot hold yet.
    in_force = _factor([readjustment for readjustment in current.readjustments if readjustment.date <= today])
    scheduled_balance = _cents(current.balance_before * in_force) if upcoming else current.balance
    paid_off = actual_balance <= 0

    rows: list[Installment] = []
    finished = False
    if not paid_off:
        rows, finished = _rows_at_balance(schedule, len(due), actual_balance, method, rate, today)
    projected = rows if finished else []

    return LoanSummary(
        payments_due=len(due),
        remaining_payments=len(upcoming),
        next_payment=upcoming[0] if upcoming and not paid_off else None,
        scheduled_balance=scheduled_balance,
        ahead_by=scheduled_balance - actual_balance,
        total_interest=sum((row.interest for row in schedule), Decimal("0")),
        total_paid=sum((row.payment for row in schedule), Decimal("0")),
        payoff_date=schedule[-1].due_date,
        projected_payoff_date=projected[-1].due_date if projected else None,
        paid_off=paid_off,
        # Past the term the contract has no next installment, but the first
        # at-pace row is still what the balance asks next.
        projected_next_payment=rows[0] if rows else None,
        projected_remaining_payments=len(projected) if projected else None,
        projected_remaining_interest=sum((row.interest for row in projected), Decimal("0")) if projected else None,
        projected_installments=tuple(projected),
    )
