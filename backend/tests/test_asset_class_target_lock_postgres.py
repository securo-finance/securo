"""Asset-class target writes serialize on the workspace row, against PostgreSQL."""

import asyncio
from decimal import Decimal

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import select

from app.models.workspace import Workspace
from app.schemas.asset_class import AssetClassCreate
from app.services import asset_class_service


@pytest_asyncio.fixture
async def session(postgres_sessions):
    async with postgres_sessions() as session:
        yield session
        await session.rollback()


@pytest.fixture
def clean_db(postgres_sessions):
    """Each test starts in a fresh per-test PostgreSQL schema."""


@pytest.mark.asyncio
async def test_target_write_waits_for_the_workspace_lock(
    session, postgres_sessions, test_user, test_workspace
):
    await asset_class_service.create_class(
        session,
        test_workspace.id,
        test_user.id,
        AssetClassCreate(name="Existing", target_percentage=Decimal("60")),
    )

    async def create_after_lock():
        async with postgres_sessions() as request_session:
            return await asset_class_service.create_class(
                request_session,
                test_workspace.id,
                test_user.id,
                AssetClassCreate(name="Concurrent", target_percentage=Decimal("30")),
            )

    async with postgres_sessions() as holder:
        await holder.execute(
            select(Workspace.id)
            .where(Workspace.id == test_workspace.id)
            .with_for_update()
        )
        request = asyncio.create_task(create_after_lock())
        try:
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.shield(request), timeout=1)
        finally:
            await holder.rollback()

    created = await asyncio.wait_for(request, timeout=30)
    assert created.target_percentage == Decimal("30")

    with pytest.raises(HTTPException) as refused:
        await asset_class_service.create_class(
            session,
            test_workspace.id,
            test_user.id,
            AssetClassCreate(name="Over cap", target_percentage=Decimal("20")),
        )
    assert refused.value.status_code == 422
