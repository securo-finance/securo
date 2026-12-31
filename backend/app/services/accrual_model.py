"""How a fixed-income holding's unit value grows between two days (ADR 0112).

A holding grows at a rate a year, alone or on top of a percentage of an index
(``AccrualRate``). Everything here is pure: the index rates a growth needs are
passed in, read by ``app/providers/index_rates.py``.

Which days earn, how many make a year and how an index applies are Brazil's
convention, since the holdings synced today are Brazilian, and the banks' own
balances follow it. The days are the two constants below, an index is its own
entry (``INDEXES``), and ``growth_by_day`` applies them:

* The days Brazilian banks open earn, 252 a year.
* **CDI, SELIC**: rates a day. A business day earns the rate dated the
  business day before it.
* **IPCA**: rates a month, one month late. Each business day of a month earns
  an even share of the previous month's. The months are the calendar's, the
  ones the index is published for, not the workspace's (ADR 0105).
"""

from __future__ import annotations

import bisect
from collections.abc import Collection, Mapping
from datetime import date, timedelta
from decimal import Decimal
from functools import lru_cache
from typing import Optional

from app.providers.base import AccrualRate
from app.providers.index_rates import INDEXES
from app.services.business_days import is_banking_day, next_banking_day, previous_banking_day
from app.services.loan_schedule import add_months

# The days that earn are this calendar's banking days (`business_days`).
CALENDAR = "BR"
DAYS_A_YEAR = 252


@lru_cache(maxsize=256)
def _days_that_earn(month: date) -> int:
    """How many days of the calendar month starting on ``month`` earn."""
    days = (add_months(month, 1) - month).days
    return sum(is_banking_day(month + timedelta(days=n), CALENDAR) for n in range(days))


def growth_by_day(
    rate: AccrualRate, start: date, end: date, published: Optional[Mapping[date, Decimal]] = None,
    also: Collection[date] = (),
) -> Optional[list[tuple[date, Decimal]]]:
    """How many times its value on ``start`` a unit is worth on ``start`` and
    on each banking day after it, or closed day in ``also``, up to ``end``;
    None when an index rate it needs is missing.

    ``published`` holds the index's rates in percent, a monthly one's by the
    first of its month. Money put in on a day the banks are closed only
    arrives on the next day they open, so it earns from the day after that.
    """
    index = INDEXES[rate.index] if rate.index else None
    published = published or {}
    published_days = sorted(published)
    # The fixed rate, or the one on top of the index, for a day that earns.
    on_top = (1 + rate.annual_rate / 100) ** (Decimal(1) / DAYS_A_YEAR)

    def earned(day: date) -> Optional[Decimal]:
        """What ``day`` makes of a unit. An index's rate for it may not be out
        yet: the last one published before stands in, for as long as it can."""
        if index is None:
            return on_top
        month = date(day.year, day.month, 1)
        if index.monthly:
            applies = add_months(month, -index.months_late)
        else:
            applies = previous_banking_day(day - timedelta(days=1), CALENDAR)
        at = bisect.bisect_right(published_days, applies) - 1
        if at < 0 or applies - published_days[at] > index.carry:
            return None
        growth = 1 + published[published_days[at]] / 100 * rate.index_percent / 100
        if growth <= 0:
            return None
        return on_top * (growth ** (Decimal(1) / _days_that_earn(month)) if index.monthly else growth)

    growth = Decimal(1)
    out = [(start, growth)]
    arrived = next_banking_day(start, CALENDAR)
    for offset in range(1, (end - start).days + 1):
        day = start + timedelta(days=offset)
        if not is_banking_day(day, CALENDAR):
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
