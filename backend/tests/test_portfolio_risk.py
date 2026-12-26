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
    # Three days are reported as they are, not compounded into a year.
    assert metrics.annualized_return is None
    assert metrics.sharpe is None


def test_two_returns_in_a_week_have_no_annualized_return():
    # The observed window of a three-month view with two valuations: 9.09%
    # over a week used to read as a yearly rate of +109% or far more.
    start = date(2026, 11, 24)
    series = [
        (start, 0.0),
        (start + timedelta(days=3), 4.0),
        (start + timedelta(days=7), 9.09),
    ]

    metrics = risk_for_cumulative_series(series)

    assert metrics is not None
    assert metrics.observations == 2
    assert metrics.annualized_return is None
    assert metrics.annualized_volatility is not None
    assert metrics.max_drawdown == pytest.approx(0.0)


def test_a_steep_short_series_does_not_compound_into_a_huge_rate():
    start = date(2026, 11, 29)
    series = [
        (start, 0.0),
        (start + timedelta(days=1), 50.0),
        (start + timedelta(days=2), 125.0),
    ]

    metrics = risk_for_cumulative_series(series)

    assert metrics is not None
    assert metrics.annualized_return is None


def test_a_sparse_irregular_series_is_annualized_by_calendar_time():
    # Valuations on 29 Feb 2024, two in between, 31 Mar 2025 and today: four
    # returns over 2.76 years. A rounded frequency of one a year read that as
    # four years (2.4% a year); a 10% gain over 2.76 years is ~3.5% a year.
    first = date(2024, 2, 29)
    last = date(2026, 12, 1)
    series = [
        (first, 0.0),
        (date(2024, 8, 30), 3.0),
        (date(2024, 12, 31), -1.0),
        (date(2025, 3, 31), 10.0),
        (last, 10.0),
    ]

    metrics = risk_for_cumulative_series(series)

    assert metrics is not None
    assert metrics.observations == 4
    elapsed = (last - first).days
    assert metrics.annualized_return == pytest.approx(1.10 ** (365.25 / elapsed) - 1)
    assert metrics.annualized_return == pytest.approx(0.035, abs=5e-4)


def test_a_benchmark_ending_a_day_before_the_window_end_counts_the_whole_window():
    # 1Y view: the window runs a full year to today, while the benchmark's
    # last close was yesterday, 364 days after the window start.
    window_start = date(2025, 12, 2)
    window_end = window_start + timedelta(days=365)
    closes = [
        (window_start + timedelta(days=index), index * 8.44 / 364)
        for index in range(365)
    ]
    assert closes[-1][0] == window_end - timedelta(days=1)

    to_last_close = risk_for_cumulative_series(closes)
    over_window = risk_for_cumulative_series(closes, window_end=window_end)

    assert to_last_close is not None and to_last_close.annualized_return is None
    assert over_window is not None
    assert over_window.annualized_return == pytest.approx(1.0844 ** (365.25 / 365) - 1)
    # Only the annualization uses the window: the observed returns are the same.
    assert over_window.observations == to_last_close.observations
    assert over_window.annualized_volatility == pytest.approx(to_last_close.annualized_volatility)


def test_a_window_end_before_the_last_observation_does_not_shorten_it():
    series = _series([0.0, *[10.0 * index / 400 for index in range(1, 401)]])

    metrics = risk_for_cumulative_series(series, window_end=series[100][0])

    assert metrics is not None
    assert metrics.annualized_return == pytest.approx(1.10 ** (365.25 / 400) - 1)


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
    elapsed = (series[-1][0] - series[0][0]).days
    assert metrics.annualized_return == pytest.approx(1.01 ** (60 * 365.25 / elapsed) - 1)
    # A smooth 1%-per-month line has no dispersion, so the ratios stay undefined.
    assert metrics.annualized_volatility == pytest.approx(0.0)
    assert metrics.sharpe is None
