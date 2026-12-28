"""What a plugin's call reports against what commits beside it (ADR 0098).

SQLite has no row locks, so there neither a suspension nor the hourly run can
land between a call's notifications and its commit. Here each has its own
session, and the call is left open while the other one runs.
"""
import asyncio
import uuid

import pytest
from sqlalchemy import select, text

from app.models.notification import Notification
from app.models.plugin_connection import PluginConnection
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from app.services import notification_service
from app.services.notification_service import PluginNotice
from tests.test_workspace_suspend_lock_postgres import _suspend, _user, _waits_or_ends

PLUGIN = "acme/ledger"


@pytest.fixture
def clean_db(postgres_sessions):
    """Each test starts in a fresh per-test PostgreSQL schema."""


async def _seed(sessions) -> tuple[PluginConnection, User]:
    owner, admin = _user("owner"), _user("admin", is_superuser=True)
    workspace = Workspace(id=uuid.uuid4(), name="Held")
    async with sessions() as session:
        session.add_all([owner, admin, workspace])
        await session.flush()
        session.add(WorkspaceMember(workspace_id=workspace.id, user_id=owner.id, role="owner"))
        connection = PluginConnection(workspace_id=workspace.id, plugin_id=PLUGIN, integration="keys", name="Main")
        session.add(connection)
        await session.commit()
    return connection, admin


async def _report(session, connection: PluginConnection, source: str) -> None:
    await notification_service.plugin_reported(
        session,
        connection,
        source=source,
        plugin={"en": "Ledger"},
        notices=[PluginNotice(kind="expiring", key="token", event=False, data={"text": {"en": "It expires"}})],
        conditions=["expiring"],
    )


async def _row(sessions) -> Notification:
    async with sessions() as session:
        return (await session.scalars(select(Notification))).one()


@pytest.mark.asyncio
async def test_a_suspension_waits_for_the_call_that_reports(postgres_sessions, clean_db):
    connection, admin = await _seed(postgres_sessions)
    async with postgres_sessions() as call:
        await _report(call, connection, "routine:watch")
        await call.commit()
    async with postgres_sessions() as call:
        # Refreshes the row: a new one would lock the workspace by its foreign key.
        await _report(call, connection, "sync")
        task, pid = await _suspend(postgres_sessions, connection.workspace_id, admin.id)
        await _waits_or_ends(postgres_sessions, task, pid)
        waited = not task.done()
        await call.commit()
    await asyncio.wait_for(task, timeout=30)
    assert waited


@pytest.mark.asyncio
async def test_the_hourly_run_leaves_a_condition_a_call_is_taking_over(postgres_sessions, clean_db):
    """Nothing stands behind the row (no plugin is installed here), so the
    hourly run would end it."""
    connection, _ = await _seed(postgres_sessions)
    async with postgres_sessions() as call:
        await _report(call, connection, "routine:watch")
        await call.commit()
    async with postgres_sessions() as call, postgres_sessions() as hourly:
        await _report(call, connection, "sync")
        await asyncio.wait_for(notification_service.evaluate_workspace(hourly, connection.workspace_id), timeout=30)
        await call.commit()
    row = await _row(postgres_sessions)
    assert (row.data["source"], row.resolved_at) == ("sync", None)

    # Once the call is done, the next run looks at it again.
    async with postgres_sessions() as hourly:
        await notification_service.evaluate_workspace(hourly, connection.workspace_id)
    assert (await _row(postgres_sessions)).resolved_at is not None


@pytest.mark.asyncio
async def test_a_call_after_the_hourly_run_reopens_what_it_ended(postgres_sessions, clean_db):
    connection, _ = await _seed(postgres_sessions)
    async with postgres_sessions() as call:
        await _report(call, connection, "routine:watch")
        await call.commit()
    async with postgres_sessions() as call, postgres_sessions() as hourly:
        workspace = await hourly.get(Workspace, connection.workspace_id)
        await notification_service._check_plugins(hourly, workspace)
        await hourly.flush()
        pid = await call.scalar(text("SELECT pg_backend_pid()"))
        task = asyncio.create_task(_report(call, connection, "sync"))
        await _waits_or_ends(postgres_sessions, task, pid)
        assert not task.done()
        await hourly.commit()
        await asyncio.wait_for(task, timeout=30)
        await call.commit()
    row = await _row(postgres_sessions)
    assert (row.data["source"], row.resolved_at) == ("sync", None)
