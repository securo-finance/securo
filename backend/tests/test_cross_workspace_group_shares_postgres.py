"""Converted group shares on real PostgreSQL.

PostgreSQL keeps every digit of a converted share (2,006 €), where SQLite
rounds a numeric result to the column's scale, so the cent a total grouped by
category drifts from the same total taken whole only shows here.
"""

import pytest
import pytest_asyncio

from tests.test_cross_workspace_group_shares import (  # noqa: F401 -- rerun here
    test_converted_shares_count_in_cents_alike_in_every_view,
)


@pytest_asyncio.fixture
async def session(postgres_sessions):
    async with postgres_sessions() as session:
        yield session
        await session.rollback()


@pytest.fixture
def clean_db(postgres_sessions):
    """The reused user fixture starts in a fresh per-test PostgreSQL schema."""
