"""A sale dated in the future leaves the holding held until that day.

The dashboard already counts such an asset; the asset list, the wallet
totals and the price refresh treated any sell_date as sold, so the Assets
screen came out below the dashboard by the asset's value. From the sale day
on the asset is sold everywhere.
"""

import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.models.asset import Asset
from app.models.asset_group import AssetGroup
from app.models.asset_value import AssetValue
from app.models.user import User
from app.models.workspace import Workspace


async def _seed(
    session: AsyncSession, user: User, workspace: Workspace, sell_in_days: int
) -> tuple[AssetGroup, Asset]:
    today = app_today()
    group = AssetGroup(
        id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id,
        name="Wallet", position=0,
    )
    session.add(group)
    await session.flush()
    held = Asset(
        id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id,
        name="Held", type="investment", currency="BRL", valuation_method="manual",
        purchase_price=Decimal("100.00"), purchase_date=today - timedelta(days=30),
        group_id=group.id,
    )
    selling = Asset(
        id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id,
        name="Selling", type="investment", currency="BRL", valuation_method="manual",
        purchase_price=Decimal("70.00"), purchase_date=today - timedelta(days=30),
        sell_date=today + timedelta(days=sell_in_days), sell_price=Decimal("80.00"),
        group_id=group.id,
    )
    session.add_all([held, selling])
    await session.flush()
    session.add(AssetValue(
        id=uuid.uuid4(), asset_id=selling.id, workspace_id=workspace.id,
        amount=Decimal("77.00"), date=today - timedelta(days=1), source="manual",
    ))
    await session.commit()
    return group, selling


async def _screen_total(client: AsyncClient, headers: dict) -> float:
    listed = await client.get("/api/assets", headers=headers)
    assert listed.status_code == 200, listed.text
    return sum(
        a["current_value"] for a in listed.json()
        if not a["is_sold"] and not a["is_archived"]
    )


@pytest.mark.asyncio
async def test_future_sale_is_held_on_the_list_wallet_and_dashboard(
    client: AsyncClient,
    session: AsyncSession,
    auth_headers: dict,
    test_user: User,
    test_workspace: Workspace,
):
    group, selling = await _seed(session, test_user, test_workspace, sell_in_days=23)

    listed = await client.get("/api/assets", headers=auth_headers)
    assert listed.status_code == 200, listed.text
    row = next(a for a in listed.json() if a["id"] == str(selling.id))
    assert row["is_sold"] is False
    assert row["current_value"] == 77.0
    # Closed-position fields belong to holdings already sold.
    assert row["sale_proceeds"] is None

    detail = await client.get(f"/api/assets/{selling.id}", headers=auth_headers)
    assert detail.json()["is_sold"] is False

    summary = await client.get("/api/dashboard/summary", headers=auth_headers)
    assert summary.status_code == 200, summary.text
    assert summary.json()["assets_value"] == {"BRL": 177.0}
    assert await _screen_total(client, auth_headers) == 177.0

    wallets = await client.get("/api/asset-groups", headers=auth_headers)
    assert wallets.status_code == 200, wallets.text
    wallet = next(w for w in wallets.json() if w["id"] == str(group.id))
    assert wallet["asset_count"] == 2
    assert wallet["current_value"] == 177.0


@pytest.mark.asyncio
@pytest.mark.parametrize("sell_in_days", [0, -5])
async def test_from_the_sale_day_on_the_asset_is_sold(
    client: AsyncClient,
    session: AsyncSession,
    auth_headers: dict,
    test_user: User,
    test_workspace: Workspace,
    sell_in_days: int,
):
    group, selling = await _seed(session, test_user, test_workspace, sell_in_days)

    listed = await client.get("/api/assets", headers=auth_headers)
    row = next(a for a in listed.json() if a["id"] == str(selling.id))
    assert row["is_sold"] is True
    assert row["sale_proceeds"] == 80.0

    summary = await client.get("/api/dashboard/summary", headers=auth_headers)
    assert summary.json()["assets_value"] == {"BRL": 100.0}
    assert await _screen_total(client, auth_headers) == 100.0

    wallets = await client.get("/api/asset-groups", headers=auth_headers)
    wallet = next(w for w in wallets.json() if w["id"] == str(group.id))
    assert wallet["asset_count"] == 1
    assert wallet["current_value"] == 100.0
