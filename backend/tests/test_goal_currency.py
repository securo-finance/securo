"""A goal's currency must be one the instance supports.

"XYZ", "ZZZ" and "US1" used to be stored as typed and summed 1:1 into the
primary currency, and "brl" was stored lower-case so it never matched BRL.
"""
import uuid
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

import mcp_server.tools  # noqa: F401
from app.models.goal import Goal
from app.models.user import User
from mcp_server.auth import CallContext
from mcp_server.registry import REGISTRY

INVALID = ["XYZ", "ZZZ", "US1", "BRLX", "", "   "]


async def _goal_count(session: AsyncSession) -> int:
    return (await session.execute(select(func.count()).select_from(Goal))).scalar_one()


async def _create(client: AsyncClient, auth_headers: dict, currency: str = "BRL"):
    return await client.post(
        "/api/goals",
        json={"name": "Trip", "target_amount": "10.00", "currency": currency},
        headers=auth_headers,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("currency", INVALID)
async def test_create_goal_refuses_an_unsupported_currency(
    client: AsyncClient, auth_headers: dict, session: AsyncSession, currency: str
):
    response = await _create(client, auth_headers, currency)
    assert response.status_code == 422, response.text
    assert await _goal_count(session) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("typed,stored", [("brl", "BRL"), (" eur ", "EUR"), ("USD", "USD")])
async def test_create_goal_stores_the_currency_trimmed_and_upper_case(
    client: AsyncClient, auth_headers: dict, session: AsyncSession, typed: str, stored: str
):
    response = await _create(client, auth_headers, typed)
    assert response.status_code == 201, response.text
    assert response.json()["currency"] == stored
    goal = await session.get(Goal, uuid.UUID(response.json()["id"]))
    assert goal is not None and goal.currency == stored


@pytest.mark.asyncio
@pytest.mark.parametrize("currency", [*INVALID, None])
async def test_update_goal_refuses_an_unsupported_currency(
    client: AsyncClient, auth_headers: dict, session: AsyncSession, currency
):
    goal_id = (await _create(client, auth_headers)).json()["id"]
    response = await client.patch(
        f"/api/goals/{goal_id}", json={"currency": currency}, headers=auth_headers
    )
    assert response.status_code == 422, response.text
    goal = await session.get(Goal, uuid.UUID(goal_id))
    assert goal is not None
    await session.refresh(goal)
    assert goal.currency == "BRL"


@pytest.mark.asyncio
async def test_update_goal_stores_a_lower_case_code_upper_case(
    client: AsyncClient, auth_headers: dict
):
    goal_id = (await _create(client, auth_headers)).json()["id"]
    response = await client.patch(
        f"/api/goals/{goal_id}", json={"currency": "usd"}, headers=auth_headers
    )
    assert response.status_code == 200, response.text
    assert response.json()["currency"] == "USD"


@pytest.mark.asyncio
async def test_a_goal_stored_with_an_invalid_currency_still_reads_and_edits(
    client: AsyncClient, auth_headers: dict, session: AsyncSession, test_user: User,
    test_workspace,
):
    goal = Goal(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Legacy",
        target_amount=Decimal("10.00"),
        current_amount=Decimal("0"),
        currency="XYZ",
        tracking_type="manual",
        status="active",
        position=0,
    )
    session.add(goal)
    await session.commit()

    listed = await client.get("/api/goals", headers=auth_headers)
    assert listed.status_code == 200, listed.text
    assert [g["currency"] for g in listed.json()] == ["XYZ"]
    one = await client.get(f"/api/goals/{goal.id}", headers=auth_headers)
    assert one.status_code == 200, one.text

    # Editing something else leaves the stored code alone; fixing it works.
    renamed = await client.patch(
        f"/api/goals/{goal.id}", json={"name": "Renamed"}, headers=auth_headers
    )
    assert renamed.status_code == 200, renamed.text
    fixed = await client.patch(
        f"/api/goals/{goal.id}", json={"currency": "BRL"}, headers=auth_headers
    )
    assert fixed.status_code == 200, fixed.text
    assert fixed.json()["currency"] == "BRL"


@pytest.mark.asyncio
async def test_create_goal_validates_the_default_currency_too(
    client: AsyncClient, auth_headers: dict, session: AsyncSession, monkeypatch
):
    """With an instance that does not offer USD, an omitted currency is
    refused like an explicit unsupported one, not stored as USD."""
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "supported_currencies", "EUR")

    omitted = await client.post(
        "/api/goals", json={"name": "Trip", "target_amount": "10.00"}, headers=auth_headers
    )
    assert omitted.status_code == 422, omitted.text
    assert "unsupported currency code" in omitted.text
    assert await _goal_count(session) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize("currency", ["XYZ", ""])
async def test_propose_create_goal_refuses_an_unsupported_currency(
    session: AsyncSession, test_user: User, apply: bool, currency: str
):
    handler = REGISTRY["propose_create_goal"].handler
    ctx = CallContext(user_id=test_user.id, external=True)
    result = await handler(
        session=session, ctx=ctx, name="Trip", target_amount=10.0,
        currency=currency, apply=apply,
    )
    assert "unsupported currency code" in result["error"]
    assert await _goal_count(session) == 0
