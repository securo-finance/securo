"""A limit with more than two decimal places, on PostgreSQL (board #564).

SQLite hands back what the driver formatted, so only PostgreSQL shows what
the column does: `Numeric(15, 2)` rounds half away from zero. The answer and
the budget warning must name the limit the column holds (1.225 -> 1.23 on
create and edit), and a limit under a cent is refused on an edit as on a
create: stored as 0.00, it would clear the budget like the explicit zero.
"""
from datetime import date
from decimal import Decimal

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.core.app_clock import app_today
from app.core.database import get_async_session
from app.main import app
from app.models.budget import Budget
from app.models.notification import Notification
from app.models.transaction import Transaction
from app.services import notification_service

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def session(postgres_sessions):
    async with postgres_sessions() as session:
        yield session
        await session.rollback()


@pytest.fixture
def clean_db(postgres_sessions):
    """The reused fixtures start in a fresh per-test PostgreSQL schema."""


@pytest_asyncio.fixture
async def client(postgres_sessions, monkeypatch):
    async def pg_session():
        async with postgres_sessions() as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_async_session, pg_session)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


def _month() -> date:
    return app_today().replace(day=1)


async def _stored(postgres_sessions, budget_id: str) -> Decimal:
    async with postgres_sessions() as other:
        return (await other.execute(select(Budget.amount).where(Budget.id == budget_id))).scalar_one()


async def test_the_answer_the_column_and_the_warning_agree(
    client, auth_headers, session, postgres_sessions, test_user, test_workspace, test_account, test_categories
):
    category = test_categories[0]
    created = await client.post(
        "/api/budgets",
        json={"category_id": str(category.id), "amount": "1.225", "month": _month().isoformat()},
        headers=auth_headers,
    )
    assert created.status_code == 201, created.text
    assert Decimal(created.json()["amount"]) == Decimal("1.23")
    assert await _stored(postgres_sessions, created.json()["id"]) == Decimal("1.23")

    session.add(
        Transaction(
            user_id=test_user.id, workspace_id=test_workspace.id, account_id=test_account.id,
            category_id=category.id, description="Shop", amount=Decimal("1.00"), amount_primary=Decimal("1.00"),
            currency=test_user.primary_currency, date=_month(), effective_date=_month(), type="debit",
            source="manual", status="posted",
        )
    )
    await session.commit()
    await notification_service.evaluate_workspace(session, test_workspace.id)

    async with postgres_sessions() as other:
        warned = (
            await other.execute(
                select(Notification.data).where(
                    Notification.kind == "budget_threshold", Notification.user_id == test_user.id
                )
            )
        ).scalars().all()
    assert [data["budget"] for data in warned] == ["1.23"]


async def test_an_edit_rounds_the_same_way(client, auth_headers, postgres_sessions, test_categories):
    created = await client.post(
        "/api/budgets",
        json={"category_id": str(test_categories[0].id), "amount": 10, "month": _month().isoformat()},
        headers=auth_headers,
    )
    budget_id = created.json()["id"]

    edited = await client.patch(f"/api/budgets/{budget_id}", json={"amount": "2.675"}, headers=auth_headers)

    assert edited.status_code == 200, edited.text
    assert Decimal(edited.json()["amount"]) == Decimal("2.68")
    assert await _stored(postgres_sessions, budget_id) == Decimal("2.68")


async def test_under_a_cent_is_refused_and_keeps_the_limit(
    client, auth_headers, postgres_sessions, test_categories
):
    month = _month().isoformat()
    category_id = str(test_categories[0].id)
    refused = await client.post(
        "/api/budgets", json={"category_id": category_id, "amount": "0.004", "month": month}, headers=auth_headers
    )
    assert refused.status_code == 422, refused.text

    created = await client.post(
        "/api/budgets", json={"category_id": category_id, "amount": 100, "month": month}, headers=auth_headers
    )
    budget_id = created.json()["id"]
    edited = await client.patch(f"/api/budgets/{budget_id}", json={"amount": "0.004"}, headers=auth_headers)

    assert edited.status_code == 422, edited.text
    assert await _stored(postgres_sessions, budget_id) == Decimal("100.00")
