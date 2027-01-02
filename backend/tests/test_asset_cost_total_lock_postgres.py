"""A valuation and a lot backfill take turns on the holding, on real PostgreSQL."""

import asyncio
import uuid
from datetime import date
from decimal import Decimal

from sqlalchemy import select

from app.models.asset import Asset
from app.models.asset_value import AssetValue
from app.models.user import User
from app.models.workspace import Workspace
from app.schemas.asset import AssetValueCreate
from app.services import asset_service


async def test_backfill_waits_for_a_valuation_being_added(postgres_sessions):
    async with postgres_sessions() as session:
        user = User(id=uuid.uuid4(), email="cost@example.com", hashed_password="x")
        session.add(user)
        await session.flush()
        workspace = Workspace(
            id=uuid.uuid4(), name="Own", kind="personal", created_by_user_id=user.id
        )
        session.add(workspace)
        await session.flush()
        asset = Asset(
            id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, name="Acme",
            type="other", currency="USD", valuation_method="manual", source="manual",
        )
        session.add(asset)
        await session.commit()

    async def _backfill():
        async with postgres_sessions() as session:
            await asset_service.backfill_asset_purchase_history(
                session, asset.id, workspace.id, user.id,
                lots=[(date(2025, 1, 1), Decimal("100")), (date(2025, 3, 1), Decimal("100"))],
            )

    async with postgres_sessions() as adding:
        commit = adding.commit
        backfill: list[asyncio.Task] = []

        async def commit_after_a_backfill_starts():
            backfill.append(asyncio.create_task(_backfill()))
            done, _ = await asyncio.wait(backfill, timeout=1.5)
            assert not done
            await commit()

        adding.commit = commit_after_a_backfill_starts
        await asset_service.add_asset_value(
            adding, asset.id, workspace.id,
            AssetValueCreate(amount=Decimal("150"), date=date(2025, 2, 1)),
        )
    await asyncio.wait_for(backfill[0], timeout=20)

    async with postgres_sessions() as session:
        rows = await session.execute(
            select(AssetValue.date, AssetValue.source).order_by(AssetValue.date)
        )
        assert rows.all() == [(date(2025, 1, 1), "cost"), (date(2025, 2, 1), "manual")]
