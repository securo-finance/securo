"""A sale dated in the future leaves the holding held until that day.

The dashboard already counts such an asset; the asset list, the wallet
totals and the price refresh treated any sell_date as sold, so the Assets
screen came out below the dashboard by the asset's value. From the sale day
on the asset is sold everywhere.
"""

import uuid
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today, today_in, use_resolved_timezone
from app.models.asset import Asset
from app.models.asset_group import AssetGroup
from app.models.asset_value import AssetValue
from app.models.user import User
from app.models.workspace import Workspace
from app.services import asset_service
from app.services.asset_service import refresh_all_market_prices
from tests.test_market_price_assets import FakeMarketProvider, _quote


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
        float(a["current_value"]) for a in listed.json()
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
    assert float(row["current_value"]) == 77.0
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
    assert float(wallet["current_value"]) == 177.0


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
    assert float(row["sale_proceeds"]) == 80.0

    summary = await client.get("/api/dashboard/summary", headers=auth_headers)
    assert summary.json()["assets_value"] == {"BRL": 100.0}
    assert await _screen_total(client, auth_headers) == 100.0

    wallets = await client.get("/api/asset-groups", headers=auth_headers)
    wallet = next(w for w in wallets.json() if w["id"] == str(group.id))
    assert wallet["asset_count"] == 1
    assert float(wallet["current_value"]) == 100.0


# UTC+14 and UTC-11: 25 hours apart, so their dates always differ.
AHEAD, BEHIND = "Pacific/Kiritimati", "Pacific/Pago_Pago"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sweep_zone", "workspace_zone", "sell_in_days", "priced"),
    [
        # The sweep's date is already the sale day, the workspace's is the
        # day before: the holding is still held there and gets its price.
        (AHEAD, BEHIND, 1, True),
        # The workspace has reached the sale day while the sweep's date is
        # behind: the holding is sold there and is left alone.
        (BEHIND, AHEAD, 0, False),
    ],
)
async def test_the_price_sweep_holds_each_sale_to_its_workspace_date(
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
    sweep_zone: str,
    workspace_zone: str,
    sell_in_days: int,
    priced: bool,
):
    test_workspace.timezone = workspace_zone
    selling = Asset(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Selling", type="investment", currency="USD",
        valuation_method="market_price", ticker="AAPL", units=Decimal("1"),
        sell_date=today_in(ZoneInfo(workspace_zone)) + timedelta(days=sell_in_days),
    )
    session.add(selling)
    await session.commit()

    provider = FakeMarketProvider({"AAPL": _quote("AAPL", 180.0)})
    with use_resolved_timezone(ZoneInfo(sweep_zone)):
        result = await refresh_all_market_prices(session, market_provider=provider)

    await session.refresh(selling)
    assert result["refreshed"] == (1 if priced else 0)
    assert (selling.last_price == Decimal("180.00")) is priced


@pytest.mark.asyncio
async def test_a_sale_day_that_comes_while_the_provider_answers_is_not_priced(
    session: AsyncSession, test_user: User, test_workspace: Workspace
):
    eve = app_today()
    clock = {"today": eve}

    class MidnightProvider(FakeMarketProvider):
        async def get_latest_closes(self, symbols):
            # The workspace passes midnight while the quotes are on their way.
            clock["today"] = eve + timedelta(days=1)
            return await super().get_latest_closes(symbols)

    selling = Asset(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Selling", type="investment", currency="USD",
        valuation_method="market_price", ticker="AAPL", units=Decimal("1"),
        sell_date=eve + timedelta(days=1),
    )
    session.add(selling)
    await session.commit()

    provider = MidnightProvider({"AAPL": _quote("AAPL", 180.0)})
    with patch.object(asset_service, "today_in", lambda _zone: clock["today"]):
        await refresh_all_market_prices(session, market_provider=provider)

    await session.refresh(selling)
    assert provider.batch_calls == 1
    assert selling.last_price is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sale_in_days, behind, expected",
    # behind: how many calendar days the workspace is behind the app's clock.
    [(2, 0, 1), (0, 0, 0), (-3, 0, 0), (-1, 2, 1)],
)
async def test_a_growth_rule_accrues_until_the_sale_day(
    session: AsyncSession, test_user: User, sale_in_days: int, behind: int, expected: int,
):
    """The daily growth task grows a holding until its sale day, never on or after it."""
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock

    from sqlalchemy import select

    from app.tasks import asset_tasks

    app_day = app_today()
    today = app_day - timedelta(days=behind)
    asset = Asset(
        id=uuid.uuid4(),
        user_id=test_user.id,
        name="Growing until sold",
        type="investment",
        currency="BRL",
        valuation_method="growth_rule",
        growth_type="absolute",
        growth_rate=Decimal("1"),
        growth_frequency="daily",
        sell_date=app_day + timedelta(days=sale_in_days),
    )
    session.add(asset)
    await session.flush()
    session.add(AssetValue(
        id=uuid.uuid4(), asset_id=asset.id, amount=Decimal("100"),
        date=today - timedelta(days=1), source="manual",
    ))
    await session.commit()

    @asynccontextmanager
    async def _session():
        yield session

    with patch.object(asset_tasks, "_make_session_maker", return_value=(AsyncMock(), _session)), \
         patch.object(asset_tasks, "get_timezone", new=AsyncMock(return_value=ZoneInfo("UTC"))), \
         patch.object(asset_tasks, "get_workspace_timezone", new=AsyncMock(return_value=ZoneInfo("UTC"))), \
         patch.object(asset_tasks, "today_in", return_value=today):
        assert await asset_tasks._apply_growth_rules() == expected

    rows = (await session.execute(
        select(AssetValue).where(AssetValue.asset_id == asset.id, AssetValue.source == "rule")
    )).scalars().all()
    assert [r.date for r in rows] == ([today] if expected else [])
