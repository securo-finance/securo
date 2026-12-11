"""The dashboard's grouped queries under a financial month rule, on PostgreSQL (ADR 0086)."""
import uuid
from datetime import date
from decimal import Decimal

import pytest

from app.models.account import Account
from app.models.transaction import Transaction
from app.models.user import User
from app.models.workspace import Workspace
from app.services import dashboard_service


@pytest.mark.asyncio
async def test_trend_and_months_group_on_postgres(postgres_sessions, monkeypatch):
    monkeypatch.setattr(dashboard_service, "app_today", lambda: date(2026, 10, 25))
    async with postgres_sessions() as session:
        user = User(
            id=uuid.uuid4(),
            email="fm@example.invalid",
            hashed_password="unused",
            preferences={"currency_display": "BRL"},
        )
        workspace = Workspace(
            id=uuid.uuid4(),
            name="fm",
            financial_month_mode="fixed_day",
            financial_month_day=21,
        )
        session.add_all([user, workspace])
        await session.flush()
        account = Account(
            id=uuid.uuid4(),
            user_id=user.id,
            workspace_id=workspace.id,
            name="a",
            type="checking",
            balance=Decimal("0"),
            currency="BRL",
        )
        session.add(account)
        await session.flush()
        for day, amount in ((date(2026, 9, 20), "1"), (date(2026, 9, 21), "2")):
            session.add(
                Transaction(
                    user_id=user.id,
                    workspace_id=workspace.id,
                    account_id=account.id,
                    description="x",
                    amount=Decimal(amount),
                    date=day,
                    type="debit",
                    source="manual",
                    currency="BRL",
                )
            )
        await session.commit()

        trend = await dashboard_service.get_monthly_trend(session, workspace.id, user.id)
        assert {row.month: row.expenses for row in trend} == {"2026-09": 1.0, "2026-10": 2.0}
        months = await dashboard_service.get_balance_history_months(session, workspace.id)
        assert months == ["2026-09", "2026-10"]
