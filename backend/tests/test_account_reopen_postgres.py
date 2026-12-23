"""A reopen must not lose its history request to an in-flight sync."""
import asyncio
from datetime import datetime, timezone

import pytest
import pytest_asyncio
from sqlalchemy import select, update

from app.models.account_connection_link import AccountConnectionLink
from app.models.bank_connection import BankConnection
from app.services.account_service import close_account, reopen_account


@pytest_asyncio.fixture
async def session(postgres_sessions):
    async with postgres_sessions() as session:
        yield session
        await session.rollback()


@pytest.fixture
def clean_db(postgres_sessions):
    """Each test has its own PostgreSQL schema."""


@pytest.mark.asyncio
async def test_reopen_waits_for_sync_before_resetting_checkpoint(
    session, postgres_sessions, test_account, test_workspace,
):
    account_id = test_account.id
    connection_id = test_account.connection_id
    workspace_id = test_workspace.id
    assert connection_id is not None
    link = AccountConnectionLink(
        workspace_id=workspace_id,
        account_id=account_id,
        connection_id=connection_id,
        external_id="acc-ext-123",
        status="active",
        is_primary_feed=True,
        last_synced_at=datetime.now(timezone.utc),
    )
    session.add(link)
    await session.commit()
    link_id = link.id
    closed = await close_account(session, account_id, workspace_id)
    assert closed is not None and closed.closed_at is not None
    closed_at = closed.closed_at

    async with postgres_sessions() as syncing:
        await syncing.execute(
            select(BankConnection.id)
            .where(BankConnection.id == connection_id)
            .with_for_update()
        )
        # Simulate the transaction checkpoint being written before a sync
        # releases its connection lock.
        await syncing.execute(
            update(AccountConnectionLink)
            .where(AccountConnectionLink.id == link_id)
            .values(last_synced_at=datetime.now(timezone.utc))
        )
        reopen = asyncio.create_task(reopen_account(session, account_id, workspace_id))
        try:
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.shield(reopen), timeout=0.5)
            await syncing.commit()
        finally:
            await syncing.rollback()
            reopened = await asyncio.wait_for(reopen, timeout=10)

    assert reopened is not None and not reopened.is_closed
    await session.refresh(link)
    assert link.last_synced_at == closed_at
