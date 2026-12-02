"""Risk statistics for the Portfolio Performance series.

The performance service produces ``(date, cumulative return)`` series for the
portfolio and for every benchmark, all rebased to 0. The pure math lives in
``risk_metrics``; this module only converts a cumulative series into the index
levels it expects and keeps a short or broken series from failing the whole
response.
"""

from __future__ import annotations

from datetime import date
from typing import Optional, Sequence

from app.services.risk_metrics import RiskMetrics, RiskMetricsError, compute_risk_metrics


def risk_for_cumulative_series(
    series: Sequence[tuple[date, float]],
    *,
    risk_free_rate: float = 0.0,
    window_end: Optional[date] = None,
) -> Optional[RiskMetrics]:
    """Risk statistics for one performance series, or None when it cannot be measured.

    A benchmark that failed, or a portfolio with a single observation, yields
    None instead of an error: the Performance tab must keep showing the return
    curve even when a statistic is undefined.

    ``window_end`` is the end of the window the series measures, when it runs
    past the last observation: a benchmark's last close sits a day or more
    before the window end the portfolio reaches, and its value holds until
    then. The annualized return counts the window's own length, so a 1Y view
    is a year for the benchmark too.
    """

    if len(series) < 2:
        return None
    # The series is only as dense as the stored valuations: daily for a
    # market-priced holding, monthly for a CDB snapshot. Deriving the periods
    # per year from the dates keeps volatility and the ratios comparable
    # instead of assuming 252 and inflating a monthly series ninefold.
    observed_days = (series[-1][0] - series[0][0]).days
    if observed_days <= 0:
        return None
    observations = len(series) - 1
    periods_per_year = max(1, round(observations / (observed_days / 365.25)))
    elapsed_days = observed_days
    if window_end is not None:
        elapsed_days = max(observed_days, (window_end - series[0][0]).days)
    # The performance series carry percentage points (10.0 is 10%), while the
    # risk module works on index levels.
    values = [1.0 + cumulative / 100.0 for _, cumulative in series]
    try:
        return compute_risk_metrics(
            values,
            periods_per_year=periods_per_year,
            risk_free_rate=risk_free_rate,
            elapsed_days=elapsed_days,
        )
    except RiskMetricsError:
        return None
