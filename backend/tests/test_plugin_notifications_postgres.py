"""What a plugin's call reports against what commits beside it (ADR 0098).

SQLite has no row locks, so there neither a suspension nor the hourly run can
land between a call's notifications and its commit. Here each has its own
session, and the call is left open while the other one runs.
"""
import asyncio
import uuid
from types import SimpleNamespace
from typing import cast

import pytest
from sqlalchemy import select, text

from app.models.access_token import AccessToken
from app.models.notification import Notification
from app.models.plugin_connection import PluginConnection, PluginConnectionRoutine
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from app.plugins import connections, notifications
from app.plugins.manifest import Manifest
from app.services import notification_service
from app.services.notification_service import PluginNotice
from tests.test_workspace_suspend_lock_postgres import _suspend, _user, _waits_or_ends

PLUGIN = "acme/ledger"


@pytest.fixture
def clean_db(postgres_sessions):
    """Each test starts in a fresh per-test PostgreSQL schema."""


async def _seed(sessions, *, routine: bool = False) -> tuple[PluginConnection, User]:
    owner, admin = _user("owner"), _user("admin", is_superuser=True)
    workspace = Workspace(id=uuid.uuid4(), name="Held")
    async with sessions() as session:
        session.add_all([owner, admin, workspace])
        await session.flush()
        session.add(WorkspaceMember(workspace_id=workspace.id, user_id=owner.id, role="owner"))
        connection = PluginConnection(workspace_id=workspace.id, plugin_id=PLUGIN, integration="keys", name="Main")
        session.add(connection)
        if routine:
            await session.flush()
            session.add(PluginConnectionRoutine(connection_id=connection.id, routine="watch", every_minutes=60))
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


def _pause(monkeypatch, module, name: str) -> tuple[asyncio.Event, asyncio.Event]:
    """Stop the first caller of `module.name` once it ran and what it wrote is
    in the database, until the second event is set; the first tells it got there."""
    reached, go_on = asyncio.Event(), asyncio.Event()
    original = getattr(module, name)

    async def paused(session, *args, **kwargs):
        result = await original(session, *args, **kwargs)
        await session.flush()
        if not reached.is_set():
            reached.set()
            await go_on.wait()
        return result

    monkeypatch.setattr(module, name, paused)
    return reached, go_on


async def _both_finish(sessions, first, second, reached: asyncio.Event, go_on: asyncio.Event, caplog) -> None:
    """Run `second` while `first` is stopped halfway, then let both go on."""
    async with sessions() as one, sessions() as two:
        pid = await two.scalar(text("SELECT pg_backend_pid()"))
        started = asyncio.create_task(first(one))
        await asyncio.wait_for(reached.wait(), timeout=30)
        beside = asyncio.create_task(second(two))
        await _waits_or_ends(sessions, beside, pid)
        go_on.set()
        results = await asyncio.wait_for(asyncio.gather(started, beside, return_exceptions=True), timeout=30)
    assert results == [None, None]
    # What a notification runs into is logged, never raised.
    assert not [record for record in caplog.records if record.exc_info]


async def _hold_token_condition(sessions, connection: PluginConnection, source: str) -> None:
    async with sessions() as call:
        await _report(call, connection, source)
        await call.commit()


async def _removed(sessions, connection: PluginConnection) -> bool:
    async with sessions() as session:
        return await session.get(PluginConnection, connection.id) is None


def _removal(connection: PluginConnection):
    async def remove(session) -> None:
        await connections.delete(session, await session.get_one(PluginConnection, connection.id))

    return remove


#: What a call reads of its plugin's manifest to raise what it returned.
MANIFEST = cast(Manifest, SimpleNamespace(
    name={"en": "Ledger"},
    contributes=SimpleNamespace(notifications=[SimpleNamespace(key="expiring", mode="condition")]),
))
REPLY = {"notifications": [{"kind": "expiring", "key": "token", "text": "It expires"}]}


@pytest.mark.asyncio
@pytest.mark.parametrize("other", ["hourly run", "call"])
async def test_a_removal_finishes_beside_what_ends_its_notices(
    postgres_sessions, clean_db, monkeypatch, caplog, other
):
    connection, _ = await _seed(postgres_sessions)
    await _hold_token_condition(postgres_sessions, connection, "sync")

    async def end(session) -> None:
        if other == "call":
            await notification_service.plugin_reported(
                session, connection, source="sync", plugin={"en": "Ledger"}, notices=[], conditions=["expiring"]
            )
        else:
            await notification_service._check_plugins(session, await session.get_one(Workspace, connection.workspace_id))
        await session.commit()

    pause = _pause(monkeypatch, notification_service, "connection_changed")
    await _both_finish(postgres_sessions, _removal(connection), end, *pause, caplog)
    assert await _removed(postgres_sessions, connection)
    assert (await _row(postgres_sessions)).resolved_at is not None


@pytest.mark.asyncio
async def test_a_removal_finishes_beside_a_routine_that_reports(postgres_sessions, clean_db, monkeypatch, caplog):
    """A routine that worked writes its own row, and its connection's only
    when that changed."""
    connection, _ = await _seed(postgres_sessions, routine=True)
    await _hold_token_condition(postgres_sessions, connection, "routine:watch")

    async def run(session) -> None:
        row = await session.get_one(PluginConnection, connection.id)
        (await connections.get_routine(session, row, "watch")).failures = 1
        await notifications.raise_from(session, row, MANIFEST, "routine:watch", REPLY)
        await session.commit()

    pause = _pause(monkeypatch, notifications, "_target")
    await _both_finish(postgres_sessions, run, _removal(connection), *pause, caplog)
    assert await _removed(postgres_sessions, connection)
    assert (await _row(postgres_sessions)).resolved_at is not None


@pytest.mark.asyncio
async def test_a_removal_finishes_beside_its_plugins(postgres_sessions, clean_db, monkeypatch, caplog):
    connection, _ = await _seed(postgres_sessions, routine=True)
    await _hold_token_condition(postgres_sessions, connection, "routine:watch")

    async def remove_plugin(session) -> None:
        # As `plugins.service` does for every change to a plugin.
        await session.execute(select(Workspace.id).where(Workspace.id == connection.workspace_id).with_for_update())
        await connections.delete_all(session, connection.workspace_id, PLUGIN)
        await session.commit()

    pause = _pause(monkeypatch, notification_service, "connection_changed")
    await _both_finish(postgres_sessions, remove_plugin, _removal(connection), *pause, caplog)
    assert await _removed(postgres_sessions, connection)
    assert (await _row(postgres_sessions)).resolved_at is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["update", "removal"])
async def test_a_removal_that_waited_for_its_plugin_reads_what_it_left(postgres_sessions, clean_db, change):
    """It read the connection before the wait. A token an update gave it since
    is revoked, and a connection that went with its plugin is reported as gone."""
    connection, admin = await _seed(postgres_sessions)
    token = AccessToken(
        id=uuid.uuid4(), workspace_id=connection.workspace_id, user_id=admin.id, name="Ledger", token_prefix="new",
        token_hash="new",
    )
    async with postgres_sessions() as plugin, postgres_sessions() as session:
        read = await session.get_one(PluginConnection, connection.id)
        pid = await session.scalar(text("SELECT pg_backend_pid()"))
        await plugin.execute(select(Workspace.id).where(Workspace.id == connection.workspace_id).with_for_update())
        removal = asyncio.create_task(connections.delete(session, read))
        await _waits_or_ends(postgres_sessions, removal, pid)
        assert not removal.done()
        if change == "update":
            plugin.add(token)
            await plugin.flush()
            (await plugin.get_one(PluginConnection, connection.id)).access_token_id = token.id
        else:
            await connections.delete_all(plugin, connection.workspace_id, PLUGIN)
        await plugin.commit()
        assert await asyncio.wait_for(removal, timeout=30) is (change == "update")
    assert await _removed(postgres_sessions, connection)
    if change == "update":
        async with postgres_sessions() as session:
            assert (await session.get_one(AccessToken, token.id)).revoked_at is not None


@pytest.mark.asyncio
async def test_a_plugins_update_finishes_beside_a_call_that_reports(postgres_sessions, clean_db, caplog):
    connection, _ = await _seed(postgres_sessions)

    async def report(session) -> None:
        row = await session.get_one(PluginConnection, connection.id)
        row.failures = 1
        await notifications.raise_from(session, row, MANIFEST, "sync", REPLY)
        await session.commit()

    reached, go_on = asyncio.Event(), asyncio.Event()

    async def update(session) -> None:
        await session.execute(select(Workspace.id).where(Workspace.id == connection.workspace_id).with_for_update())
        reached.set()
        await go_on.wait()
        # What `follow_manifest` writes when the integration's interval changed.
        (await session.get_one(PluginConnection, connection.id)).sync_minutes = 30
        await session.commit()

    await _both_finish(postgres_sessions, update, report, reached, go_on, caplog)
    assert (await _row(postgres_sessions)).resolved_at is None
