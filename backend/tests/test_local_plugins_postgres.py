"""A plugin's call that ends beside a change to the plugin (ADR 0115).

Turning a plugin off and using it again gives its connections another token.
SQLite has no row locks, so the two can't meet there: here each has its own
session, and one is left open while the other runs.
"""
import asyncio
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, text, update

from app.models.access_token import AccessToken
from app.models.notification import Notification
from app.models.plugin_connection import PluginConnection
from app.models.workspace import Workspace
from app.models.workspace_plugin import WorkspacePlugin
from app.plugins import connections, notifications, runner, vault
from app.plugins.manifest import parse_manifest
from app.services import notification_service
from app.tasks.plugin_tasks import sync_due
from tests.test_code_plugins import MANIFEST as CODE_MANIFEST
from tests.test_plugin_notifications_postgres import MANIFEST, PLUGIN, REPLY, _seed
from tests.test_workspace_suspend_lock_postgres import _waits_or_ends

pytestmark = pytest.mark.asyncio
TOKEN = connections._API_TOKEN
LEDGER = parse_manifest({**CODE_MANIFEST, "id": PLUGIN})


@pytest.fixture
def clean_db(postgres_sessions):
    """Each test starts in a fresh per-test PostgreSQL schema."""


async def _with_secrets(sessions) -> PluginConnection:
    connection, _ = await _seed(sessions)
    async with sessions() as session:
        (await session.get_one(PluginConnection, connection.id)).secrets = vault.seal({"api_key": "k", TOKEN: "old"})
        await session.commit()
    return connection


async def _stored(sessions, connection: PluginConnection) -> dict:
    async with sessions() as session:
        return vault.unseal((await session.get_one(PluginConnection, connection.id)).secrets)


async def _hold_workspace(session, connection: PluginConnection) -> None:
    """As `plugins.service` does for every change to a plugin."""
    await session.execute(select(Workspace.id).where(Workspace.id == connection.workspace_id).with_for_update())


async def _call_ends(session, connection: PluginConnection) -> None:
    """What a sync writes once its plugin answered, with the secrets it started with."""
    row = await session.get_one(PluginConnection, connection.id)
    started_with = vault.unseal(row.secrets)
    row.failures = 1
    await connections._keep(session, row, {"secrets": {"refreshed": "yes"}}, started_with)
    await notifications.raise_from(session, row, MANIFEST, "sync", REPLY)


async def test_a_call_that_waited_for_a_change_keeps_the_token_it_gave(postgres_sessions, clean_db):
    connection = await _with_secrets(postgres_sessions)
    async with postgres_sessions() as change, postgres_sessions() as call:
        pid = await call.scalar(text("SELECT pg_backend_pid()"))
        await _hold_workspace(change, connection)
        ending = asyncio.create_task(_call_ends(call, connection))
        await _waits_or_ends(postgres_sessions, ending, pid)
        assert not ending.done()
        [row] = await connections.of_plugin(change, connection.workspace_id, PLUGIN, lock=True)
        row.secrets = vault.seal({"api_key": "k", TOKEN: "new"})
        await change.commit()
        await asyncio.wait_for(ending, timeout=30)
        await call.commit()
    assert await _stored(postgres_sessions, connection) == {"api_key": "k", TOKEN: "new", "refreshed": "yes"}


async def test_a_change_that_waited_for_a_call_keeps_what_it_stored(postgres_sessions, clean_db):
    connection = await _with_secrets(postgres_sessions)
    async with postgres_sessions() as change, postgres_sessions() as call:
        # The change read the connections, to preview it, before the call ended.
        before = await connections.of_plugin(change, connection.workspace_id, PLUGIN)
        assert len(before) == 1
        pid = await change.scalar(text("SELECT pg_backend_pid()"))
        await _call_ends(call, connection)

        async def turn_off() -> None:
            await _hold_workspace(change, connection)
            await connections.drop_tokens(change, connection.workspace_id, PLUGIN)
            await change.commit()

        turning_off = asyncio.create_task(turn_off())
        await _waits_or_ends(postgres_sessions, turning_off, pid)
        assert not turning_off.done()
        await call.commit()
        await asyncio.wait_for(turning_off, timeout=30)
    assert await _stored(postgres_sessions, connection) == {"api_key": "k", "refreshed": "yes"}


async def _beside_a_change(sessions, connection: PluginConnection, other, change_connections) -> None:
    """`other` starts while a change to the plugin holds the workspace, and the change then reaches the connections."""
    async with sessions() as change, sessions() as session:
        before = await connections.of_plugin(change, connection.workspace_id, PLUGIN)  # as `apply` reads them
        pid = await session.scalar(text("SELECT pg_backend_pid()"))
        await _hold_workspace(change, connection)
        running = asyncio.create_task(other(session))
        try:
            await _waits_or_ends(sessions, running, pid)
            assert not running.done() and len(before) == 1
            await asyncio.wait_for(change_connections(change), timeout=10)
            await change.commit()
            await asyncio.wait_for(running, timeout=10)
        finally:
            running.cancel()


async def test_a_call_that_fails_beside_an_update_lets_both_finish(postgres_sessions, clean_db):
    """The failure raises a notification, which needs the workspace the update holds."""
    connection = await _with_secrets(postgres_sessions)

    async def fail(session) -> None:
        row = await session.get_one(PluginConnection, connection.id)
        connections._failed(row, "NeedsAuth: sign in again", needs_auth=True)
        await connections._mirror_status(session, row)
        await session.commit()

    async def update_plugin(session) -> None:
        await connections.follow_manifest(session, connection.workspace_id, connections.ManifestChange(LEDGER), lang="en")

    await _beside_a_change(postgres_sessions, connection, fail, update_plugin)
    async with postgres_sessions() as session:
        kinds = (await session.scalars(select(Notification.kind))).all()
        assert kinds == [notification_service.CONNECTION_ERROR]


async def test_values_saved_beside_a_change_keep_the_token_it_gave(postgres_sessions, clean_db, monkeypatch):
    connection = await _with_secrets(postgres_sessions)
    seen: list[dict] = []

    async def nothing(*_args) -> bool:
        return True

    async def save(session, row, *, name, values) -> tuple[PluginConnection, bool]:
        seen.append(vault.unseal(row.secrets))
        await session.commit()
        return row, False

    monkeypatch.setattr(connections, "_acquire", nothing)
    monkeypatch.setattr(connections, "_release", nothing)
    monkeypatch.setattr(connections, "_update_values", save)

    async def edit(session) -> None:
        row = await session.get_one(PluginConnection, connection.id)
        await connections.update_values(session, row, name=None, values={})

    async def another_token(session) -> None:
        [row] = await connections.of_plugin(session, connection.workspace_id, PLUGIN, lock=True)
        row.secrets = vault.seal({"api_key": "k", TOKEN: "new"})

    await _beside_a_change(postgres_sessions, connection, edit, another_token)
    assert seen == [{"api_key": "k", TOKEN: "new"}]  # the form starts from what the change left


@pytest.mark.parametrize("what", ["disable", "suspension"])
async def test_a_connection_made_beside_one_is_refused(postgres_sessions, clean_db, what):
    """Read before it and written after it, the connection would keep a key into the workspace nobody revokes."""
    connection, owner = await _seed(postgres_sessions)
    workspace_id = connection.workspace_id
    async with postgres_sessions() as session:
        await session.delete(await session.get_one(PluginConnection, connection.id))
        session.add(WorkspacePlugin(
            workspace_id=workspace_id, plugin_id=PLUGIN, name={"en": "Ledger"}, version="1.0.0", commit="1" * 40,
            source="local", manifest=LEDGER.model_dump(mode="json"),
        ))
        await session.commit()

    async def connect(session) -> None:
        with pytest.raises(connections.PluginConnectionError, match="off" if what == "disable" else "suspended"):
            await connections.create(
                session, workspace_id=workspace_id, user_id=owner.id, can_write=True, plugin_id=PLUGIN,
                integration_key="keys", name="", values={"api_key": "k"}, lang="en",
            )

    async def stop(session) -> None:
        if what == "suspension":
            await session.execute(update(Workspace).values(status="suspended"))
            return
        await session.execute(update(WorkspacePlugin).values(enabled=False))
        await connections.drop_tokens(session, workspace_id, PLUGIN)

    async with postgres_sessions() as change, postgres_sessions() as session:
        pid = await session.scalar(text("SELECT pg_backend_pid()"))
        await _hold_workspace(change, connection)
        connecting = asyncio.create_task(connect(session))
        try:
            await _waits_or_ends(postgres_sessions, connecting, pid)
            await asyncio.wait_for(stop(change), timeout=10)
            await change.commit()
            await asyncio.wait_for(connecting, timeout=10)
        finally:
            connecting.cancel()
    async with postgres_sessions() as session:
        assert (await session.scalars(select(PluginConnection.id))).all() == []
        assert (await session.scalars(select(AccessToken.id))).all() == []


async def _syncing(sessions, monkeypatch, *, connections_: int = 1) -> PluginConnection:
    """A plugin that is on, and its due connections, each with a token of its own."""
    first, owner = await _seed(sessions)
    async with sessions() as session:
        session.add(WorkspacePlugin(
            workspace_id=first.workspace_id, plugin_id=PLUGIN, name={"en": "Ledger"}, version="1.0.0", commit="a" * 40,
            source="local", manifest=LEDGER.model_dump(mode="json"),
        ))
        rows = [await session.get_one(PluginConnection, first.id)]
        rows += [
            PluginConnection(workspace_id=first.workspace_id, plugin_id=PLUGIN, integration="keys", name=f"More {n}")
            for n in range(connections_ - 1)
        ]
        session.add_all(rows)
        for row in rows:
            row.created_by, row.status, row.secrets = owner.id, "active", vault.seal({"api_key": "k"})
        await session.flush()
        await connections.follow_manifest(session, first.workspace_id, connections.ManifestChange(LEDGER), lang="en")
        await session.commit()

    async def yes(*_args) -> bool:
        return True

    monkeypatch.setattr(connections, "_acquire", yes)
    monkeypatch.setattr(connections, "_release", yes)
    monkeypatch.setattr(runner.RunnerClient, "__init__", lambda self: None)
    monkeypatch.setattr(runner.RunnerClient, "__aexit__", AsyncMock(return_value=None))
    return first


async def test_a_call_that_ends_after_off_and_on_again_is_not_a_refused_key(postgres_sessions, clean_db, monkeypatch):
    """The same copy is back, with another token: the old one's 401 would stop the schedule for good."""
    connection = await _syncing(postgres_sessions, monkeypatch)

    async def call(self, *args, **kwargs) -> None:
        async with postgres_sessions() as change:
            await connections.drop_tokens(change, connection.workspace_id, PLUGIN)
            await connections.follow_manifest(
                change, connection.workspace_id, connections.ManifestChange(LEDGER), lang="en"
            )
            await change.commit()
        raise runner.PluginCallFailed("AuthError", "401: the token was revoked")

    monkeypatch.setattr(runner.RunnerClient, "call", call)
    async with postgres_sessions() as session:
        with pytest.raises(connections.ConnectionBusy):
            await connections.sync(session, await session.get_one(PluginConnection, connection.id))
    async with postgres_sessions() as session:
        after = await session.get_one(PluginConnection, connection.id)
        assert (after.status, after.failures, after.last_error) == ("active", 0, None)


async def test_the_workspace_is_free_again_while_the_next_connection_runs(postgres_sessions, clean_db, monkeypatch):
    """The schedule goes on with the same session: a lock left behind would outlast the next plugin's call."""
    connection = await _syncing(postgres_sessions, monkeypatch, connections_=2)
    calls = 0

    async def call(self, *args, **kwargs) -> dict:
        nonlocal calls
        calls += 1
        async with postgres_sessions() as other:
            if calls == 1:
                await other.execute(update(WorkspacePlugin).values(commit="b" * 40))
                await other.commit()
                raise runner.PluginCallFailed("AuthError", "401")
            await other.execute(
                select(Workspace.id).where(Workspace.id == connection.workspace_id).with_for_update(nowait=True)
            )
        return {}

    monkeypatch.setattr(runner.RunnerClient, "call", call)
    async with postgres_sessions() as session:
        assert await sync_due(session) == 1
    assert calls == 2
