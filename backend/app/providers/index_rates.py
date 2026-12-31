"""Published index rates, for growing fixed income (ADR 0112).

The CDI, the SELIC and the IPCA come from the Central Bank of Brazil's SGS,
the service the Índice DI benchmark already reads (``benchmark.py``), through
the same two transports. They are read only when someone fills in a
fixed-income holding's days from its rate, and only while
``PERFORMANCE_BENCHMARKS_ENABLED`` is on: that switch already covers every
call to the Central Bank (ADR 0016, ADR 0025).

A year of a series is read at once and kept for an hour in the shared
market-data cache, so the holdings of every workspace filled in the same
session share it.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Optional

import httpx

from app.core.app_clock import app_today
from app.core.config import get_settings
from app.providers import market_data_guard
from app.providers.benchmark import (
    SGS_CDI,
    BenchmarkProviderError,
    DailyRateHistoryLoader,
    DailyRateSource,
    sgs_sources,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Index:
    """An index a fixed-income holding can follow: all it has of its own."""

    # Its series in the Central Bank's SGS, in percent.
    series: int
    # One rate a month, dated by the month, instead of one a business day.
    monthly: bool = False
    # How many months late a monthly rate applies.
    months_late: int = 0
    # How long the last rate published stands in for the ones not out yet.
    carry: timedelta = timedelta(days=7)


INDEXES = {
    "CDI": Index(series=SGS_CDI),
    "SELIC": Index(series=11),
    # Two months of carry: 62 days at most.
    "IPCA": Index(series=433, monthly=True, months_late=1, carry=timedelta(days=62)),
}

_CACHE_KIND = "sgs_rates_v1"
_CACHE_SECONDS = 60 * 60


class IndexRatesUnavailable(Exception):
    """No source answered for the index, or the instance does not ask them."""


def available_indexes() -> list[str]:
    """The indexes this instance reads: none with the switch off."""
    return list(INDEXES) if get_settings().performance_benchmarks_enabled else []


async def _read_year(
    name: str, year: int, sources: list[DailyRateSource], client: httpx.AsyncClient
) -> Optional[dict[str, str]]:
    """The index's rates in ``year`` up to today, from the first source that
    answers, as the cache keeps them; None when none does. That source then
    goes first, so one that hangs is waited for once and not every year."""
    first, last = date(year, 1, 1), min(date(year, 12, 31), app_today())
    for source in list(sources):
        try:
            rates = await DailyRateHistoryLoader.rates(source, client, first, last)
        except BenchmarkProviderError as exc:
            logger.warning("Index rates source %s failed for %s %s: %s", source.name, name, year, exc)
            continue
        sources.sort(key=lambda other: other is not source)
        return {day.isoformat(): str(rate) for day, rate in rates}
    return None


async def get_index_rates(
    name: str, start: date, end: date, *, client: Optional[httpx.AsyncClient] = None
) -> dict[date, Decimal]:
    """The index's published rates from ``start`` to ``end``, in percent.

    Raises IndexRatesUnavailable when a year it needs cannot be read, or the
    instance reads no index.
    """
    if name not in available_indexes():
        raise IndexRatesUnavailable(name)
    http = client or httpx.AsyncClient(timeout=20, follow_redirects=True)
    sources = list(sgs_sources(INDEXES[name].series, monthly=INDEXES[name].monthly))
    rates: dict[date, Decimal] = {}
    try:
        for year in range(start.year, min(end, app_today()).year + 1):
            found = await market_data_guard.cached(
                _CACHE_KIND,
                f"{INDEXES[name].series}:{year}",
                _CACHE_SECONDS,
                lambda year=year: _read_year(name, year, sources, http),
            )
            if found is None:
                raise IndexRatesUnavailable(name)
            rates.update({date.fromisoformat(day): Decimal(rate) for day, rate in found.items()})
    finally:
        if client is None:
            await http.aclose()
    return {day: rate for day, rate in rates.items() if start <= day <= end}
