"""A trade dated ahead joins the holding's position on its day.

The dashboard and the chart count a holding by what it held today, while the
list read the cached units, which the ledger replay filled with every trade,
future ones included: 10 units held plus a buy of 5 next week read as 15.
"""

import uuid
from contextlib import asynccontextmanager
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.models.asset import Asset
from app.models.asset_value import AssetValue
from app.models.user import User
from app.models.workspace import Workspace
from app.services import asset_transaction_service
from app.tasks import asset_tasks


async def _holding(session: AsyncSession, user: User, workspace: Workspace) -> Asset:
    asset = Asset(
        id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id,
        name="Petrobras", type="stock", currency="BRL", valuation_method="market_price",
        ticker="PETR4.SA", last_price=Decimal("30.00"), position=0,
    )
    session.add(asset)
    await session.commit()
    return asset


async def _trade(client: AsyncClient, headers: dict, asset: Asset, kind: str, qty: int, on: date):
    resp = await client.post(
        f"/api/assets/{asset.id}/transactions",
        headers=headers,
        json={"kind": kind, "quantity": qty, "price": 20, "date": on.isoformat()},
    )
    assert resp.status_code == 201, resp.text


async def _listed(client: AsyncClient, headers: dict, asset: Asset) -> dict:
    resp = await client.get("/api/assets", headers=headers)
    assert resp.status_code == 200, resp.text
    return next(a for a in resp.json() if a["id"] == str(asset.id))


async def _catch_up_on(session: AsyncSession, day: date) -> int:
    """Run the hourly job as if the calendar said `day`."""

    @asynccontextmanager
    async def _session():
        yield session

    utc = ZoneInfo("UTC")
    with patch.object(asset_tasks, "_make_session_maker", return_value=(AsyncMock(), _session)), \
         patch.object(asset_tasks, "get_timezone", new=AsyncMock(return_value=utc)), \
         patch.object(asset_tasks, "get_workspace_timezone", new=AsyncMock(return_value=utc)), \
         patch.object(asset_tasks, "today_in", return_value=day), \
         patch.object(asset_transaction_service, "app_today", return_value=day):
        return await asset_tasks._catch_up_due_trades()


@pytest.mark.asyncio
async def test_a_buy_dated_ahead_counts_on_its_day_not_before(
    client: AsyncClient, session: AsyncSession, auth_headers: dict,
    test_user: User, test_workspace: Workspace,
):
    today = app_today()
    asset = await _holding(session, test_user, test_workspace)
    await _trade(client, auth_headers, asset, "buy", 10, today - timedelta(days=3))
    await _trade(client, auth_headers, asset, "buy", 5, today + timedelta(days=5))

    listed = await _listed(client, auth_headers, asset)
    assert listed["units"] == 10
    assert listed["current_value"] == 300
    assert listed["total_invested"] == 200
    point = await session.scalar(
        select(AssetValue.amount).where(AssetValue.asset_id == asset.id, AssetValue.date == today)
    )
    assert point == Decimal("300")

    # Nothing is due yet: the job leaves the holding alone.
    assert await _catch_up_on(session, today + timedelta(days=4)) == 0

    # Its day comes and the buy joins the position with no one touching it.
    assert await _catch_up_on(session, today + timedelta(days=5)) == 1
    listed = await _listed(client, auth_headers, asset)
    assert listed["units"] == 15
    assert listed["current_value"] == 450
    assert listed["total_invested"] == 300

    # Already up to date: a later run writes nothing.
    assert await _catch_up_on(session, today + timedelta(days=5)) == 0


@pytest.mark.asyncio
async def test_a_sale_dated_ahead_closes_the_holding_on_its_day(
    client: AsyncClient, session: AsyncSession, auth_headers: dict,
    test_user: User, test_workspace: Workspace,
):
    today = app_today()
    asset = await _holding(session, test_user, test_workspace)
    await _trade(client, auth_headers, asset, "buy", 10, today - timedelta(days=3))
    await _trade(client, auth_headers, asset, "sell", 10, today + timedelta(days=2))

    listed = await _listed(client, auth_headers, asset)
    assert listed["units"] == 10
    assert listed["current_value"] == 300
    assert listed["is_sold"] is False

    assert await _catch_up_on(session, today + timedelta(days=2)) == 1
    await session.refresh(asset)
    assert asset.units == 0
    assert asset.sell_date == today + timedelta(days=2)


@pytest.mark.asyncio
async def test_the_job_leaves_a_synced_holding_to_its_provider(
    session: AsyncSession, test_user: User, test_workspace: Workspace, test_connection,
):
    today = app_today()
    asset = await _holding(session, test_user, test_workspace)
    asset.connection_id = test_connection.id
    asset.units = Decimal("7")
    await session.commit()

    assert await asset_transaction_service.catch_up_due_trades(
        session, asset.id, test_workspace.id
    ) is False
    assert await _catch_up_on(session, today) == 0
    await session.refresh(asset)
    assert asset.units == Decimal("7")
