"""The viewer's conversion on real PostgreSQL (#699): owners are found through
`users` inside the statement, and a shared workspace reads as it did."""
import uuid

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.core.database import get_async_session
from app.main import app
from app.models.user import User
from tests.test_viewer_currency_shared_workspace import (  # noqa: F401
    _budget_actual,
    _category_total,
    _dashboard,
    _list,
    _report_expenses,
    couple,
)

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def session(postgres_sessions):
    async with postgres_sessions() as session:
        yield session
        await session.rollback()


@pytest.fixture
def clean_db(postgres_sessions):
    """The reused user/data fixtures start in a fresh per-test PostgreSQL schema."""


@pytest_asyncio.fixture
async def client(postgres_sessions, monkeypatch):
    async def pg_session():
        async with postgres_sessions() as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_async_session, pg_session)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client


async def test_a_shared_workspace_reads_in_each_members_currency(
    client, session, couple  # noqa: F811
):
    session.add_all([
        User(
            id=uuid.uuid4(),
            email=f"stranger-{uuid.uuid4().hex[:10]}@example.com",
            hashed_password="x",
            preferences={"currency_display": code},
        )
        for code in ("GBP", "JPY", "usd", "", None) * 4
    ])
    await session.commit()
    month = couple["month"]

    for who, total, rows in (("bruno", 300.0, [100.0, 200.0]), ("ana", 1400.0, [400.0, 1000.0])):
        headers = couple[who]
        assert await _report_expenses(client, headers, month) == pytest.approx(total)
        assert await _budget_actual(
            client, headers, month, couple["category_id"]
        ) == pytest.approx(total)
        assert (await _dashboard(client, headers, month))[
            "monthly_expenses_primary"
        ] == pytest.approx(total)
        assert await _category_total(
            client, headers, month, couple["category_id"]
        ) == pytest.approx(total)
        body = await _list(client, headers, month)
        assert body["summary"]["expense"] == pytest.approx(total)
        assert sorted(abs(i["amount_primary"]) for i in body["items"]) == pytest.approx(rows)
