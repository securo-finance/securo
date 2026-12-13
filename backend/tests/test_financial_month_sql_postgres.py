"""The CASE key on PostgreSQL, which compares SELECT and GROUP BY expressions (ADR 0094)."""
from datetime import date, datetime, timezone

import pytest
from sqlalchemy import func, select

from app.models.workspace import Workspace
from app.services import financial_month as fm


@pytest.mark.asyncio
async def test_case_key_groups_on_postgres(postgres_sessions):
    rule = fm.FinancialMonthRule("fixed_day", 21, False)
    async with postgres_sessions() as session:
        # `created_at` of a workspace stands in for any dated column.
        # Read in UTC, so the session's time zone does not move the day.
        day = func.date(func.timezone("UTC", Workspace.created_at))
        for n, d in enumerate((date(2026, 9, 20), date(2026, 9, 21), date(2026, 10, 20))):
            session.add(
                Workspace(
                    name=f"w{n}",
                    created_at=datetime(d.year, d.month, d.day, 12, tzinfo=timezone.utc),
                )
            )
        await session.flush()

        key = fm.key_expression(rule, day, date(2026, 9, 1), date(2026, 10, 31))
        # Grouped by the expression itself, not its label: the stricter case.
        result = await session.execute(select(key, func.count()).group_by(key).order_by(key))
        assert [tuple(row) for row in result.all()] == [("2026-09", 1), ("2026-10", 2)]
