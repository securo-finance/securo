"""Dismissing a split suggestion waits for a refresh that may withdraw it (#1355)."""

import asyncio
import uuid
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.core.app_clock import app_timezone, app_today
from app.models.asset import Asset
from app.models.asset_split_suggestion import AssetSplitSuggestion
from app.models.asset_transaction import AssetTransaction
from app.services import asset_split_detection, asset_split_suggestion_service, asset_transaction_service


@pytest_asyncio.fixture
async def session(postgres_sessions):
    async with postgres_sessions() as session:
        yield session
        await session.rollback()


@pytest.fixture
def clean_db(postgres_sessions):
    """The shared fixtures use this test's fresh PostgreSQL schema."""


async def _suggested(session, user, workspace) -> tuple[uuid.UUID, uuid.UUID]:
    """A holding quoted at 5.00 with a pending 1-for-100 seen from 497.92."""
    asset = Asset(
        id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, name="Lyxor", type="stock",
        currency="EUR", valuation_method="market_price", ticker="LYP5.DE", units=Decimal("1.63"),
        last_price=Decimal("5"), last_price_at=datetime.combine(app_today(), time(), tzinfo=app_timezone()),
        position=0,
    )
    session.add(asset)
    await session.flush()
    suggestion = AssetSplitSuggestion(
        workspace_id=workspace.id, asset_id=asset.id, ticker="LYP5.DE", date=app_today(), old_units=1,
        new_units=100, source="estimated", price_before=Decimal("497.92"), price_after=Decimal("5"),
    )
    session.add_all([
        suggestion,
        AssetTransaction(
            asset_id=asset.id, workspace_id=workspace.id, kind="buy", quantity=Decimal("1.63"),
            price=Decimal("462"), fee=Decimal("0"), date=app_today() - timedelta(days=60),
            source="manual", created_at=datetime.now(timezone.utc),
        ),
    ])
    await session.commit()
    return asset.id, suggestion.id


async def _price_comes_back(session, asset: Asset) -> None:
    await asset_split_detection.record_jump(session, asset, Decimal("497.92"), app_today(), None)


@pytest.mark.asyncio
async def test_a_dismissal_is_not_confirmed_and_then_deleted_by_a_refresh(
    session, postgres_sessions, test_user, test_workspace
):
    asset_id, suggestion_id = await _suggested(session, test_user, test_workspace)
    workspace_id = test_workspace.id

    async def dismiss():
        async with postgres_sessions() as dismissing:
            await asset_split_suggestion_service.dismiss(dismissing, workspace_id, suggestion_id)

    async with postgres_sessions() as refreshing:
        asset = await asset_transaction_service._lock_asset(refreshing, asset_id, workspace_id)
        assert asset is not None
        await _price_comes_back(refreshing, asset)
        # Decided, not written yet: the row is still there and unlocked.
        assert refreshing.deleted
        dismissing = asyncio.create_task(dismiss())
        try:
            done, _ = await asyncio.wait({dismissing}, timeout=1)
            assert not done, "dismissed while the refresh was withdrawing it"
            await refreshing.commit()
            # Withdrawn first: the person is told it is gone, not that it was dismissed.
            with pytest.raises(LookupError):
                await asyncio.wait_for(dismissing, timeout=10)
        finally:
            await refreshing.rollback()
            if not dismissing.done():
                dismissing.cancel()
            await asyncio.gather(dismissing, return_exceptions=True)


@pytest.mark.asyncio
async def test_a_refresh_after_a_dismissal_keeps_it(session, postgres_sessions, test_user, test_workspace):
    asset_id, suggestion_id = await _suggested(session, test_user, test_workspace)
    workspace_id = test_workspace.id

    async with postgres_sessions() as dismissing:
        await asset_split_suggestion_service.dismiss(dismissing, workspace_id, suggestion_id)
    async with postgres_sessions() as refreshing:
        asset = await asset_transaction_service._lock_asset(refreshing, asset_id, workspace_id)
        assert asset is not None
        await _price_comes_back(refreshing, asset)
        await refreshing.commit()

    async with postgres_sessions() as reader:
        kept = await reader.scalar(select(AssetSplitSuggestion).where(AssetSplitSuggestion.id == suggestion_id))
    assert kept is not None and kept.status == "dismissed"
