"""Account lifecycle operations must not wait for a slow bank sync."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import select, update

from app.models.account import Account
from app.models.account_connection_link import AccountConnectionLink
from app.models.bank_connection import BankConnection
from app.services.account_service import AccountConnectionBusyError, close_account, reopen_account


@pytest_asyncio.fixture
async def session(postgres_sessions):
    async with postgres_sessions() as session:
        yield session
        await session.rollback()


@pytest.fixture
def clean_db(postgres_sessions):
    """Each test has its own PostgreSQL schema."""


@pytest_asyncio.fixture
async def feed(session, test_account, test_workspace):
    assert test_account.connection_id is not None
    link = AccountConnectionLink(
        workspace_id=test_workspace.id,
        account_id=test_account.id,
        connection_id=test_account.connection_id,
        external_id="acc-ext-123",
        status="active",
        is_primary_feed=True,
        last_synced_at=datetime.now(timezone.utc),
    )
    session.add(link)
    await session.commit()
    return link


@pytest.mark.asyncio
async def test_close_does_not_wait_for_the_connection_lock(
    session, postgres_sessions, test_account, test_workspace, feed,
):
    checkpoint = feed.last_synced_at
    async with postgres_sessions() as syncing:
        await syncing.execute(
            select(BankConnection.id)
            .where(BankConnection.id == feed.connection_id)
            .with_for_update()
        )
        closed = await asyncio.wait_for(
            close_account(session, test_account.id, test_workspace.id), timeout=2
        )
        assert closed is not None and closed.is_closed
        await session.refresh(feed)
        assert feed.last_synced_at == checkpoint


@pytest.mark.asyncio
@pytest.mark.parametrize("locked_row", ["connection", "link", "account"])
async def test_reopen_returns_busy_without_changing_the_checkpoint(
    session, postgres_sessions, test_account, test_workspace, feed, locked_row,
):
    account_id = test_account.id
    workspace_id = test_workspace.id
    link_id = feed.id
    closed = await close_account(session, account_id, workspace_id)
    assert closed is not None and closed.closed_at is not None
    closed_at = closed.closed_at
    checkpoint = closed_at + timedelta(days=1)
    await session.execute(
        update(AccountConnectionLink)
        .where(AccountConnectionLink.id == link_id)
        .values(last_synced_at=checkpoint)
    )
    await session.commit()

    locks = {
        "connection": select(BankConnection.id).where(BankConnection.id == feed.connection_id),
        "link": select(AccountConnectionLink.id).where(AccountConnectionLink.id == link_id),
        "account": select(Account.id).where(Account.id == account_id),
    }
    async with postgres_sessions() as syncing:
        await syncing.execute(locks[locked_row].with_for_update())
        with pytest.raises(AccountConnectionBusyError):
            await asyncio.wait_for(reopen_account(session, account_id, workspace_id), timeout=2)

        # The failed request rolled back, including any earlier locks. Reuse
        # the same session to confirm the account and feed were left unchanged.
        current = await session.get(Account, account_id)
        current_feed = await session.get(AccountConnectionLink, link_id)
        assert current is not None and current.is_closed and current.closed_at == closed_at
        assert current_feed is not None and current_feed.last_synced_at == checkpoint
        await session.rollback()

    reopened = await reopen_account(session, account_id, workspace_id)
    assert reopened is not None and not reopened.is_closed and reopened.closed_at is None
    current_feed = await session.get(AccountConnectionLink, link_id)
    assert current_feed is not None and current_feed.last_synced_at == closed_at
