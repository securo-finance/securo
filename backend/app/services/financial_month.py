"""The financial month: the span a workspace groups and totals as one month.

Pure date arithmetic, no database (ADR 0094). A workspace stores a rule; this
module turns the rule into spans. Every service that groups money by month
calls it instead of deriving boundaries inline, so they cannot drift apart.
`frontend/src/lib/financial-month.ts` mirrors it; both run the cases in
`frontend/src/lib/financial-month-cases.json`.

A financial month is identified by its *key*, a `YYYY-MM` string. A fixed
day up to 15 is keyed by its start month, 16 or later by the next month. Under
the default rule (all fields null) the key is the calendar month and the span
is that month.
"""

from __future__ import annotations

import calendar
import uuid
from dataclasses import dataclass
from datetime import date, timedelta
from types import SimpleNamespace
from typing import Any, Literal, Optional, Protocol, cast

from sqlalchemy import ColumnElement, and_, case, func, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.workspace import Workspace
from app.services.business_days import next_banking_day, previous_banking_day

Mode = Literal["fixed_day", "first_working_day", "last_working_day"]


@dataclass(frozen=True)
class FinancialMonthRule:
    mode: Mode = "fixed_day"
    day: int = 1
    #: Move a start that falls on a day money does not move back to the banking
    #: day before it: weekends always, and the holidays of `holiday_calendar`.
    shift_to_banking_day: bool = False
    #: A country (``FI``) or country and subdivision (``BR-SP``) whose public
    #: holidays count as days money does not move, like weekends. None: weekends only.
    holiday_calendar: Optional[str] = None


DEFAULT_RULE = FinancialMonthRule()


@dataclass(frozen=True)
class FinancialMonth:
    key: str
    start: date
    end: date


class _HasRule(Protocol):
    financial_month_mode: Optional[str]
    financial_month_day: Optional[int]
    financial_month_shift_to_banking_day: Optional[bool]
    financial_month_holiday_calendar: Optional[str]


def rule_for(workspace: _HasRule) -> FinancialMonthRule:
    """The rule stored on a workspace; null columns mean the calendar month."""
    mode = workspace.financial_month_mode
    if mode is None:
        return DEFAULT_RULE
    if mode == "fixed_day":
        shift = bool(workspace.financial_month_shift_to_banking_day)
        return FinancialMonthRule(
            "fixed_day",
            workspace.financial_month_day or 1,
            shift,
            # Unused without a shift, and kept it would make day 1 differ from DEFAULT_RULE.
            workspace.financial_month_holiday_calendar if shift else None,
        )
    return FinancialMonthRule(cast(Mode, mode), holiday_calendar=workspace.financial_month_holiday_calendar)


def _add_months(year: int, month: int, delta: int) -> tuple[int, int]:
    index = year * 12 + (month - 1) + delta
    return index // 12, index % 12 + 1


def _key(year: int, month: int) -> str:
    return f"{year:04d}-{month:02d}"


def _parse_key(key: str) -> tuple[int, int]:
    year, month = key.split("-")
    return int(year), int(month)


def _back_to_banking_day(rule: FinancialMonthRule, d: date) -> date:
    """`d` itself when money moves on it, else the banking day before it."""
    return previous_banking_day(d, rule.holiday_calendar)


def _starts_in_next_key_month(rule: FinancialMonthRule) -> bool:
    """Whether a financial month starting in calendar month M is keyed M + 1.

    Decided by the configured rule, never the shifted date, so a shift
    cannot change a key.
    """
    if rule.mode == "last_working_day":
        return True
    if rule.mode == "first_working_day":
        return False
    return rule.day >= 16


def _start_in(rule: FinancialMonthRule, year: int, month: int) -> date:
    """The start of the financial month that begins in calendar month M."""
    last = calendar.monthrange(year, month)[1]
    if rule.mode == "first_working_day":
        return next_banking_day(date(year, month, 1), rule.holiday_calendar)
    if rule.mode == "last_working_day":
        return previous_banking_day(date(year, month, last), rule.holiday_calendar)
    d = date(year, month, min(rule.day, last))
    return _back_to_banking_day(rule, d) if rule.shift_to_banking_day else d


def _by_start_month(rule: FinancialMonthRule, year: int, month: int) -> FinancialMonth:
    start = _start_in(rule, year, month)
    ny, nm = _add_months(year, month, 1)
    end = _start_in(rule, ny, nm) - timedelta(days=1)
    ky, km = _add_months(year, month, 1 if _starts_in_next_key_month(rule) else 0)
    return FinancialMonth(_key(ky, km), start, end)


class MonthOutOfRange(ValueError):
    """A month whose span would start or end outside the years a date can hold."""


def span_of_key(rule: FinancialMonthRule, key: str) -> FinancialMonth:
    """The financial month with this key."""
    year, month = _parse_key(key)
    if _starts_in_next_key_month(rule):
        year, month = _add_months(year, month, -1)
    try:
        return _by_start_month(rule, year, month)
    except (ValueError, OverflowError) as exc:
        raise MonthOutOfRange(f"Month {key} is outside the supported dates") from exc


def month_of(rule: FinancialMonthRule, d: date) -> FinancialMonth:
    """The financial month containing a date."""
    # A shift can pull the next month's start into this calendar
    # month, so look one month ahead before looking back.
    try:
        for delta in (1, 0, -1):
            year, month = _add_months(d.year, d.month, delta)
            # A start past the last date there is cannot be at or before `d`.
            if year <= date.max.year and _start_in(rule, year, month) <= d:
                return _by_start_month(rule, year, month)
    except (ValueError, OverflowError) as exc:
        raise MonthOutOfRange(f"The month of {d} is outside the supported dates") from exc
    raise AssertionError("unreachable: a start always falls within a month of d")


def months_between(rule: FinancialMonthRule, first: date, last: date) -> list[FinancialMonth]:
    """Every financial month touching [first, last], oldest first."""
    if last < first:
        return []
    out = [month_of(rule, first)]
    while out[-1].end < last:
        out.append(month_of(rule, out[-1].end + timedelta(days=1)))
    return out


def shift_key(key: str, delta: int) -> str:
    """The key `delta` financial months after (or before) this one."""
    year, month = _add_months(*_parse_key(key), delta)
    return _key(year, month)


def key_expression(
    rule: FinancialMonthRule,
    date_col: Any,
    first: date,
    last: date,
    unit: Literal["month", "year"] = "month",
) -> ColumnElement[Any]:
    """SQL giving the financial month key of `date_col`, for grouping rows.

    With `unit="year"` it gives the key's year instead, so the buckets are the
    financial months keyed January to December.

    `first` and `last` bound the dates the query reads; a row outside them has
    no key. Under the default rule this is `to_char(date_col, 'YYYY-MM')`.
    Otherwise it is a CASE with one branch per financial month in the window,
    its values written into the SQL: PostgreSQL has to see the same expression
    in SELECT and GROUP BY, and two sets of bound parameters are not the same.
    """
    width = 7 if unit == "month" else 4
    calendar_key = func.to_char(date_col, "YYYY-MM" if unit == "month" else "YYYY")
    # Before the months are listed: under the default rule the window does not
    # matter, and may reach the last year a date can hold.
    if rule == DEFAULT_RULE:
        return calendar_key
    months = months_between(rule, first, last)
    if not months:
        return calendar_key
    return case(
        *(
            (
                and_(
                    date_col >= literal(m.start, literal_execute=True),
                    date_col <= literal(m.end, literal_execute=True),
                ),
                literal(m.key[:width], literal_execute=True),
            )
            for m in months
        )
    )


def window_starts(rule: FinancialMonthRule, first_year: int, last_year: int) -> tuple[str, list[date]]:
    """The financial months touching [Jan 1 first_year, Dec 31 last_year], compactly.

    Financial months tile and their keys follow each other, so the first key
    and the start dates give every key, start and end: the end is the day
    before the next start. This is what the frontend reads in place of
    repeating the rule (including its holiday calendar) in TypeScript. The list
    ends with the start of the month after the window, which is the last
    month's end plus one.
    """
    months = months_between(rule, date(first_year, 1, 1), date(last_year, 12, 31))
    return months[0].key, [m.start for m in months] + [months[-1].end + timedelta(days=1)]


# --- Reading the rule for a workspace -------------------------------------
# Kept here, below the pure arithmetic, so services need one import.


async def load_rule(session: AsyncSession, workspace_id: uuid.UUID) -> FinancialMonthRule:
    """The rule of a workspace; the calendar month when none is set."""
    row = (
        await session.execute(
            select(
                Workspace.financial_month_mode,
                Workspace.financial_month_day,
                Workspace.financial_month_shift_to_banking_day,
                Workspace.financial_month_holiday_calendar,
            ).where(Workspace.id == workspace_id)
        )
    ).one_or_none()
    if row is None:
        return DEFAULT_RULE
    return rule_for(
        SimpleNamespace(
            financial_month_mode=row[0],
            financial_month_day=row[1],
            financial_month_shift_to_banking_day=row[2],
            financial_month_holiday_calendar=row[3],
        )
    )


def resolve(rule: FinancialMonthRule, month: Optional[date], today: date) -> FinancialMonth:
    """The financial month with `month`'s key, or the one containing `today`."""
    if month is None:
        return month_of(rule, today)
    return span_of_key(rule, _key(month.year, month.month))


async def span_for(
    session: AsyncSession, workspace_id: uuid.UUID, month: Optional[date], today: date
) -> FinancialMonth:
    """The financial month with `month`'s key, or the one containing `today`.

    `month` is any date in the key's calendar month (the API's `month`
    parameter). Under the default rule this is exactly the calendar month.
    """
    return resolve(await load_rule(session, workspace_id), month, today)


def key_date(span: FinancialMonth) -> date:
    """The first of the key's calendar month: how `Budget.month` stores a key."""
    year, month = _parse_key(span.key)
    return date(year, month, 1)


async def month_range(
    session: AsyncSession, workspace_id: uuid.UUID, month: Optional[date], today: date
) -> tuple[date, date]:
    """(start, end) of that financial month, end exclusive."""
    span = await span_for(session, workspace_id, month, today)
    return span.start, span.end + timedelta(days=1)
