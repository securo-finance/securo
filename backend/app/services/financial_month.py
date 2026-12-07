"""The financial month: the span a workspace groups and totals as one month.

Pure date arithmetic, no database (ADR 0086). A workspace stores a rule; this
module turns the rule into spans. Every service that groups money by month
calls it instead of deriving boundaries inline, so they cannot drift apart.
`frontend/src/lib/financial-month.ts` mirrors it; both run the cases in
`frontend/src/lib/financial-month-cases.json`.

A financial month is identified by its *key*, a `YYYY-MM` string naming the
calendar month that holds most of its days. Under the default rule (all
fields null) the key is the calendar month and the span is that month.
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Literal, Optional, Protocol

from sqlalchemy import ColumnElement, and_, case, func, literal

Mode = Literal["fixed_day"]


@dataclass(frozen=True)
class FinancialMonthRule:
    mode: Mode = "fixed_day"
    day: int = 1
    shift_to_banking_day: bool = False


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


def rule_for(workspace: _HasRule) -> FinancialMonthRule:
    """The rule stored on a workspace; null columns mean the calendar month."""
    if workspace.financial_month_mode is None:
        return DEFAULT_RULE
    return FinancialMonthRule(
        "fixed_day",
        workspace.financial_month_day or 1,
        bool(workspace.financial_month_shift_to_banking_day),
    )


def _add_months(year: int, month: int, delta: int) -> tuple[int, int]:
    index = year * 12 + (month - 1) + delta
    return index // 12, index % 12 + 1


def _key(year: int, month: int) -> str:
    return f"{year:04d}-{month:02d}"


def _parse_key(key: str) -> tuple[int, int]:
    year, month = key.split("-")
    return int(year), int(month)


def _back_to_friday(d: date) -> date:
    # Saturday is 5, Sunday is 6.
    return d - timedelta(days=max(d.weekday() - 4, 0))


def _starts_in_next_key_month(rule: FinancialMonthRule) -> bool:
    """Whether a financial month starting in calendar month M is keyed M + 1.

    Decided by the configured day, never the shifted date, so a weekend shift
    cannot change a key.
    """
    return rule.day >= 16


def _start_in(rule: FinancialMonthRule, year: int, month: int) -> date:
    """The start of the financial month that begins in calendar month M."""
    d = date(year, month, min(rule.day, calendar.monthrange(year, month)[1]))
    return _back_to_friday(d) if rule.shift_to_banking_day else d


def _by_start_month(rule: FinancialMonthRule, year: int, month: int) -> FinancialMonth:
    start = _start_in(rule, year, month)
    ny, nm = _add_months(year, month, 1)
    end = _start_in(rule, ny, nm) - timedelta(days=1)
    ky, km = _add_months(year, month, 1 if _starts_in_next_key_month(rule) else 0)
    return FinancialMonth(_key(ky, km), start, end)


def span_of_key(rule: FinancialMonthRule, key: str) -> FinancialMonth:
    """The financial month with this key."""
    year, month = _parse_key(key)
    if _starts_in_next_key_month(rule):
        year, month = _add_months(year, month, -1)
    return _by_start_month(rule, year, month)


def month_of(rule: FinancialMonthRule, d: date) -> FinancialMonth:
    """The financial month containing a date."""
    # A weekend shift can pull the next month's start into this calendar
    # month, so look one month ahead before looking back.
    for delta in (1, 0, -1):
        year, month = _add_months(d.year, d.month, delta)
        if _start_in(rule, year, month) <= d:
            return _by_start_month(rule, year, month)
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
    rule: FinancialMonthRule, date_col: Any, first: date, last: date
) -> ColumnElement[Any]:
    """SQL giving the financial month key of `date_col`, for grouping rows.

    `first` and `last` bound the dates the query reads; a row outside them has
    no key. Under the default rule this is `to_char(date_col, 'YYYY-MM')`.
    Otherwise it is a CASE with one branch per financial month in the window,
    its values written into the SQL: PostgreSQL has to see the same expression
    in SELECT and GROUP BY, and two sets of bound parameters are not the same.
    """
    months = months_between(rule, first, last)
    if rule == DEFAULT_RULE or not months:
        return func.to_char(date_col, "YYYY-MM")
    return case(
        *(
            (
                and_(
                    date_col >= literal(m.start, literal_execute=True),
                    date_col <= literal(m.end, literal_execute=True),
                ),
                literal(m.key, literal_execute=True),
            )
            for m in months
        )
    )
