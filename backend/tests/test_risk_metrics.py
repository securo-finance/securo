"""Unit tests for the pure risk statistics (issue #1669)."""

import math
from datetime import date, timedelta

import pytest

from app.services.risk_metrics import (
    DEFAULT_PERIODS_PER_YEAR,
    MIN_ANNUALIZED_RETURN_OBSERVATIONS,
    MIN_RATIO_OBSERVATIONS,
    RiskMetricsError,
    compute_risk_metrics,
    drawdown_series,
    simple_daily_returns,
)


def test_returns_are_simple_daily_changes():
    assert simple_daily_returns([100.0, 110.0, 99.0, 108.9]) == pytest.approx(
        [0.10, -0.10, 0.10]
    )


def test_drawdown_is_measured_from_the_running_peak():
    assert drawdown_series([100.0, 110.0, 99.0, 108.9]) == pytest.approx(
        [0.0, 0.0, -0.10, -0.01]
    )


def test_known_series_matches_hand_computed_statistics():
    values = [100.0, 110.0, 99.0, 108.9, 98.01, 107.811]
    returns = [0.10, -0.10, 0.10, -0.10, 0.10]
    daily_mean = sum(returns) / len(returns)
    daily_vol = math.sqrt(
        sum((value - daily_mean) ** 2 for value in returns) / (len(returns) - 1)
    )
    expected_volatility = daily_vol * math.sqrt(DEFAULT_PERIODS_PER_YEAR)
    metrics = compute_risk_metrics(values)

    assert metrics.observations == 5
    assert metrics.annualized_return == pytest.approx(
        (values[-1] / values[0]) ** (DEFAULT_PERIODS_PER_YEAR / len(returns)) - 1
    )
    assert metrics.annualized_volatility == pytest.approx(expected_volatility)
    # The second dip measures against the 110 peak, not the 108.9 one.
    assert metrics.max_drawdown == pytest.approx(98.01 / 110.0 - 1)
    assert metrics.current_drawdown == pytest.approx(107.811 / 110.0 - 1)
    assert metrics.sharpe is None
    assert metrics.sortino is None
    assert metrics.calmar is None


def test_ratios_use_the_full_hand_computed_series_at_the_minimum_sample():
    values = [100.0]
    returns = [0.01 if index % 2 == 0 else -0.005 for index in range(MIN_RATIO_OBSERVATIONS)]
    for value in returns:
        values.append(values[-1] * (1 + value))

    daily_mean = sum(returns) / len(returns)
    daily_vol = math.sqrt(
        sum((value - daily_mean) ** 2 for value in returns) / (len(returns) - 1)
    )
    annualized = (values[-1] / values[0]) ** (
        DEFAULT_PERIODS_PER_YEAR / len(returns)
    ) - 1
    downside = math.sqrt(sum(min(0.0, value) ** 2 for value in returns) / len(returns))
    peak = values[0]
    drawdowns = []
    for value in values:
        peak = max(peak, value)
        drawdowns.append(value / peak - 1)
    max_drawdown = min(drawdowns)

    metrics = compute_risk_metrics(values)

    assert metrics.observations == MIN_RATIO_OBSERVATIONS
    assert metrics.annualized_return == pytest.approx(annualized)
    assert metrics.sharpe == pytest.approx(
        daily_mean / daily_vol * math.sqrt(DEFAULT_PERIODS_PER_YEAR)
    )
    assert metrics.sortino == pytest.approx(
        daily_mean / downside * math.sqrt(DEFAULT_PERIODS_PER_YEAR)
    )
    if max_drawdown < 0:
        assert metrics.calmar == pytest.approx(annualized / abs(max_drawdown))
    else:
        assert metrics.calmar is None


def test_ratios_stay_undefined_one_observation_below_the_minimum():
    values = [100.0]
    for index in range(MIN_RATIO_OBSERVATIONS - 1):
        values.append(values[-1] * (1.001 if index % 3 else 0.999))

    metrics = compute_risk_metrics(values)

    assert metrics.observations == MIN_RATIO_OBSERVATIONS - 1
    assert metrics.annualized_volatility is not None
    assert metrics.max_drawdown is not None
    assert metrics.annualized_return is not None
    assert metrics.sharpe is None
    assert metrics.sortino is None
    assert metrics.calmar is None


def test_risk_free_rate_shifts_sharpe_but_not_volatility():
    values = [100.0]
    for index in range(MIN_RATIO_OBSERVATIONS):
        values.append(values[-1] * (1.002 if index % 3 else 0.999))
    without_rf = compute_risk_metrics(values)
    with_rf = compute_risk_metrics(values, risk_free_rate=0.10)

    assert with_rf.annualized_volatility == pytest.approx(without_rf.annualized_volatility)
    assert with_rf.sharpe is not None and without_rf.sharpe is not None
    assert with_rf.sharpe < without_rf.sharpe


def test_annual_rates_are_converted_to_the_daily_observation_period():
    values = [100.0]
    returns = [0.006 if index % 4 else -0.003 for index in range(MIN_RATIO_OBSERVATIONS)]
    for value in returns:
        values.append(values[-1] * (1 + value))
    risk_free_rate = 0.10
    minimum_acceptable_return = 0.02
    daily_risk_free = (1 + risk_free_rate) ** (1 / DEFAULT_PERIODS_PER_YEAR) - 1
    daily_mar = (1 + minimum_acceptable_return) ** (
        1 / DEFAULT_PERIODS_PER_YEAR
    ) - 1
    mean = sum(returns) / len(returns)
    volatility = math.sqrt(
        sum((value - mean) ** 2 for value in returns) / (len(returns) - 1)
    )
    downside = math.sqrt(
        sum(min(0.0, value - daily_mar) ** 2 for value in returns) / len(returns)
    )

    metrics = compute_risk_metrics(
        values,
        risk_free_rate=risk_free_rate,
        minimum_acceptable_return=minimum_acceptable_return,
    )

    assert metrics.sharpe == pytest.approx(
        (mean - daily_risk_free) / volatility * math.sqrt(DEFAULT_PERIODS_PER_YEAR)
    )
    assert metrics.sortino == pytest.approx(
        (mean - daily_mar) / downside * math.sqrt(DEFAULT_PERIODS_PER_YEAR)
    )


def test_sortino_uses_the_minimum_acceptable_return():
    values = [100.0]
    for index in range(MIN_RATIO_OBSERVATIONS):
        values.append(values[-1] * (1.003 if index % 4 else 0.998))
    stricter = compute_risk_metrics(values, minimum_acceptable_return=0.02)
    looser = compute_risk_metrics(values, minimum_acceptable_return=0.0)

    assert stricter.sortino is not None and looser.sortino is not None
    assert stricter.sortino < looser.sortino


def test_zero_volatility_leaves_the_ratios_undefined():
    metrics = compute_risk_metrics([100.0] * (MIN_RATIO_OBSERVATIONS + 1))

    assert metrics.observations == MIN_RATIO_OBSERVATIONS
    assert metrics.annualized_volatility == pytest.approx(0.0)
    assert metrics.max_drawdown == 0.0
    assert metrics.annualized_return == pytest.approx(0.0)
    assert metrics.sharpe is None
    assert metrics.sortino is None
    assert metrics.calmar is None


def test_a_window_without_losses_has_no_sortino():
    values = [100.0]
    for _ in range(MIN_RATIO_OBSERVATIONS):
        values.append(values[-1] * 1.001)
    metrics = compute_risk_metrics(values)

    assert metrics.observations == MIN_RATIO_OBSERVATIONS
    assert metrics.sortino is None
    assert metrics.sharpe is None
    assert metrics.max_drawdown == 0.0
    assert metrics.annualized_return is not None
    assert metrics.calmar is None


def test_two_values_report_drawdown_but_no_annualized_or_ratio_metrics():
    metrics = compute_risk_metrics([100.0, 110.0])

    assert metrics.observations == 1
    assert metrics.annualized_return is None
    assert metrics.annualized_volatility is None
    assert metrics.max_drawdown == pytest.approx(0.0)
    assert metrics.sharpe is None
    assert metrics.sortino is None
    assert metrics.calmar is None


def test_annualized_return_starts_at_two_observed_returns():
    values = [100.0, 101.0, 102.0]
    metrics = compute_risk_metrics(values)

    assert metrics.observations == MIN_ANNUALIZED_RETURN_OBSERVATIONS
    assert metrics.annualized_return == pytest.approx(
        (values[-1] / values[0]) ** (DEFAULT_PERIODS_PER_YEAR / 2) - 1
    )
    assert metrics.sharpe is None
    assert metrics.sortino is None


def test_periods_per_year_is_configurable_for_calendar_series():
    values = [100.0, 101.0, 100.5, 102.0]
    trading = compute_risk_metrics(values)
    calendar = compute_risk_metrics(values, periods_per_year=365)

    assert trading.annualized_volatility is not None
    assert calendar.annualized_volatility is not None
    assert calendar.annualized_volatility > trading.annualized_volatility


def test_a_real_performance_window_is_accepted():
    start = date(2026, 1, 2)
    values = [1.0]
    for _ in range(252):
        values.append(values[-1] * 1.0002)
        start += timedelta(days=1)

    metrics = compute_risk_metrics(values)

    assert metrics.observations == 252
    assert metrics.annualized_return is not None
    assert metrics.annualized_volatility == pytest.approx(0.0)


def test_overflowing_returns_are_rejected():
    with pytest.raises(RiskMetricsError):
        simple_daily_returns([1e-308, 1e308])
    with pytest.raises(RiskMetricsError):
        compute_risk_metrics([1e-308, 1e308, 1e308])


def test_overflowing_annualized_volatility_is_rejected():
    with pytest.raises(RiskMetricsError):
        compute_risk_metrics([1e-308, 1.0, 1.0])


@pytest.mark.parametrize(
    "values",
    [
        [],
        [100.0],
        [100.0, 0.0],
        [100.0, -5.0],
        [100.0, float("nan")],
        [100.0, float("inf")],
        [100.0, "not-a-number"],
    ],
)
def test_invalid_series_are_rejected(values):
    with pytest.raises(RiskMetricsError):
        compute_risk_metrics(values)


@pytest.mark.parametrize("periods", [0, -1, 2.5, True])
def test_invalid_periods_per_year_are_rejected(periods):
    with pytest.raises(RiskMetricsError):
        compute_risk_metrics([100.0, 101.0], periods_per_year=periods)


@pytest.mark.parametrize("name", ["risk_free_rate", "minimum_acceptable_return"])
@pytest.mark.parametrize("rate", [-1.0, float("nan"), float("inf")])
def test_invalid_rates_are_rejected(name, rate):
    with pytest.raises(RiskMetricsError):
        compute_risk_metrics([100.0, 101.0], **{name: rate})
