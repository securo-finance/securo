"""Grouping rows by financial month in SQL (ADR 0094)."""
from datetime import date, timedelta

import pytest
from sqlalchemy import Column, Date, Integer, MetaData, Table, func, insert, select
from sqlalchemy.dialects import postgresql

from app.services import financial_month as fm

ROWS = Table("fm_rows", MetaData(), Column("id", Integer, primary_key=True), Column("day", Date))
FIRST, LAST = date(2026, 8, 1), date(2026, 11, 30)


def test_default_rule_is_exactly_to_char():
    got = fm.key_expression(fm.DEFAULT_RULE, ROWS.c.day, FIRST, LAST)
    expected = func.to_char(ROWS.c.day, "YYYY-MM")
    dialect = postgresql.dialect()
    got_sql, expected_sql = got.compile(dialect=dialect), expected.compile(dialect=dialect)
    assert str(got_sql) == str(expected_sql)
    assert got_sql.params == expected_sql.params


def test_default_rule_takes_a_window_to_the_last_year_of_dates():
    got = fm.key_expression(fm.DEFAULT_RULE, ROWS.c.day, FIRST, date(9999, 12, 31))

    assert "to_char" in str(got.compile(dialect=postgresql.dialect()))


@pytest.mark.parametrize(
    "rule",
    [
        fm.FinancialMonthRule("fixed_day", 25, False),
        fm.FinancialMonthRule("fixed_day", 25, True),
        fm.FinancialMonthRule("first_working_day"),
        fm.FinancialMonthRule("last_working_day"),
        fm.FinancialMonthRule("first_working_day", holiday_calendar="FI"),
        fm.FinancialMonthRule("fixed_day", 25, True, "FI"),
    ],
    ids=lambda r: f"{r.mode}-shift{r.shift_to_banking_day}-{r.holiday_calendar}",
)
@pytest.mark.asyncio
async def test_case_keys_match_the_helper(session, rule):
    days = [FIRST + timedelta(days=n) for n in range((LAST - FIRST).days + 1)]
    connection = await session.connection()
    await connection.run_sync(ROWS.drop, checkfirst=True)
    await connection.run_sync(ROWS.create)
    await session.execute(insert(ROWS), [{"day": d} for d in days])

    key = fm.key_expression(rule, ROWS.c.day, FIRST, LAST).label("month")
    result = await session.execute(select(key, func.count()).group_by(key))

    expected: dict[str, int] = {}
    for d in days:
        expected[fm.month_of(rule, d).key] = expected.get(fm.month_of(rule, d).key, 0) + 1
    assert {row[0]: row[1] for row in result.all()} == expected
    await connection.run_sync(ROWS.drop)
