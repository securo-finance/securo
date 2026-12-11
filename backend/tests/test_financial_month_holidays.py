"""A workspace's holiday calendar reaches the spans its services read (ADR 0086)."""
from datetime import date

import pytest

from app.services import financial_month


@pytest.mark.asyncio
async def test_load_rule_reads_the_holiday_calendar(session, test_workspace):
    test_workspace.financial_month_mode = "fixed_day"
    test_workspace.financial_month_day = 25
    test_workspace.financial_month_shift_to_banking_day = True
    test_workspace.financial_month_holiday_calendar = "FI"
    await session.commit()

    rule = await financial_month.load_rule(session, test_workspace.id)
    assert rule == financial_month.FinancialMonthRule("fixed_day", 25, True, "FI")

    # Christmas Day 2026 is a Friday and, with Christmas Eve, a Finnish holiday:
    # the month that follows starts on the 23rd, not the 25th.
    start, end = await financial_month.month_range(
        session, test_workspace.id, date(2027, 1, 1), date(2026, 12, 10)
    )
    assert (start, end) == (date(2026, 12, 23), date(2027, 1, 25))


@pytest.mark.asyncio
async def test_weekends_only_without_a_calendar(session, test_workspace):
    test_workspace.financial_month_mode = "fixed_day"
    test_workspace.financial_month_day = 25
    test_workspace.financial_month_shift_to_banking_day = True
    await session.commit()

    start, _ = await financial_month.month_range(
        session, test_workspace.id, date(2027, 1, 1), date(2026, 12, 10)
    )
    assert start == date(2026, 12, 25)
