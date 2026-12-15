"""How a fixed-income holding's unit value grows between two days (ADR 0094).

A model is a fixed annual rate, or a percentage of an index (CDI, SELIC,
IPCA) plus an annual rate on top. Interest accrues on Brazilian business days
(252 a year), as these instruments are priced. Everything here is pure: the
index values a growth needs are passed in, read by
``app/providers/index_rates.py``, which also lists the indexes (``INDEXES``).

The index convention, the one the banks' own balances follow:

* **CDI, SELIC**: daily rates, in percent a day, dated by the day they start
  to pay (the overnight from that day to the next business day). A business
  day earns the rate dated the business day before it.
* **IPCA**: monthly rates, in percent a month, applied one month late: each
  business day of a month earns that month's share of the previous month's
  IPCA, spread evenly over the month's business days.

A rate is in force from its date until the next one, for at most
``DAILY_CARRY`` or ``MONTHLY_CARRY``: an index publishes the day or the month
after it applies, so the days just before today use the last one published.
A day further from any published rate has no growth.

All arithmetic is ``Decimal``, at a working precision well above the
columns' own.
"""

from __future__ import annotations

import bisect
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation, localcontext
from functools import lru_cache
from typing import Literal, Optional

from app.providers.index_rates import INDEXES

Kind = Literal["fixed", "indexed"]

BUSINESS_DAYS_A_YEAR = 252
# How long a published rate stands in for the ones not published yet.
DAILY_CARRY = timedelta(days=7)
MONTHLY_CARRY = 2  # months
# The IPCA a month earns is the one published for this many months before it.
IPCA_LAG_MONTHS = 1

# Bounds a model's numbers must keep (percent).
MAX_RATE = Decimal(1000)
MIN_RATE = Decimal(-99)

_HUNDRED = Decimal(100)
_WORKING_PRECISION = 40


@dataclass(frozen=True)
class AccrualModel:
    kind: Kind
    # Percent a year: the whole rate when fixed, the rate on top of the index
    # when indexed.
    annual_rate: Decimal = Decimal(0)
    index: Optional[str] = None
    # Percent of the index.
    index_percent: Decimal = _HUNDRED

    def validated(self) -> "AccrualModel":
        """This model, or ValueError when its shape or numbers are out of bounds."""
        if self.kind == "fixed":
            if self.index is not None:
                raise ValueError("a fixed rate takes no index")
        elif self.kind == "indexed":
            if self.index not in INDEXES:
                raise ValueError(f"index must be one of {', '.join(INDEXES)}")
            if not 0 < self.index_percent <= MAX_RATE:
                raise ValueError("index_percent must be above 0 and at most 1000")
        else:
            raise ValueError("kind must be 'fixed' or 'indexed'")
        if not MIN_RATE <= self.annual_rate <= MAX_RATE:
            raise ValueError("annual_rate must be between -99 and 1000")
        return self


# --- Brazilian national calendar ------------------------------------------------


def _easter(year: int) -> date:
    """Easter Sunday (Gregorian, anonymous algorithm)."""
    a = year % 19
    b, c = divmod(year, 100)
    d, e = divmod(b, 4)
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = divmod(c, 4)
    m = (32 + 2 * e + 2 * i - h - k) % 7
    n = (a + 11 * h + 22 * m) // 451
    month, day = divmod(h + m - 7 * n + 114, 31)
    return date(year, month, day + 1)


@lru_cache(maxsize=None)
def br_holidays(year: int) -> frozenset[date]:
    """National holidays in ``year``: the days the interbank market is closed."""
    easter = _easter(year)
    days = {
        date(year, 1, 1),
        easter - timedelta(days=48),  # Carnival Monday
        easter - timedelta(days=47),  # Carnival Tuesday
        easter - timedelta(days=2),  # Good Friday
        date(year, 4, 21),
        date(year, 5, 1),
        easter + timedelta(days=60),  # Corpus Christi
        date(year, 9, 7),
        date(year, 10, 12),
        date(year, 11, 2),
        date(year, 11, 15),
        date(year, 12, 25),
    }
    if year >= 2024:  # Black Consciousness Day, national from 2024 (Law 14.759/2023).
        days.add(date(year, 11, 20))
    return frozenset(days)


def is_br_business_day(day: date) -> bool:
    return day.weekday() < 5 and day not in br_holidays(day.year)


def br_business_days(start: date, end: date) -> Iterator[date]:
    """The business days in ``(start, end]``, in order."""
    day = start + timedelta(days=1)
    while day <= end:
        if is_br_business_day(day):
            yield day
        day += timedelta(days=1)


def prev_br_business_day(day: date) -> date:
    """The last business day strictly before ``day``."""
    day -= timedelta(days=1)
    while not is_br_business_day(day):
        day -= timedelta(days=1)
    return day


@lru_cache(maxsize=None)
def _business_days_in_month(year: int, month: int) -> int:
    first = date(year, month, 1)
    return sum(1 for _ in br_business_days(first - timedelta(days=1), _month_end(first)))


def _month_end(first: date) -> date:
    following = date(first.year + first.month // 12, first.month % 12 + 1, 1)
    return following - timedelta(days=1)


def _months_back(first: date, months: int) -> date:
    index = first.year * 12 + first.month - 1 - months
    return date(index // 12, index % 12 + 1, 1)


# --- Index rates ------------------------------------------------------------------


class _InForce:
    """The rate in force on a day: the last one published on or before it,
    within the carry. Monthly rates are keyed by the first of their month."""

    def __init__(self, rates: Mapping[date, Decimal], monthly: bool) -> None:
        self._monthly = monthly
        self._days = sorted(rates)
        self._rates = [rates[d] for d in self._days]

    def on(self, day: date) -> Optional[Decimal]:
        index = bisect.bisect_right(self._days, day) - 1
        if index < 0:
            return None
        published = self._days[index]
        if self._monthly:
            if _months_back(day.replace(day=1), MONTHLY_CARRY) > published:
                return None
        elif day - published > DAILY_CARRY:
            return None
        return self._rates[index]


# --- Growth -----------------------------------------------------------------------


def _root(base: Decimal, degree: int) -> Optional[Decimal]:
    """``base ** (1 / degree)``, or None when it has none."""
    if base <= 0:
        return None
    if base == 1:
        return Decimal(1)
    return (base.ln() / degree).exp()


def growth_by_day(
    model: AccrualModel,
    start: date,
    end: date,
    rates: Optional[Mapping[date, Decimal]] = None,
) -> Optional[dict[date, Decimal]]:
    """The unit value's growth from the end of ``start`` to the end of each
    business day in ``(start, end]``, or None when an index rate it needs is
    missing (or the growth would turn negative).

    ``rates`` holds the index's published rates in percent: by day for a
    daily index, by the first of the month for a monthly one. A day that is
    not a business day grows nothing; it keeps the business day before it.
    """
    out: dict[date, Decimal] = {}
    # Money put in on a day the market is closed starts earning on the next
    # business day: that day only receives it.
    while not is_br_business_day(start):
        start += timedelta(days=1)
    with localcontext() as ctx:
        ctx.prec = _WORKING_PRECISION
        try:
            # The fixed rate, or the rate on top of the index, per business day.
            on_top = _root(1 + model.annual_rate / _HUNDRED, BUSINESS_DAYS_A_YEAR)
            if on_top is None:
                return None
            share = model.index_percent / _HUNDRED
            frequency = INDEXES.get(model.index or "") if model.kind == "indexed" else None
            in_force = _InForce(rates or {}, monthly=frequency == "monthly") if frequency else None
            # A monthly index's daily factor is the same all month.
            month_factor: dict[date, Optional[Decimal]] = {}
            growth = Decimal(1)
            for day in br_business_days(start, end):
                factor = on_top
                if in_force is not None and frequency == "daily":
                    rate = in_force.on(prev_br_business_day(day))
                    if rate is None:
                        return None
                    factor *= 1 + rate / _HUNDRED * share
                elif in_force is not None:
                    month = day.replace(day=1)
                    if month not in month_factor:
                        # One month late: this month earns the previous month's IPCA.
                        rate = in_force.on(_months_back(month, IPCA_LAG_MONTHS))
                        month_factor[month] = (
                            None
                            if rate is None
                            else _root(1 + rate / _HUNDRED * share, _business_days_in_month(month.year, month.month))
                        )
                    monthly = month_factor[month]
                    if monthly is None:
                        return None
                    factor *= monthly
                growth *= factor
                if growth <= 0:
                    return None
                out[day] = +growth
        except (InvalidOperation, ArithmeticError):
            return None
    return out


def growth_on(by_day: Mapping[date, Decimal], start: date, day: date) -> Decimal:
    """The growth ``growth_by_day`` gives for ``day``: that of the last
    business day on or before it, 1 on ``start`` and before."""
    while day > start:
        if day in by_day:
            return by_day[day]
        day -= timedelta(days=1)
    return Decimal(1)


# --- What a connection says -------------------------------------------------------------


def _number(value: object) -> Optional[Decimal]:
    """A provider's number, or None when it is absent or unreadable."""
    if value is None or isinstance(value, bool) or (isinstance(value, str) and not value.strip()):
        return None
    try:
        number = Decimal(str(value).strip())
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def model_from_pluggy(metadata: Optional[Mapping]) -> Optional[AccrualModel]:
    """The model a Pluggy holding's own terms state, else None.

    Reads ``rateType`` (the index), ``rate`` (percent of the index) and
    ``fixedAnnualRate`` (the fixed rate, or the rate on top of the index)::

        rateType CDI or SELIC, rate p, fixedAnnualRate s   → p% of the index + s% a year
        rateType IPCA, fixedAnnualRate s                    → IPCA + s% a year
        no rateType (or PRE), fixedAnnualRate r              → r% a year

    Anything else (another index, a contradiction) is left to the person.
    """
    if not isinstance(metadata, Mapping):
        return None
    rate_type = str(metadata.get("rateType") or "").strip().upper()
    rate = _number(metadata.get("rate"))
    on_top = _number(metadata.get("fixedAnnualRate"))
    model: Optional[AccrualModel] = None
    if rate_type in ("CDI", "SELIC"):
        if rate is not None and rate > 0:
            model = AccrualModel("indexed", annual_rate=on_top or Decimal(0), index=rate_type, index_percent=rate)
    elif rate_type == "IPCA":
        if rate is None or rate in (0, _HUNDRED):
            model = AccrualModel("indexed", annual_rate=on_top or Decimal(0), index="IPCA")
    elif rate_type in ("", "PRE", "PREFIXADO"):
        if (rate is None or rate == 0) and on_top is not None and on_top > 0:
            model = AccrualModel("fixed", annual_rate=on_top)
    if model is None:
        return None
    try:
        return model.validated()
    except ValueError:
        return None
