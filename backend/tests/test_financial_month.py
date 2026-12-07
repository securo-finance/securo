"""The financial month helper against the cases shared with the frontend."""
import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services import financial_month as fm

CASES = json.loads(
    (Path(__file__).resolve().parents[2] / "frontend" / "src" / "lib" / "financial-month-cases.json").read_text()
)
RULES = {
    name: fm.FinancialMonthRule(r["mode"], r["day"], r["shift_to_banking_day"])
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
        financial_month_mode=None, financial_month_day=None, financial_month_shift_to_banking_day=None
    )
    assert fm.rule_for(null) == fm.DEFAULT_RULE
    fixed = SimpleNamespace(
        financial_month_mode="fixed_day", financial_month_day=21, financial_month_shift_to_banking_day=True
    )
    assert fm.rule_for(fixed) == fm.FinancialMonthRule("fixed_day", 21, True)
