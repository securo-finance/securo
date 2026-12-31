"""How a fixed-income holding's unit value grows between two days (ADR 0112).

A holding grows at a rate a year, alone or on top of a percentage of an index
(``AccrualRate``). Everything here is pure: the index rates a growth needs are
passed in, read by ``app/providers/index_rates.py``.

Which days earn and how many make a year is not the same everywhere, so a
provider says which ``Convention`` its holding follows, and an index
(``INDEXES``) which one it belongs to. ``growth_by_day`` applies them:

* The days banks open in the convention's calendar earn, so many a year:
  Brazil's banks count 252.
* **An index published by the day** (the CDI, the SELIC): a business day earns
  the rate dated the business day before it.
* **One published by the month** (the IPCA) applies ``months_late``. Each
  business day of a month earns an even share of that month's rate. The months
  are the calendar's, the ones the index is published for, not the
  workspace's (ADR 0105).
"""

from __future__ import annotations

import bisect
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from functools import lru_cache
from typing import Optional

from app.providers.base import AccrualRate
from app.providers.index_rates import INDEXES
from app.services.business_days import is_banking_day, next_banking_day, previous_banking_day
from app.services.loan_schedule import add_months


@dataclass(frozen=True)
class Convention:
    """How the banks behind a holding count its interest."""

    # The days that earn are this calendar's banking days (`business_days`).
    calendar: str
    days_a_year: int


CONVENTIONS = {"BR": Convention(calendar="BR", days_a_year=252)}


@lru_cache(maxsize=256)
def _days_that_earn(month: date, calendar: str) -> int:
    """How many days of the calendar month starting on ``month`` earn."""
    days = (add_months(month, 1) - month).days
    return sum(is_banking_day(month + timedelta(days=n), calendar) for n in range(days))


def growth_by_day(
    rate: AccrualRate, convention: str, start: date, end: date,
    published: Optional[Mapping[date, Decimal]] = None, also: Collection[date] = (),
) -> Optional[list[tuple[date, Decimal]]]:
    """How many times its value on ``start`` a unit is worth on ``start`` and
    on each banking day after it, or closed day in ``also``, up to ``end``;
    None when an index rate it needs is missing.

    ``published`` holds the index's rates in percent, a monthly one's by the
    first of its month. Money put in on a day the banks are closed only
    arrives on the next day they open, so it earns from the day after that.
    """
    calendar, days_a_year = CONVENTIONS[convention].calendar, CONVENTIONS[convention].days_a_year
    index = INDEXES[rate.index] if rate.index else None
    published = published or {}
    published_days = sorted(published)
    # The fixed rate, or the one on top of the index, for a day that earns.
    on_top = (1 + rate.annual_rate / 100) ** (Decimal(1) / days_a_year)

    def earned(day: date) -> Optional[Decimal]:
        """What ``day`` makes of a unit. An index's rate for it may not be out
        yet: the last one published before stands in, for as long as it can."""
        if index is None:
            return on_top
        month = date(day.year, day.month, 1)
        if index.monthly:
            applies = add_months(month, -index.months_late)
        else:
            applies = previous_banking_day(day - timedelta(days=1), calendar)
        at = bisect.bisect_right(published_days, applies) - 1
        if at < 0 or applies - published_days[at] > index.carry:
            return None
        growth = 1 + published[published_days[at]] / 100 * rate.index_percent / 100
        if growth <= 0:
            return None
        return on_top * (growth ** (Decimal(1) / _days_that_earn(month, calendar)) if index.monthly else growth)

    growth = Decimal(1)
    out = [(start, growth)]
    arrived = next_banking_day(start, calendar)
    for offset in range(1, (end - start).days + 1):
        day = start + timedelta(days=offset)
        if not is_banking_day(day, calendar):
            if day in also:
                out.append((day, growth))
            continue
        if day > arrived:
            factor = earned(day)
            if factor is None:
                return None
            growth *= factor
        out.append((day, growth))
    return out
