"""Valuations of a billion and more against real PostgreSQL (issue #641): SQLite
stores any number, so only here does a column too narrow for them fail."""
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.core.database import get_async_session
from app.main import app
from tests.test_asset_value_size import (  # noqa: F401 -- rerun on PostgreSQL
    test_a_goal_on_a_flat_worth_billions_shows_its_value_and_history,
    test_a_valuation_of_a_billion_or_more_is_recorded,
    test_a_valuation_past_the_column_is_a_422_without_sql,
    test_an_asset_created_past_the_column_is_a_422_without_sql,
    test_an_asset_created_with_a_current_value_of_a_billion_is_kept,
    test_an_asset_edited_past_the_column_is_a_422_without_sql,
)


@pytest.mark.asyncio
async def test_a_valuation_at_the_ceiling_comes_back_with_all_six_decimals(
    client: AsyncClient, auth_headers: dict
):
    """The column holds six decimals; a float answer rounded the ceiling up to
    10000000000000.0, a value the same route then refuses (issue #688)."""
    ceiling = "9999999999999.999999"
    created_asset = await client.post(
        "/api/assets",
        headers=auth_headers,
        json={"name": "Flat", "type": "real_estate", "currency": "IDR"},
    )
    assert created_asset.status_code == 201, created_asset.text
    asset_id = created_asset.json()["id"]

    created = await client.post(
        f"/api/assets/{asset_id}/values",
        headers=auth_headers,
        json={"amount": ceiling, "date": "2026-01-15"},
    )

    assert created.status_code == 201, created.text
    assert created.json()["amount"] == ceiling
    values = (await client.get(f"/api/assets/{asset_id}/values", headers=auth_headers)).json()
    assert [v["amount"] for v in values] == [ceiling]
    asset = (await client.get(f"/api/assets/{asset_id}", headers=auth_headers)).json()
    assert asset["current_value"] == ceiling


@pytest_asyncio.fixture
async def session(postgres_sessions):
    async with postgres_sessions() as session:
        yield session
        await session.rollback()


@pytest.fixture
def clean_db(postgres_sessions):
    """Each test starts in a fresh per-test PostgreSQL schema."""


@pytest_asyncio.fixture
async def client(postgres_sessions, monkeypatch):
    async def pg_session():
        async with postgres_sessions() as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_async_session, pg_session)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client
