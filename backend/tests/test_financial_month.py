"""The financial month helper against the cases shared with the frontend."""
import json
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services import financial_month as fm

CASES = json.loads(
    (Path(__file__).resolve().parents[2] / "frontend" / "src" / "lib" / "financial-month-cases.json").read_text()
)
RULES = {
    name: fm.FinancialMonthRule(r["mode"], r["day"], r["shift_to_banking_day"], r.get("holiday_calendar"))
    for name, r in CASES["rules"].items()
}


def _d(value: str) -> date:
    return date.fromisoformat(value)


@pytest.mark.parametrize("case", CASES["month_of"], ids=lambda c: f"{c['rule']}-{c['date']}")
def test_month_of(case):
    got = fm.month_of(RULES[case["rule"]], _d(case["date"]))
    assert (got.key, got.start, got.end) == (case["key"], _d(case["start"]), _d(case["end"]))
    assert got.start <= _d(case["date"]) <= got.end


@pytest.mark.parametrize("case", CASES["span_of_key"], ids=lambda c: f"{c['rule']}-{c['key']}")
def test_span_of_key(case):
    got = fm.span_of_key(RULES[case["rule"]], case["key"])
    assert (got.key, got.start, got.end) == (case["key"], _d(case["start"]), _d(case["end"]))


@pytest.mark.parametrize("case", CASES["months_between"], ids=lambda c: f"{c['rule']}-{c['from']}")
def test_months_between(case):
    got = fm.months_between(RULES[case["rule"]], _d(case["from"]), _d(case["to"]))
    assert [m.key for m in got] == case["keys"]


@pytest.mark.parametrize("case", CASES["shift_key"])
def test_shift_key(case):
    assert fm.shift_key(case["key"], case["delta"]) == case["result"]


@pytest.mark.parametrize("name", RULES)
def test_months_tile_without_gaps_and_keys_round_trip(name):
    """Across several years every day belongs to exactly one month, months
    follow each other, and a key's span is the span that contains its days."""
    rule = RULES[name]
    months = fm.months_between(rule, date(2025, 1, 1), date(2029, 12, 31))
    for prev, nxt in zip(months, months[1:]):
        assert nxt.start.toordinal() == prev.end.toordinal() + 1
        assert nxt.key != prev.key
    for m in months:
        assert fm.span_of_key(rule, m.key) == m


def test_rule_for_workspace_defaults_to_calendar_month():
    null = SimpleNamespace(
        financial_month_mode=None,
        financial_month_day=None,
        financial_month_shift_to_banking_day=None,
        financial_month_holiday_calendar=None,
    )
    assert fm.rule_for(null) == fm.DEFAULT_RULE
    fixed = SimpleNamespace(
        financial_month_mode="fixed_day",
        financial_month_day=21,
        financial_month_shift_to_banking_day=True,
        financial_month_holiday_calendar="FI",
    )
    assert fm.rule_for(fixed) == fm.FinancialMonthRule("fixed_day", 21, True, "FI")
    fixed.financial_month_day, fixed.financial_month_shift_to_banking_day = 1, False
    assert fm.rule_for(fixed) == fm.DEFAULT_RULE


def test_window_starts_gives_every_span():
    rule = RULES["day25_shift_fi"]
    first_key, starts = fm.window_starts(rule, 2026, 2027)
    months = fm.months_between(rule, date(2026, 1, 1), date(2027, 12, 31))
    assert first_key == months[0].key
    assert starts[:-1] == [m.start for m in months]
    assert starts[-1] == months[-1].end + timedelta(days=1)
    # Keys count up from the first, so the client needs no list of them.
    assert [fm.shift_key(first_key, i) for i in range(len(months))] == [m.key for m in months]


@pytest.mark.parametrize("day, key", [(21, "0001-01"), (5, "9999-12")])
def test_a_key_past_the_dates_there_are_is_out_of_range(day, key):
    with pytest.raises(fm.MonthOutOfRange):
        fm.span_of_key(fm.FinancialMonthRule("fixed_day", day, False), key)


def test_the_last_month_of_all_skips_the_start_it_cannot_look_ahead_to():
    got = fm.month_of(fm.FinancialMonthRule("fixed_day", 21), date(9999, 12, 1))
    assert (got.key, got.start, got.end) == ("9999-12", date(9999, 11, 21), date(9999, 12, 20))


@pytest.mark.parametrize("mode, d", [
    ("fixed_day", date(1, 1, 1)),
    ("fixed_day", date(9999, 12, 25)),
    ("last_working_day", date(1, 1, 1)),
])
def test_a_date_whose_month_leaves_the_dates_there_are_is_out_of_range(mode, d):
    with pytest.raises(fm.MonthOutOfRange):
        fm.month_of(fm.FinancialMonthRule(mode, 21), d)


def test_rule_for_working_day_modes_keeps_only_the_calendar():
    last = SimpleNamespace(
        financial_month_mode="last_working_day",
        financial_month_day=None,
        financial_month_shift_to_banking_day=None,
        financial_month_holiday_calendar="US",
    )
    assert fm.rule_for(last) == fm.FinancialMonthRule("last_working_day", holiday_calendar="US")
