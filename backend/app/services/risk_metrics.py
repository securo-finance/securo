"""Risk statistics for a daily, flow-adjusted portfolio series.

The Performance tab (#1096) already builds a daily time-weighted return index
per scope and a daily price series per benchmark. This module turns either
series into the numbers a user compares: how much the value moved
(volatility), how deep it fell (drawdown), and whether the return paid for
that risk (Sharpe, Sortino, Calmar).

Conventions:

* values are daily index levels (``1.0`` at the start of the window) or any
  positive daily series such as an adjusted price; returns are simple, not
  log returns, so a time-weighted return index maps directly.
* there are 252 periods per year by default, because Yahoo, the B3 index and
  the portfolio series are trading-day series. A calendar-daily series passes
  ``365``.
* the risk-free rate is annual and converted with
  ``(1 + rf) ** (1 / periods_per_year) - 1``. The caller decides where it
  comes from; zero is the default and the Índice DI is the natural CDI proxy
  once the performance tab exposes it.
* ratios with an undefined denominator are ``None``, never zero. A Sharpe of
  zero means "no excess return"; it does not mean "no volatility to divide
  by". The same holds for Sortino without downside days and Calmar without a
  drawdown.
* drawdowns are negative fractions from the running peak: a 10% fall is
  ``-0.10``.
* annualized return needs at least two observed returns spread over at least
  a year, and is compounded over the elapsed calendar time when the caller
  knows it. A shorter window is not raised to a yearly rate: two returns in a
  week can compound into +109%, or into a number with dozens of digits. Calmar
  divides that rate, so it needs the same year. Sharpe, Sortino and Calmar
  also need at least 60 returns: one strong month can turn into a Sortino
  above 9.

The module is deliberately free of database, HTTP and clock access so the
math is unit-tested on its own and reused by the API, the MCP server and any
later report.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from statistics import fmean, stdev
from typing import Optional, Sequence

DEFAULT_PERIODS_PER_YEAR = 252

MIN_ANNUALIZED_RETURN_OBSERVATIONS = 2

#: A return over less than a year is reported as is, never compounded into a
#: yearly rate (the GIPS rule). Over a few days that compounding turns a 10%
#: move into hundreds of percent, or into an overflow with dozens of digits.
MIN_ANNUALIZED_RETURN_DAYS = 365

DAYS_PER_YEAR = 365.25

#: Annualized risk-adjusted ratios need enough observations to be stable.
#: With one month of daily returns, a strong rally can annualize into a Calmar
#: above 30 or a Sortino above 9. Volatility and drawdown remain available on
#: shorter windows because they describe the observations themselves rather
#: than extrapolating them into an annual rate.
MIN_RATIO_OBSERVATIONS = 60

#: Below this, daily deviation is floating-point noise from a perfectly smooth
#: series, and dividing by it produces ratios like 3e14.
ZERO_DEVIATION_EPSILON = 1e-12


class RiskMetricsError(ValueError):
    """A series that cannot produce risk statistics was passed in."""


@dataclass(frozen=True)
class RiskMetrics:
    """Risk statistics for one window.

    ``observations`` counts the daily returns, so a series of ``n`` values
    reports ``n - 1`` observations. ``None`` marks a statistic the window
    cannot define, such as volatility from a single return.
    """

    observations: int
    annualized_return: Optional[float]
    annualized_volatility: Optional[float]
    max_drawdown: Optional[float]
    current_drawdown: Optional[float]
    sharpe: Optional[float]
    sortino: Optional[float]
    calmar: Optional[float]


def _validated(values: Sequence[float], periods_per_year: int) -> list[float]:
    if isinstance(periods_per_year, bool) or not isinstance(periods_per_year, int):
        raise RiskMetricsError("periods_per_year must be an integer")
    if periods_per_year < 1:
        raise RiskMetricsError("periods_per_year must be at least 1")
    cleaned: list[float] = []
    for position, value in enumerate(values):
        try:
            number = float(value)
        except (TypeError, ValueError) as exc:
            raise RiskMetricsError(f"value at position {position} is not a number") from exc
        if not math.isfinite(number):
            raise RiskMetricsError(f"value at position {position} is not finite")
        if number <= 0:
            raise RiskMetricsError(
                f"value at position {position} must be greater than zero"
            )
        cleaned.append(number)
    if len(cleaned) < 2:
        raise RiskMetricsError("at least two values are needed for any statistic")
    return cleaned


def simple_daily_returns(values: Sequence[float]) -> list[float]:
    """Daily simple returns between consecutive positive values."""

    cleaned = _validated(values, DEFAULT_PERIODS_PER_YEAR)
    return _finite_returns(
        [cleaned[i] / cleaned[i - 1] - 1 for i in range(1, len(cleaned))]
    )


def drawdown_series(values: Sequence[float]) -> list[float]:
    """Drawdown of each value from the running peak, as a negative fraction."""

    cleaned = _validated(values, DEFAULT_PERIODS_PER_YEAR)
    peak = cleaned[0]
    drawdowns: list[float] = []
    for value in cleaned:
        peak = max(peak, value)
        drawdowns.append(value / peak - 1)
    return drawdowns


def _finite_returns(returns: list[float]) -> list[float]:
    """Reject derived returns that overflowed to infinity or NaN."""

    for position, value in enumerate(returns):
        if not math.isfinite(value):
            raise RiskMetricsError(
                f"derived return at position {position} is not finite"
            )
    return returns


def _annualized_return(
    cleaned: list[float],
    periods_per_year: int,
    elapsed_days: Optional[float],
) -> Optional[float]:
    if len(cleaned) - 1 < MIN_ANNUALIZED_RETURN_OBSERVATIONS:
        return None
    # The calendar time between the first and last value is the honest length
    # of a sparse series; counting its periods against a rounded frequency
    # misstates it (four returns over 2.76 years read as four years).
    if elapsed_days is None:
        elapsed_days = (len(cleaned) - 1) / periods_per_year * DAYS_PER_YEAR
    if elapsed_days < MIN_ANNUALIZED_RETURN_DAYS:
        return None
    try:
        return (cleaned[-1] / cleaned[0]) ** (DAYS_PER_YEAR / elapsed_days) - 1
    except OverflowError:
        return None


def _finite_statistic(name: str, value: Optional[float]) -> Optional[float]:
    """Reject a statistic that overflowed despite finite input values."""

    if value is not None and not math.isfinite(value):
        raise RiskMetricsError(f"{name} is not finite")
    return value


def compute_risk_metrics(
    values: Sequence[float],
    *,
    periods_per_year: int = DEFAULT_PERIODS_PER_YEAR,
    risk_free_rate: float = 0.0,
    minimum_acceptable_return: float = 0.0,
    elapsed_days: Optional[float] = None,
) -> RiskMetrics:
    """Risk statistics for a daily series of positive values.

    ``values`` are index levels (or adjusted prices) ordered oldest first. The
    first value anchors the window: its own return is not part of the series.
    ``elapsed_days`` is the calendar time from the first to the last value;
    without it the window length is inferred from ``periods_per_year``.

    Raises :class:`RiskMetricsError` for a non-positive, non-finite or too
    short series, and for rates that cannot be converted to a daily figure.
    """

    cleaned = _validated(values, periods_per_year)
    for name, rate in (
        ("risk_free_rate", risk_free_rate),
        ("minimum_acceptable_return", minimum_acceptable_return),
    ):
        try:
            number = float(rate)
        except (TypeError, ValueError) as exc:
            raise RiskMetricsError(f"{name} is not a number") from exc
        if not math.isfinite(number):
            raise RiskMetricsError(f"{name} is not finite")
        if number <= -1:
            raise RiskMetricsError(f"{name} must be greater than -1")
        if name == "risk_free_rate":
            risk_free_rate = number
        else:
            minimum_acceptable_return = number

    returns = _finite_returns(
        [cleaned[i] / cleaned[i - 1] - 1 for i in range(1, len(cleaned))]
    )
    drawdowns = drawdown_series(cleaned)
    scale = math.sqrt(periods_per_year)
    if elapsed_days is not None:
        try:
            elapsed_days = float(elapsed_days)
        except (TypeError, ValueError) as exc:
            raise RiskMetricsError("elapsed_days is not a number") from exc
        if not math.isfinite(elapsed_days) or elapsed_days <= 0:
            raise RiskMetricsError("elapsed_days must be a positive number")
    annualized_return = _annualized_return(cleaned, periods_per_year, elapsed_days)
    annualized_return = _finite_statistic("annualized return", annualized_return)
    max_drawdown = min(drawdowns)
    current_drawdown = drawdowns[-1]
    _finite_statistic("maximum drawdown", max_drawdown)
    _finite_statistic("current drawdown", current_drawdown)

    volatility: Optional[float] = None
    sharpe: Optional[float] = None
    sortino: Optional[float] = None
    calmar: Optional[float] = None

    if len(returns) >= 2:
        daily_volatility = stdev(returns)
        volatility = _finite_statistic("annualized volatility", daily_volatility * scale)
    if len(returns) >= MIN_RATIO_OBSERVATIONS:
        daily_risk_free = (1 + risk_free_rate) ** (1 / periods_per_year) - 1
        excess_mean = fmean(returns) - daily_risk_free
        if daily_volatility > ZERO_DEVIATION_EPSILON:
            sharpe = _finite_statistic(
                "Sharpe ratio",
                excess_mean / daily_volatility * scale,
            )

        daily_mar = (1 + minimum_acceptable_return) ** (1 / periods_per_year) - 1
        downside_values = [min(0.0, value - daily_mar) for value in returns]
        downside = math.hypot(*downside_values) / math.sqrt(len(downside_values))
        if downside > ZERO_DEVIATION_EPSILON:
            sortino = _finite_statistic(
                "Sortino ratio",
                (fmean(returns) - daily_mar) / downside * scale,
            )

    if (
        len(returns) >= MIN_RATIO_OBSERVATIONS
        and max_drawdown < 0
        and annualized_return is not None
    ):
        calmar = _finite_statistic(
            "Calmar ratio",
            annualized_return / abs(max_drawdown),
        )

    return RiskMetrics(
        observations=len(returns),
        annualized_return=annualized_return,
        annualized_volatility=volatility,
        max_drawdown=max_drawdown,
        current_drawdown=current_drawdown,
        sharpe=sharpe,
        sortino=sortino,
        calmar=calmar,
    )
