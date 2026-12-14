"""The converted member split on real PostgreSQL.

PostgreSQL keeps every digit of a converted part (1.00598 €) where SQLite
rounds a numeric result to the column's scale, so the two engines drift
apart in different places unless the rounding happens in the service.
"""

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.core.database import get_async_session
from app.main import app
from tests.test_workspace_member_split_rounding import (  # noqa: F401 -- rerun here
    test_a_converted_member_split_counts_in_cents_alike_in_every_view,
    test_a_converted_settled_credit_counts_in_cents_alike_in_every_view,
    test_a_settled_credit_split_across_categories_keeps_the_dashboard_cents,
)


@pytest_asyncio.fixture
async def session(postgres_sessions):
    async with postgres_sessions() as session:
        yield session
        await session.rollback()


@pytest.fixture
def clean_db(postgres_sessions):
    """The reused user fixture starts in a fresh per-test PostgreSQL schema."""


@pytest_asyncio.fixture
async def client(postgres_sessions, monkeypatch):
    async def pg_session():
        async with postgres_sessions() as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_async_session, pg_session)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client
