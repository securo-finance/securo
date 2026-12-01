"""Adapter tests: performance series to risk metrics."""

from datetime import date, timedelta

import pytest

from app.services.portfolio_risk import risk_for_cumulative_series


def _series(cumulative_returns):
    start = date(2026, 1, 2)
    return [(start + timedelta(days=index), value) for index, value in enumerate(cumulative_returns)]


def test_a_cumulative_series_becomes_the_index_levels():
    metrics = risk_for_cumulative_series(_series([0.0, 10.0, -1.0, 8.9]))

    assert metrics is not None
    assert metrics.observations == 3
    assert metrics.max_drawdown == pytest.approx(-0.10)
    assert metrics.annualized_volatility is not None
    assert metrics.annualized_return == pytest.approx((1.089) ** (365 / 3) - 1)
    assert metrics.sharpe is None


def test_a_single_observation_has_no_risk_metrics():
    assert risk_for_cumulative_series(_series([0.0])) is None
    assert risk_for_cumulative_series([]) is None


def test_a_series_that_is_not_a_valid_index_returns_none():
    assert risk_for_cumulative_series(_series([0.0, -150.0, -20.0])) is None


def test_a_total_loss_has_no_risk_metrics():
    assert risk_for_cumulative_series(_series([0.0, -100.0, 0.0])) is None


def test_a_series_without_elapsed_time_has_no_risk_metrics():
    point = date(2026, 1, 2)
    assert risk_for_cumulative_series([(point, 0.0), (point, 10.0)]) is None


def test_risk_free_rate_is_passed_through():
    cumulative = [0.0, *[0.2 * (index % 5 - 2) for index in range(1, 61)]]
    series = _series(cumulative)

    without_rf = risk_for_cumulative_series(series)
    with_rf = risk_for_cumulative_series(series, risk_free_rate=0.10)

    assert without_rf is not None and with_rf is not None
    assert with_rf.sharpe is not None and without_rf.sharpe is not None
    assert with_rf.sharpe < without_rf.sharpe


def test_a_monthly_series_is_not_annualized_as_if_it_were_daily():
    # 61 monthly points over five years: the effective periods per year is 12,
    # not 252.
    start = date(2021, 11, 20)
    series = [
        (start, 0.0),
        *(
            (start + timedelta(days=30 * month), (1.01**month - 1) * 100)
            for month in range(1, 61)
        ),
    ]

    metrics = risk_for_cumulative_series(series)

    assert metrics is not None
    assert metrics.observations == 60
    assert metrics.annualized_return == pytest.approx(1.01**12 - 1, rel=2e-3)
    # A smooth 1%-per-month line has no dispersion, so the ratios stay undefined.
    assert metrics.annualized_volatility == pytest.approx(0.0)
    assert metrics.sharpe is None
