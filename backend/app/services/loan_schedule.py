"""Loan payment schedule computed from the contract terms, on read.

Nothing here writes to the ledger. The schedule is what the contract says,
the account's transactions are what actually happened, and the summary
compares the two (ahead or behind, projected payoff from the real balance).
"""

import calendar
from collections.abc import Sequence
from dataclasses import dataclass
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
    # What the contract fixes for this installment: the payment (Price) or the
    # principal (SAC), readjusted, and the same amount before this
    # installment's readjustments. The last installment's own payment or
    # principal also absorbs the rounding of the ones before it; these do not.
    contract_amount: Decimal = Decimal("0")
    contract_amount_before: Decimal = Decimal("0")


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
                contract_amount=fixed_payment if method == "price" else fixed_principal,
                contract_amount_before=amount_before,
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


def _projected_payoff(
    contract_amount: Decimal,
    actual_balance: Decimal,
    start: date,
    method: str,
    rate: Decimal,
) -> Optional[date]:
    """When the real balance reaches zero paying what the contract asks today.

    `contract_amount` is the payment (Price) or principal (SAC) in force today,
    readjusted, so the projection is in today's money and assumes no further
    readjustment.
    """
    if method == "sac":
        amortization = contract_amount
        if amortization <= 0:
            return None
        remaining = max(actual_balance - _PAYOFF_TOLERANCE, Decimal("0"))
        months = int((remaining / amortization).to_integral_value(rounding="ROUND_CEILING"))
        return add_months(start, max(months, 1) - 1)

    payment = contract_amount
    balance = actual_balance
    for month in range(_MAX_PROJECTION_MONTHS):
        interest = balance * rate
        if payment <= interest:
            return None  # the payment does not even cover the interest
        balance = balance + interest - payment
        if balance <= _PAYOFF_TOLERANCE:
            return add_months(start, month)
    return None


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
    original = schedule[0].balance + schedule[0].principal
    scheduled_balance = due[-1].balance if due else original
    paid_off = actual_balance <= 0

    projected = None
    if not paid_off:
        start = upcoming[0].due_date if upcoming else add_months(schedule[-1].due_date, 1)
        # The amount in force today: the next installment's, without the
        # readjustments dated after today, which the real balance cannot hold yet.
        current = upcoming[0] if upcoming else schedule[-1]
        amount = current.contract_amount
        if any(readjustment.date > today for readjustment in current.readjustments):
            in_force = [readjustment for readjustment in current.readjustments if readjustment.date <= today]
            amount = _cents(current.contract_amount_before * _factor(in_force))
        projected = _projected_payoff(amount, actual_balance, start, method, rate)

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
    )
