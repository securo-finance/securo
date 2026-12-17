"""How a fixed-income holding's unit value grows (ADR 0094): pure rules."""

from datetime import date
from decimal import Decimal

import pytest

from app.services.accrual_model import (
    AccrualModel,
    br_business_days,
    growth_by_day,
    growth_on,
    is_br_business_day,
    model_from_pluggy,
)

D = Decimal
FIXED_15 = AccrualModel("fixed", annual_rate=D("15.05"))


def close(a: Decimal, b: Decimal, digits: int = 25) -> bool:
    return abs(a - b) < D(1).scaleb(-digits)


def test_the_calendar_closes_on_national_holidays():
    for holiday in (
        date(2026, 2, 16), date(2026, 2, 17),  # Carnival
        date(2026, 4, 3),  # Good Friday
        date(2026, 6, 4),  # Corpus Christi
        date(2026, 9, 7), date(2026, 10, 12), date(2026, 11, 2), date(2026, 11, 20), date(2026, 12, 25),
    ):
        assert not is_br_business_day(holiday), holiday
    assert not is_br_business_day(date(2026, 8, 29))  # a Saturday
    assert is_br_business_day(date(2026, 2, 18))  # Ash Wednesday opens
    # Black Consciousness Day became national in 2024.
    assert is_br_business_day(date(2023, 11, 20))


def test_a_fixed_rate_compounds_over_252_business_days_a_year():
    growth = growth_by_day(FIXED_15, date(2026, 1, 2), date(2027, 3, 1))
    assert growth is not None
    days = sorted(growth)
    assert close(growth[days[251]], D("1.1505"))


def test_a_prefixed_cdb_grows_to_what_its_bank_reports():
    """Bought on 25 Aug at 1,000 a unit, 15.05% a year: on 25 Sep, 22 business
    days later (7 Sep is a holiday), its bank reported 1,012.31 a unit."""
    growth = growth_by_day(FIXED_15, date(2026, 8, 25), date(2026, 9, 25))
    assert growth is not None
    assert len(list(br_business_days(date(2026, 8, 25), date(2026, 9, 25)))) == 22
    assert close(growth[date(2026, 9, 25)], (D("1.1505").ln() * 22 / 252).exp())
    assert round(1000 * growth[date(2026, 9, 25)], 2) == D("1012.31")


def test_a_business_day_earns_the_daily_rate_dated_the_business_day_before_it():
    rates = {date(2026, 9, 4): D("0.05"), date(2026, 9, 8): D("0.06"), date(2026, 9, 9): D("0.07")}
    cdi = AccrualModel("indexed", index="CDI")
    growth = growth_by_day(cdi, date(2026, 9, 4), date(2026, 9, 10), rates)
    assert growth is not None
    # Monday 7 Sep is a holiday: Tuesday earns Friday's rate.
    assert list(growth) == [date(2026, 9, 8), date(2026, 9, 9), date(2026, 9, 10)]
    assert close(growth[date(2026, 9, 10)], D("1.0005") * D("1.0006") * D("1.0007"))

    above = AccrualModel("indexed", index="CDI", index_percent=D("120"), annual_rate=D("1"))
    growth = growth_by_day(above, date(2026, 9, 4), date(2026, 9, 10), rates)
    assert growth is not None
    expected = D("1.0006") * D("1.00072") * D("1.00084") * (D("1.01").ln() * 3 / 252).exp()
    assert close(growth[date(2026, 9, 10)], expected)


def test_the_last_published_rate_stands_in_for_a_week():
    cdi = AccrualModel("indexed", index="CDI")
    rates = {date(2026, 9, 1): D("0.05")}
    assert growth_by_day(cdi, date(2026, 9, 1), date(2026, 9, 9), rates) is not None
    # 10 Sep earns the rate dated 9 Sep: eight days past the last one published.
    assert growth_by_day(cdi, date(2026, 9, 1), date(2026, 9, 10), rates) is None
    # Nothing published before the first day: no growth to give.
    assert growth_by_day(cdi, date(2026, 9, 1), date(2026, 9, 2), {date(2026, 9, 2): D("0.05")}) is None


def test_the_ipca_applies_one_month_late_spread_over_the_month():
    ipca = AccrualModel("indexed", index="IPCA", annual_rate=D("0"))
    rates = {date(2026, 8, 1): D("-0.32"), date(2026, 9, 1): D("0.82")}
    growth = growth_by_day(ipca, date(2026, 9, 30), date(2026, 10, 31), rates)
    assert growth is not None
    # October's 21 business days earn September's IPCA, all of it.
    assert len(growth) == 21
    assert close(growth[date(2026, 10, 30)], D("1.0082"))
    # Half of September's business days earn half of August's.
    growth = growth_by_day(ipca, date(2026, 9, 15), date(2026, 9, 30), rates)
    assert growth is not None
    days = len(growth)
    assert close(growth[date(2026, 9, 30)], (D("0.9968").ln() * days / 21).exp())


def test_an_unpublished_ipca_carries_the_last_one_for_two_months():
    ipca = AccrualModel("indexed", index="IPCA", annual_rate=D("6"))
    rates = {date(2026, 9, 1): D("0.82")}
    # December earns November's, not published: September's stands in.
    assert growth_by_day(ipca, date(2026, 11, 30), date(2026, 12, 31), rates) is not None
    # January earns December's: September's is three months back.
    assert growth_by_day(ipca, date(2026, 12, 31), date(2027, 1, 29), rates) is None


def test_money_put_in_on_a_closed_day_starts_earning_on_the_next_business_day():
    model = AccrualModel("fixed", annual_rate=D("10"))
    growth = growth_by_day(model, date(2026, 8, 1), date(2026, 8, 5))  # a Saturday
    assert growth is not None
    assert date(2026, 8, 3) not in growth
    assert growth_on(growth, date(2026, 8, 1), date(2026, 8, 3)) == 1
    assert close(growth[date(2026, 8, 4)], (D("1.1").ln() / 252).exp())


def test_a_closed_day_keeps_the_growth_of_the_business_day_before_it():
    growth = growth_by_day(FIXED_15, date(2026, 8, 25), date(2026, 9, 30))
    assert growth is not None
    assert growth_on(growth, date(2026, 8, 25), date(2026, 9, 27)) == growth[date(2026, 9, 25)]
    assert growth_on(growth, date(2026, 8, 25), date(2026, 8, 25)) == 1
    assert growth_on(growth, date(2026, 8, 25), date(2026, 8, 20)) == 1


@pytest.mark.parametrize(
    "metadata,expected",
    [
        ({"rate": "100", "rateType": "CDI", "fixedAnnualRate": "0"}, AccrualModel("indexed", D(0), "CDI", D(100))),
        ({"rate": 90, "rateType": "CDI", "fixedAnnualRate": 0}, AccrualModel("indexed", D(0), "CDI", D(90))),
        ({"rate": "102", "rateType": "CDI", "fixedAnnualRate": None}, AccrualModel("indexed", D(0), "CDI", D(102))),
        ({"rate": "100", "rateType": "CDI", "fixedAnnualRate": "1.5"}, AccrualModel("indexed", D("1.5"), "CDI", D(100))),
        ({"rate": "100", "rateType": "SELIC"}, AccrualModel("indexed", D(0), "SELIC", D(100))),
        ({"rate": "100", "rateType": "IPCA", "fixedAnnualRate": "8.7"}, AccrualModel("indexed", D("8.7"), "IPCA", D(100))),
        ({"rateType": "IPCA", "fixedAnnualRate": "6"}, AccrualModel("indexed", D(6), "IPCA", D(100))),
        ({"rate": "0", "rateType": None, "fixedAnnualRate": "15.05"}, AccrualModel("fixed", D("15.05"))),
        ({"rate": "0", "rateType": "", "fixedAnnualRate": "15.2"}, AccrualModel("fixed", D("15.2"))),
        # A Treasury IPCA+ reports its real rate as `rate`: not a percentage of the index.
        ({"rate": "8", "rateType": "IPCA"}, None),
        ({"rate": "100", "rateType": "IGPM", "fixedAnnualRate": "6"}, None),
        ({"rate": "0", "rateType": "CDI"}, None),
        ({"rate": "abc", "rateType": "CDI"}, None),
        ({"rateType": None, "fixedAnnualRate": None}, None),
        (None, None),
    ],
)
def test_a_connection_states_the_rate_it_can(metadata, expected):
    assert model_from_pluggy(metadata) == expected


@pytest.mark.parametrize(
    "model",
    [
        AccrualModel("fixed", D(10), index="CDI"),
        AccrualModel("indexed", D(0), index=None),
        AccrualModel("indexed", D(0), index="CDI", index_percent=D(0)),
        AccrualModel("indexed", D(0), index="IGPM"),
        AccrualModel("fixed", D(1001)),
        AccrualModel("fixed", D(-100)),
    ],
)
def test_a_model_out_of_shape_or_bounds_is_refused(model):
    with pytest.raises(ValueError):
        model.validated()
