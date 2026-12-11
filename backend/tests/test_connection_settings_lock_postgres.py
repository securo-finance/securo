"""A bank connection's settings are written back whole: a writer must wait for a
sync that is storing its resume point, not overwrite it (two real connections)."""
import asyncio
import uuid
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import select, text

from app.models.account import Account
from app.models.bank_connection import LAST_SYNC_FAILURE_KEY, BankConnection
from app.models.plugin_connection import PluginConnection
from app.plugins import connections, vault
from app.plugins.provider import CLOSED_ACCOUNT_REPLAY_STATES_KEY
from app.services import account_service, connection_service

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def session(postgres_sessions):
    async with postgres_sessions() as session:
        yield session
        await session.rollback()


@pytest.fixture
def clean_db(postgres_sessions):
    """The reused user/data fixtures start in a fresh per-test PostgreSQL schema."""


async def _until_blocked(session, pid: int) -> None:
    """Wait until the backend `pid` is stopped behind another one's lock."""
    for _ in range(200):
        if await session.scalar(text("SELECT cardinality(pg_blocking_pids(:pid)) > 0"), {"pid": pid}):
            return
        await asyncio.sleep(0.02)
    raise AssertionError("the second writer never waited for the first")


@pytest.mark.parametrize("writer", ["settings", "new credentials"])
@pytest.mark.parametrize("provider", ["pluggy", "plugin:acme/plaid"])
async def test_a_writer_keeps_what_a_running_sync_stores(
    postgres_sessions, session, test_user, test_workspace, writer, provider
):
    bank = BankConnection(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, provider=provider,
        external_id="ext", institution_name="Bank", credentials={}, status="active",
        settings={LAST_SYNC_FAILURE_KEY: "old"},
    )
    session.add(bank)
    await session.flush()
    plugin = PluginConnection(
        id=uuid.uuid4(), workspace_id=test_workspace.id, plugin_id="acme/plaid", integration="plaid",
        name="Bank", status="active", config={}, secrets=vault.seal({}), state={}, sync_minutes=360,
        failures=0, bank_connection_id=bank.id, created_by=test_user.id,
    )
    session.add(plugin)
    await session.commit()
    bank_id, plugin_id, workspace_id = bank.id, plugin.id, test_workspace.id
    checkpoint = {"account": {"state": {"transactions_cursor": "c1"}}}

    async with postgres_sessions() as syncing, postgres_sessions() as writing:
        running = await syncing.scalar(
            select(BankConnection).where(BankConnection.id == bank_id).with_for_update()
        )
        # What the request already had in memory before the sync finished.
        # Held until the end: the session alone keeps only a weak reference.
        already_read = await writing.get(BankConnection, bank_id)
        assert already_read is not None
        pid = await writing.scalar(text("SELECT pg_backend_pid()"))

        async def write() -> None:
            if writer == "settings":
                await connection_service.update_connection_settings(
                    writing, bank_id, workspace_id, {"import_pending": False}
                )
            else:
                connection = await writing.get(PluginConnection, plugin_id)
                assert connection is not None
                await connections._forget_bank_failure(writing, connection)
            await writing.commit()

        task = asyncio.create_task(write())
        try:
            await _until_blocked(session, pid)
            running.settings = {**running.settings, CLOSED_ACCOUNT_REPLAY_STATES_KEY: checkpoint}
            await syncing.commit()
            await asyncio.wait_for(task, 10)
        finally:
            # Ended before its session closes, when a check above failed.
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        del already_read

    await session.refresh(bank)
    settings = bank.settings or {}
    assert settings[CLOSED_ACCOUNT_REPLAY_STATES_KEY] == checkpoint
    if writer == "settings":
        assert settings["import_pending"] is False
    else:
        assert LAST_SYNC_FAILURE_KEY not in settings


@pytest.mark.parametrize("removal", ["unlink", "delete"])
async def test_removing_a_connection_waits_for_an_account_being_closed(
    postgres_sessions, session, test_user, test_workspace, removal
):
    """Both take the connection first; the other way round they deadlock."""
    bank = BankConnection(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, provider="pluggy",
        external_id="ext", institution_name="Bank", credentials={}, status="active", settings={},
    )
    session.add(bank)
    await session.flush()
    account = Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, connection_id=bank.id,
        external_id="acc", name="Checking", type="checking", balance=Decimal("10"), currency="USD",
    )
    session.add(account)
    await session.commit()
    bank_id, account_id, workspace_id = bank.id, account.id, test_workspace.id

    async with postgres_sessions() as closing, postgres_sessions() as removing:
        await closing.scalar(select(BankConnection.id).where(BankConnection.id == bank_id).with_for_update())
        pid = await removing.scalar(text("SELECT pg_backend_pid()"))

        async def remove() -> None:
            if removal == "unlink":
                assert await connection_service.unlink_connection(removing, bank_id, workspace_id)
                await removing.commit()
            else:
                assert await connection_service.delete_connection(removing, bank_id, workspace_id)

        task = asyncio.create_task(remove())
        try:
            await _until_blocked(session, pid)
            closed = await asyncio.wait_for(account_service.close_account(closing, account_id, workspace_id), 10)
            assert closed is not None and closed.is_closed
            await asyncio.wait_for(task, 10)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    assert await session.scalar(select(BankConnection.id).where(BankConnection.id == bank_id)) is None
