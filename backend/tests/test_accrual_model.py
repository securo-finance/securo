"""How a fixed-income holding's unit value grows (ADR 0112): pure rules."""

from dataclasses import replace
from datetime import date
from decimal import Decimal

from app.providers.base import AccrualRate
from app.providers.index_rates import INDEXES
from app.services import accrual_model
from app.services.accrual_model import CONVENTIONS, Convention, growth_by_day

D = Decimal
FIXED_15 = AccrualRate(D("15.05"))


def close(a: Decimal, b: Decimal, digits: int = 20) -> bool:
    return abs(a - b) < D(1).scaleb(-digits)


def test_a_fixed_rate_compounds_over_252_business_days_a_year():
    growth = growth_by_day(FIXED_15, "BR", date(2026, 1, 2), date(2027, 3, 1))
    assert growth is not None
    assert growth[0] == (date(2026, 1, 2), 1)
    assert close(growth[252][1], D("1.1505"))


def test_a_prefixed_cdb_grows_to_what_its_bank_reports():
    """Bought on 25 Aug at 1,000 a unit, 15.05% a year: on 25 Sep, 22 business
    days later (7 Sep is a holiday), its bank reported 1,012.31 a unit."""
    growth = growth_by_day(FIXED_15, "BR", date(2026, 8, 25), date(2026, 9, 25))
    assert growth is not None
    assert len(growth) == 1 + 22
    assert date(2026, 9, 7) not in dict(growth)
    assert growth[-1][0] == date(2026, 9, 25)
    assert round(1000 * growth[-1][1], 2) == D("1012.31")


def test_a_business_day_earns_the_daily_rate_dated_the_business_day_before_it():
    rates = {date(2026, 9, 4): D("0.05"), date(2026, 9, 8): D("0.06"), date(2026, 9, 9): D("0.07")}
    growth = growth_by_day(AccrualRate(index="CDI"), "BR", date(2026, 9, 4), date(2026, 9, 10), rates)
    assert growth is not None
    # Monday 7 Sep is a holiday: Tuesday earns Friday's rate.
    assert [day for day, _ in growth] == [date(2026, 9, 4), date(2026, 9, 8), date(2026, 9, 9), date(2026, 9, 10)]
    assert close(growth[-1][1], D("1.0005") * D("1.0006") * D("1.0007"))

    above = AccrualRate(D(1), "CDI", D(120))
    growth = growth_by_day(above, "BR", date(2026, 9, 4), date(2026, 9, 10), rates)
    assert growth is not None
    assert close(growth[-1][1], D("1.0006") * D("1.00072") * D("1.00084") * D("1.01") ** (D(3) / 252))


def test_the_last_published_rate_stands_in_for_a_week():
    cdi = AccrualRate(index="CDI")
    rates = {date(2026, 9, 1): D("0.05")}
    assert growth_by_day(cdi, "BR", date(2026, 9, 1), date(2026, 9, 9), rates) is not None
    # 10 Sep earns the rate dated 9 Sep: eight days past the last one published.
    assert growth_by_day(cdi, "BR", date(2026, 9, 1), date(2026, 9, 10), rates) is None
    # Nothing published before the first day: no growth to give.
    assert growth_by_day(cdi, "BR", date(2026, 9, 1), date(2026, 9, 2), {date(2026, 9, 2): D("0.05")}) is None


def test_the_ipca_applies_one_month_late_spread_over_the_month():
    rates = {date(2026, 9, 1): D("0.82"), date(2026, 10, 1): D("-0.32")}
    growth = growth_by_day(AccrualRate(index="IPCA"), "BR", date(2026, 9, 30), date(2026, 11, 30), rates)
    assert growth is not None
    # October's 21 business days earn September's IPCA, all of it, and November's 19 October's.
    assert len(growth) == 1 + 21 + 19
    by_day = dict(growth)
    assert close(by_day[date(2026, 10, 30)], D("1.0082"))
    assert close(by_day[date(2026, 11, 30)], D("1.0082") * D("0.9968"))
    # In even shares: the 15th is October's tenth.
    assert close(by_day[date(2026, 10, 15)], D("1.0082") ** (D(10) / 21))


def test_an_unpublished_ipca_carries_the_last_one_for_two_months():
    ipca = AccrualRate(D(6), "IPCA")
    rates = {date(2026, 9, 1): D("0.82")}
    # December earns November's, not published: September's stands in.
    assert growth_by_day(ipca, "BR", date(2026, 11, 30), date(2026, 12, 31), rates) is not None
    # January earns December's: September's is three months back.
    assert growth_by_day(ipca, "BR", date(2026, 12, 31), date(2027, 1, 29), rates) is None


def test_money_put_in_on_a_closed_day_starts_earning_after_the_next_business_day():
    growth = growth_by_day(AccrualRate(D(10)), "BR", date(2026, 8, 1), date(2026, 8, 5))  # a Saturday
    assert growth is not None
    assert growth[:2] == [(date(2026, 8, 1), 1), (date(2026, 8, 3), 1)]  # Monday: just received
    assert close(dict(growth)[date(2026, 8, 4)], D("1.1") ** (D(1) / 252))


def test_a_rate_that_would_leave_nothing_has_no_growth():
    wiped = {date(2026, 8, 1): D("-20")}
    assert growth_by_day(AccrualRate(index="IPCA", index_percent=D(500)), "BR", date(2026, 9, 1), date(2026, 9, 10), wiped) is None


def test_each_holding_grows_by_its_own_convention(monkeypatch):
    """Two countries side by side: Thanksgiving, Thursday 26 November 2026, is
    a holiday in the United States and not in Brazil."""
    monkeypatch.setitem(accrual_model.CONVENTIONS, "US", Convention(calendar="US", days_a_year=250))
    rate, start, end = AccrualRate(D(10)), date(2026, 11, 25), date(2026, 11, 27)
    brazilian, american = growth_by_day(rate, "BR", start, end), growth_by_day(rate, "US", start, end)
    assert brazilian is not None and american is not None
    assert [day.day for day, _ in brazilian] == [25, 26, 27]
    assert [day.day for day, _ in american] == [25, 27]
    assert close(brazilian[-1][1], D("1.1") ** (D(2) / 252))
    assert close(american[-1][1], D("1.1") ** (D(1) / 250))


def test_closed_days_are_the_holdings_own_calendars(monkeypatch):
    """Thanksgiving, Thursday 26 November 2026: closed in the United States only."""
    monkeypatch.setitem(accrual_model.CONVENTIONS, "US", Convention(calendar="US", days_a_year=250))
    monkeypatch.setitem(INDEXES, "SOFR", replace(INDEXES["CDI"], convention="US"))
    rates = {date(2026, 11, 24): D("0.05"), date(2026, 11, 25): D("0.06"), date(2026, 11, 26): D("0.99")}
    growth = growth_by_day(AccrualRate(index="SOFR"), "US", date(2026, 11, 25), date(2026, 11, 27), rates)
    assert growth is not None
    # Friday earns Wednesday's rate, the last day its banks opened.
    assert close(growth[-1][1], D("1.0006"))

    # Money put in on that Thursday arrives on Friday and earns from Monday.
    growth = growth_by_day(AccrualRate(D(10)), "US", date(2026, 11, 26), date(2026, 11, 30))
    assert growth is not None
    assert growth[1] == (date(2026, 11, 27), 1)
    assert close(growth[2][1], D("1.1") ** (D(1) / 250))


def test_a_monthly_index_is_shared_out_over_the_days_of_its_own_calendar(monkeypatch):
    monkeypatch.setitem(accrual_model.CONVENTIONS, "US", Convention(calendar="US", days_a_year=250))
    monkeypatch.setitem(INDEXES, "US CPI", replace(INDEXES["IPCA"], convention="US"))
    rates = {date(2026, 12, 1): D("0.5")}
    # January 2027: New Year's Day is a holiday in both, the 18th in the United States.
    for index, convention, days in (("IPCA", "BR", 20), ("US CPI", "US", 19)):
        growth = growth_by_day(AccrualRate(index=index), convention, date(2026, 12, 31), date(2027, 1, 29), rates)
        assert growth is not None
        assert len(growth) == 1 + days
        assert close(growth[-1][1], D("1.005"))


def test_every_index_belongs_to_a_known_convention():
    assert {index.convention for index in INDEXES.values()} <= set(CONVENTIONS)
