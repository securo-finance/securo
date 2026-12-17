"""Loan payment schedule computed from the contract terms, on read.

Nothing here writes to the ledger. The schedule is what the contract says,
the account's transactions are what actually happened, and the summary
compares the two (ahead or behind, projected payoff from the real balance).
"""

import calendar
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Optional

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
    return value.quantize(_CENT, rounding=ROUND_HALF_UP)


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
            readjusted_by = ((factor - 1) * 100).quantize(Decimal("0.000001"))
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
                payment=interest + principal_part,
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
    # The interest those payments still carry, in today's money.
    projected_remaining_interest: Optional[Decimal] = None


def _projected_payments(
    contract_amount: Decimal,
    actual_balance: Decimal,
    method: str,
    rate: Decimal,
    payoff_tolerance: Decimal = _PAYOFF_TOLERANCE,
) -> Optional[tuple[int, Decimal]]:
    """How many payments take the real balance to zero at what the contract
    asks today, and the interest they carry.

    `contract_amount` is the payment (Price) or principal (SAC) in force today,
    readjusted, so the projection is in today's money and assumes no further
    readjustment. None when the payment does not even cover the interest, or
    when the payoff lies beyond `_MAX_PROJECTION_MONTHS`. Interest is rounded
    to cents each month, as `_next_payment_at_balance` rounds it. What is left
    within `payoff_tolerance` goes with the last payment, as the contract's last
    installment takes the rounding of the ones before it.
    """
    if method == "sac":
        amortization = contract_amount
        if amortization <= 0:
            return None
        remaining = max(actual_balance - payoff_tolerance, Decimal("0"))
        months = max(int((remaining / amortization).to_integral_value(rounding="ROUND_CEILING")), 1)
        # Bounded before the loop below, which runs once per month.
        if months > _MAX_PROJECTION_MONTHS:
            return None
        balance, interest_total = actual_balance, Decimal(0)
        for _ in range(months):
            interest_total += _cents(balance * rate)
            balance = max(balance - amortization, Decimal(0))
        return months, interest_total

    payment = contract_amount
    balance = actual_balance
    interest_total = Decimal(0)
    for month in range(_MAX_PROJECTION_MONTHS):
        interest = _cents(balance * rate)
        if payment <= interest:
            return None  # the payment does not even cover the interest
        interest_total += interest
        balance = balance + interest - payment
        if balance <= payoff_tolerance:
            return month + 1, interest_total
    return None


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
        payment=interest + principal,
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

    projected = None
    projected_payments = None
    projected_interest = None
    projected_next = None
    if not paid_off:
        start = upcoming[0].due_date if upcoming else add_months(schedule[-1].due_date, 1)
        amount = _cents(current.contract_amount_before * in_force)
        tolerance = max(_PAYOFF_TOLERANCE, _last_rounding(schedule, today, method, rate))
        at_pace = _projected_payments(amount, actual_balance, method, rate, tolerance)
        if at_pace is not None:
            projected_payments, projected_interest = at_pace
            projected = add_months(start, projected_payments - 1)
        if upcoming:
            # Every readjustment of the next installment applies by its due
            # date: to the payment it asks, and to the balance it accrues on.
            next_row = upcoming[0]
            ahead = [readjustment for readjustment in next_row.readjustments if readjustment.date > today]
            projected_next = _next_payment_at_balance(
                next_row,
                _cents(next_row.contract_amount_before * _factor(next_row.readjustments)),
                _cents(actual_balance * _factor(ahead)),
                method,
                rate,
                # Its readjustments run to its due date, and so does its rounding.
                max(_PAYOFF_TOLERANCE, _last_rounding(schedule, next_row.due_date, method, rate)),
            )

    return LoanSummary(
        payments_due=len(due),
        remaining_payments=len(upcoming),
        next_payment=upcoming[0] if upcoming and not paid_off else None,
        scheduled_balance=scheduled_balance,
        ahead_by=scheduled_balance - actual_balance,
        total_interest=sum((row.interest for row in schedule), Decimal("0")),
        total_paid=sum((row.payment for row in schedule), Decimal("0")),
        payoff_date=schedule[-1].due_date,
        projected_payoff_date=projected,
        paid_off=paid_off,
        projected_next_payment=projected_next,
        projected_remaining_payments=projected_payments,
        projected_remaining_interest=projected_interest,
    )
