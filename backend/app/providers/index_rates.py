"""Published Brazilian index rates, for growing fixed income (ADR 0094).

The CDI, the SELIC and the IPCA come from the Central Bank of Brazil's SGS,
the service the Índice DI benchmark already reads (``benchmark.py``), through
the same two transports in the same order. They are read only when someone
fills in a fixed-income holding's days from its rate, and only while
``PERFORMANCE_BENCHMARKS_ENABLED`` is on: that switch already covers every
call to the Central Bank (ADR 0016, ADR 0025).

A year of a series is fetched at once and kept in the shared market-data
cache, so the holdings of every workspace filled in the same session share
it: a past year whose last rates are in for a week (it no longer changes),
any other for an hour (a rate is published each business day, and a year's
last ones in the next: December's IPCA in mid-January).
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Literal, Optional

import httpx

from app.core.app_clock import app_today
from app.core.config import get_settings
from app.providers import market_data_guard
from app.providers.benchmark import (
    BCB_SGS_SOAP_URL,
    BCB_SGS_URL,
    BenchmarkProviderError,
    DailyRateSource,
    SGSSoapRateSource,
)
logger = logging.getLogger(__name__)

# The indexes a fixed-income holding can follow, and how often each publishes.
INDEXES: dict[str, Literal["daily", "monthly"]] = {"CDI": "daily", "SELIC": "daily", "IPCA": "monthly"}
# SGS series of each index: daily percent for CDI and SELIC, monthly for IPCA.
SGS_SERIES = {"CDI": 12, "SELIC": 11, "IPCA": 433}

_CACHE_KIND = "sgs_rates_v1"
_PAST_YEAR_TTL = 7 * 24 * 60 * 60
_CURRENT_YEAR_TTL = 60 * 60


class IndexRatesDisabled(Exception):
    """The instance does not call the Central Bank (PERFORMANCE_BENCHMARKS_ENABLED)."""


class IndexRatesUnavailable(Exception):
    """No source answered for the index."""


def _sources(index: str) -> tuple[DailyRateSource, ...]:
    series = SGS_SERIES[index]
    monthly = INDEXES[index] == "monthly"
    return (
        SGSSoapRateSource(
            name="BCB SGS SOAP",
            url=BCB_SGS_SOAP_URL,
            series=series,
            date_field="DATA",
            rate_field="VALOR",
            # The SOAP service dates a monthly value by its month alone.
            date_format="%m/%Y" if monthly else "%d/%m/%Y",
        ),
        DailyRateSource(
            name="BCB SGS",
            url=BCB_SGS_URL.format(series=series),
            date_field="data",
            rate_field="valor",
            date_format="%d/%m/%Y",
            params={"formato": "json"},
            start_param="dataInicial",
            end_param="dataFinal",
        ),
    )


def _parse(source: DailyRateSource, rows: object, start: date, end: date, monthly: bool) -> dict[date, Decimal]:
    """The rows' rates by day (by the first of the month for a monthly series).
    Raises BenchmarkProviderError on anything that is not one."""
    if not isinstance(rows, list):
        raise BenchmarkProviderError(f"Unexpected answer from {source.name}")
    rates: dict[date, Decimal] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise BenchmarkProviderError(f"Invalid observation from {source.name}")
        try:
            day = datetime.strptime(str(row.get(source.date_field, "")).strip(), source.date_format or "%Y-%m-%d").date()
            rate = Decimal(str(row.get(source.rate_field)).strip().replace(",", "."))
        except (ValueError, InvalidOperation) as exc:
            raise BenchmarkProviderError(f"Invalid observation from {source.name}") from exc
        if monthly:
            day = day.replace(day=1)
        # A rate of -100% or less would wipe the value out: no index publishes one.
        if not rate.is_finite() or rate <= -100:
            raise BenchmarkProviderError(f"Invalid rate from {source.name}")
        if start <= day <= end:
            rates[day] = rate
    return rates


async def _fetch_year(index: str, year: int, client: httpx.AsyncClient) -> Optional[dict[date, Decimal]]:
    """The index's rates in ``year`` up to today, from the first source that
    answers; None when none does."""
    start = date(year, 1, 1)
    end = min(date(year, 12, 31), app_today())
    monthly = INDEXES[index] == "monthly"
    for source in _sources(index):
        try:
            rows = await source.rows(client, start, end)
            return _parse(source, rows, start, end, monthly)
        except (BenchmarkProviderError, httpx.HTTPError, ValueError) as exc:
            logger.warning("Index rates source %s failed for %s %s: %s", source.name, index, year, exc)
        except Exception as exc:  # an unreadable answer (XML) must not end the fill
            logger.warning("Index rates source %s failed for %s %s: %r", source.name, index, year, exc)
    return None


async def get_index_rates(
    index: str, start: date, end: date, *, client: Optional[httpx.AsyncClient] = None
) -> dict[date, Decimal]:
    """The index's published rates from ``start`` to ``end``, in percent.

    Raises IndexRatesDisabled when the instance does not call the Central
    Bank, and IndexRatesUnavailable when a year it needs cannot be read.
    """
    if index not in SGS_SERIES:
        raise ValueError(f"unknown index {index!r}")
    if not get_settings().performance_benchmarks_enabled:
        raise IndexRatesDisabled
    today = app_today()
    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=20, follow_redirects=True)
    rates: dict[date, Decimal] = {}
    try:
        for year in range(start.year, min(end, today).year + 1):
            key = f"{SGS_SERIES[index]}:{year}"
            cached = await market_data_guard.read(_CACHE_KIND, key)
            year_rates = _from_cache(cached)
            if year_rates is None:
                year_rates = await _fetch_year(index, year, http)
                if year_rates is None:
                    raise IndexRatesUnavailable(index)
                # An empty year is not kept: it is either not published yet or a bad answer.
                if year_rates:
                    complete = year < today.year and _complete(index, year, year_rates)
                    ttl = _PAST_YEAR_TTL if complete else _CURRENT_YEAR_TTL
                    await market_data_guard.write(
                        _CACHE_KIND, key, {d.isoformat(): str(r) for d, r in year_rates.items()}, ttl
                    )
            rates.update(year_rates)
    finally:
        if owns_client:
            await http.aclose()
    return {d: r for d, r in rates.items() if start <= d <= end}


def _complete(index: str, year: int, rates: dict[date, Decimal]) -> bool:
    """Whether a past year's last rates are in: December for a monthly
    series, the year's last week for a daily one."""
    if INDEXES[index] == "monthly":
        return date(year, 12, 1) in rates
    return max(rates) >= date(year, 12, 24)


def _from_cache(raw: object) -> Optional[dict[date, Decimal]]:
    """A cached year, or None for a miss or anything unreadable."""
    if not isinstance(raw, dict) or not raw:
        return None
    try:
        return {date.fromisoformat(d): Decimal(r) for d, r in raw.items()}
    except (TypeError, ValueError, InvalidOperation):
        return None
