"""The reports' grouped queries under a financial month rule, on PostgreSQL (ADR 0086)."""
import uuid
from datetime import date
from decimal import Decimal

import pytest

from app.models.account import Account
from app.models.transaction import Transaction
from app.models.user import User
from app.models.workspace import Workspace
from app.services import report_service


@pytest.mark.asyncio
async def test_income_expenses_groups_on_postgres(postgres_sessions, monkeypatch):
    monkeypatch.setattr(report_service, "app_today", lambda: date(2026, 10, 25))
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

        for interval, expected in (
            ("monthly", {"2026-09": 1.0, "2026-10": 2.0}),
            ("yearly", {"2026": 3.0}),
        ):
            report = await report_service.get_income_expenses_report(
                session, workspace.id, user.id, months=2, interval=interval
            )
            spent = {p.date: p.breakdowns["expenses"] for p in report.trend}
            assert {k: v for k, v in spent.items() if v} == expected
