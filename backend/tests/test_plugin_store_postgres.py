"""A plugin's store where SQLite can't go (ADR 0118): saves that meet, a removal beside a save, and row security.

The plugin's code runs on the real runner, one call of it at a time or four, as PLUGINS_CALLS_PER_PLUGIN says.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import uuid
from typing import Any

import httpx
import pytest
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import DBAPIError

from app.models.plugin_store import PluginStoreEntry
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from app.models.workspace_plugin import WorkspacePlugin
from app.plugins import runner, storage
from app.plugins.manifest import parse_manifest
from app.services import plugin_action_service
from app.services.plugin_action_service import ActionFailed
from plugin_runner.config import RunnerSettings
from plugin_runner.main import create_app
from tests.test_code_plugins import EGRESS_SECRET, PLUGIN, RUNNER_TOKEN, V1
from tests.test_plugin_store import MANIFEST, _archive
from tests.test_row_security_postgres import A, B, stack  # noqa: F401 - the restricted role, as a fixture
from tests.test_workspace_suspend_lock_postgres import _waits_or_ends

pytestmark = pytest.mark.asyncio


@pytest.fixture
def clean_db(postgres_sessions):
    """Each test starts in a fresh per-test PostgreSQL schema."""


def _runner(monkeypatch, tmp_path, calls_per_plugin: int) -> None:
    app = create_app(RunnerSettings(
        token=RUNNER_TOKEN, egress_secret=EGRESS_SECRET, data_dir=tmp_path / "runner", call_timeout=20,
        calls_per_plugin=calls_per_plugin, max_calls=8,
    ))
    transport = httpx.ASGITransport(app=app)

    class Client(runner.RunnerClient):
        def __init__(self, transport_=None):  # noqa: D401 - same shape as the real one
            self._client = httpx.AsyncClient(base_url="http://runner", headers={"Authorization": f"Bearer {RUNNER_TOKEN}"}, transport=transport)

    monkeypatch.setattr(runner, "RunnerClient", Client)
    monkeypatch.setattr(runner, "configured", lambda: True)


def _user(name: str) -> User:
    return User(id=uuid.uuid4(), email=f"{name}-{uuid.uuid4().hex[:6]}@example.com", hashed_password="x", is_active=True, is_verified=True)


async def _seed(sessions, *, workspace_id: uuid.UUID | None = None) -> tuple[uuid.UUID, list[uuid.UUID]]:
    """A workspace with the plugin installed, on the runner too, and three people who can change it."""
    people = [_user("owner"), _user("editor"), _user("other-editor")]
    workspace = Workspace(id=workspace_id or uuid.uuid4(), name="Shared")
    async with sessions() as session:
        session.add_all([*people, workspace])
        await session.flush()
        session.add_all(WorkspaceMember(workspace_id=workspace.id, user_id=p.id, role="owner" if n == 0 else "editor") for n, p in enumerate(people))
        manifest = parse_manifest(copy.deepcopy(MANIFEST))
        session.add(WorkspacePlugin(
            workspace_id=workspace.id, plugin_id=PLUGIN, name={"en": "Keeper"}, version="1.0.0", commit=V1,
            manifest=manifest.model_dump(mode="json"),
        ))
        await session.commit()
    archive = _archive()
    async with runner.RunnerClient() as client:
        await client.install(PLUGIN, commit=V1, sha256=hashlib.sha256(archive).hexdigest(), archive=archive,
                             entrypoint="keeper:plugin", lockfile=None, hosts=[])
    return workspace.id, [p.id for p in people]


async def _save(sessions, workspace_id: uuid.UUID, user_id: uuid.UUID, args: dict[str, Any]) -> Any:
    async with sessions() as session:
        answer = await plugin_action_service.run_action(
            session, workspace_id, user_id, PLUGIN, "save", commit=V1, args=args, lang="en", saves=True,
        )
        return json.loads(answer)


async def _kept(sessions) -> dict[str, Any]:
    async with sessions() as session:
        return {row.key: row.value for row in (await session.scalars(select(PluginStoreEntry))).all()}


@pytest.mark.parametrize("calls_per_plugin", [1, 4])
@pytest.mark.parametrize("who", ["two tabs of one person", "three people", "two quick clicks"])
async def test_saves_from_one_version_at_the_same_moment_keep_one(postgres_sessions, clean_db, monkeypatch, tmp_path, calls_per_plugin, who):
    _runner(monkeypatch, tmp_path, calls_per_plugin)
    workspace_id, people = await _seed(postgres_sessions)
    await _save(postgres_sessions, workspace_id, people[0], {"do": "write", "set": {"plan": "start"}})
    async with postgres_sessions() as session:
        start = (await session.scalars(select(PluginStoreEntry))).one().version
    savers = {"two tabs of one person": people[:1] * 2, "three people": people, "two quick clicks": people[:1] * 2}[who]
    # Each lingers in the plugin, so with room for four they are all in there at once.
    outcomes = await asyncio.gather(*(
        _save(postgres_sessions, workspace_id, user, {"do": "write", "set": {"plan": f"from {n}", "extra": n}, "versions": {"plan": start}, "linger": 0.3})
        for n, user in enumerate(savers)
    ), return_exceptions=True)
    saved = [n for n, outcome in enumerate(outcomes) if not isinstance(outcome, BaseException)]
    refused = [outcome for outcome in outcomes if isinstance(outcome, BaseException)]
    assert len(saved) == 1, outcomes
    assert all(isinstance(e, ActionFailed) and e.problem == "conflict" for e in refused), refused
    # All of the one that won, nothing of the others.
    assert await _kept(postgres_sessions) == {"plan": f"from {saved[0]}", "extra": saved[0]}


async def test_the_limits_count_what_savers_at_the_same_moment_add_together(postgres_sessions, clean_db, monkeypatch, tmp_path):
    _runner(monkeypatch, tmp_path, 4)
    monkeypatch.setattr(storage, "MAX_VALUES", 3)
    workspace_id, people = await _seed(postgres_sessions)
    outcomes = await asyncio.gather(*(
        _save(postgres_sessions, workspace_id, user, {"do": "write", "set": {f"{n}.a": 1, f"{n}.b": 2}, "linger": 0.3})
        for n, user in enumerate(people[:2])
    ), return_exceptions=True)
    assert sorted(type(o).__name__ if isinstance(o, BaseException) else "saved" for o in outcomes) == ["ActionFailed", "saved"]
    assert len(await _kept(postgres_sessions)) == 2


async def test_a_removal_after_the_plugin_answered_leaves_nothing_of_the_save(postgres_sessions, clean_db, monkeypatch, tmp_path):
    """The save holds the workspace and the plugin's row until it commits: the removal waits, then takes it all."""
    _runner(monkeypatch, tmp_path, 1)
    workspace_id, people = await _seed(postgres_sessions)
    holding, release = asyncio.Event(), asyncio.Event()
    real = storage.save

    async def save_and_wait(*args, **kwargs):
        await real(*args, **kwargs)
        holding.set()
        await release.wait()

    monkeypatch.setattr(storage, "save", save_and_wait)
    saving = asyncio.create_task(_save(postgres_sessions, workspace_id, people[0], {"do": "write", "set": {"plan": 1}}))
    await asyncio.wait_for(holding.wait(), 20)
    async with postgres_sessions() as removal:
        pid = await removal.scalar(text("SELECT pg_backend_pid()"))

        async def remove():
            # As `plugins.service.apply` removes one: the workspace first.
            await removal.execute(select(Workspace.id).where(Workspace.id == workspace_id).with_for_update())
            await storage.drop(removal, workspace_id, PLUGIN)
            await removal.execute(delete(WorkspacePlugin).where(WorkspacePlugin.workspace_id == workspace_id))
            await removal.commit()

        removing = asyncio.create_task(remove())
        await _waits_or_ends(postgres_sessions, removing, pid)
        assert not removing.done()
        release.set()
        await asyncio.wait_for(saving, 20)
        await asyncio.wait_for(removing, 20)
    assert await _kept(postgres_sessions) == {}


async def test_a_save_after_a_removal_keeps_nothing(postgres_sessions, clean_db, monkeypatch, tmp_path):
    _runner(monkeypatch, tmp_path, 1)
    workspace_id, people = await _seed(postgres_sessions)
    real = runner.RunnerClient.call

    async def removed_meanwhile(self, *args, **kwargs):
        answer = await real(self, *args, **kwargs)
        async with postgres_sessions() as removal:
            await removal.execute(select(Workspace.id).where(Workspace.id == workspace_id).with_for_update())
            await storage.drop(removal, workspace_id, PLUGIN)
            await removal.execute(delete(WorkspacePlugin).where(WorkspacePlugin.workspace_id == workspace_id))
            await removal.commit()
        return answer

    monkeypatch.setattr(runner.RunnerClient, "call", removed_meanwhile)
    with pytest.raises(ActionFailed) as refused:
        await _save(postgres_sessions, workspace_id, people[0], {"do": "write", "set": {"plan": 1}})
    assert refused.value.problem == "gone"
    assert await _kept(postgres_sessions) == {}


async def test_an_update_committed_right_before_the_save_is_seen(postgres_sessions, clean_db, monkeypatch, tmp_path):
    """After the check that follows the plugin's answer, and before the plugin's row is held for the save."""
    _runner(monkeypatch, tmp_path, 1)
    workspace_id, people = await _seed(postgres_sessions)
    real = storage.installed_for_saving

    async def updated_first(session, workspace, plugin_id):
        async with postgres_sessions() as owner:
            await owner.execute(update(WorkspacePlugin).where(WorkspacePlugin.workspace_id == workspace).values(commit="2" * 40))
            await owner.commit()
        return await real(session, workspace, plugin_id)

    monkeypatch.setattr(storage, "installed_for_saving", updated_first)
    with pytest.raises(ActionFailed) as refused:
        await _save(postgres_sessions, workspace_id, people[0], {"do": "write", "set": {"plan": 1}})
    assert refused.value.problem == "updated"
    assert await _kept(postgres_sessions) == {}


async def _waits_on_or_ends(sessions, pid: int, task: asyncio.Task) -> None:
    """Return once the task ended, or another session waits on a lock that the backend `pid` holds."""
    async with sessions() as probe:
        for _ in range(400):
            if task.done():
                return
            waiting = await probe.scalar(
                text("SELECT count(*) FROM pg_stat_activity WHERE :pid = ANY(pg_blocking_pids(pid))"), {"pid": pid}
            )
            await probe.rollback()
            if waiting:
                return
            await asyncio.sleep(0.05)
    raise AssertionError("the save neither ended nor waited")


async def _outcome(task: asyncio.Task) -> Any:
    (result,) = await asyncio.gather(task, return_exceptions=True)
    return result


async def test_a_save_beside_the_suspension_of_its_account_never_deadlocks(postgres_sessions, clean_db, monkeypatch, tmp_path):
    """The suspension holds the account's row and then the workspaces (ADR 0060). The save holds the workspace and
    only reads the account, so one goes after the other: saved first, or refused after."""
    _runner(monkeypatch, tmp_path, 1)
    workspace_id, people = await _seed(postgres_sessions)
    async with postgres_sessions() as operator:
        pid = await operator.scalar(text("SELECT pg_backend_pid()"))
        await operator.execute(select(User.id).where(User.id == people[0]).with_for_update())
        save = asyncio.create_task(_save(postgres_sessions, workspace_id, people[0], {"do": "write", "set": {"plan": 1}}))
        try:
            await _waits_on_or_ends(postgres_sessions, pid, save)
            await operator.execute(text("SET LOCAL lock_timeout = '5s'"))
            await operator.execute(select(Workspace.id).where(Workspace.id == workspace_id).with_for_update())
            await operator.execute(update(Workspace).where(Workspace.id == workspace_id).values(account_suspended_at=func.now()))
            await operator.commit()
        finally:
            result = await _outcome(save)
    if isinstance(result, BaseException):
        assert isinstance(result, ActionFailed) and result.problem == "forbidden", result
        assert await _kept(postgres_sessions) == {}
    else:
        assert await _kept(postgres_sessions) == {"plan": 1}


async def test_a_save_beside_a_change_that_holds_the_workspace_and_then_writes_a_members_row_never_deadlocks(postgres_sessions, clean_db, monkeypatch, tmp_path):
    """As removing a plugin does when it takes a member's theme away, or an owner changing the workspace's currency:
    the save waits for the workspace holding nothing of the member's, so the change goes on, and the save after it."""
    _runner(monkeypatch, tmp_path, 1)
    workspace_id, people = await _seed(postgres_sessions)
    async with postgres_sessions() as owner:
        pid = await owner.scalar(text("SELECT pg_backend_pid()"))
        await owner.execute(select(Workspace.id).where(Workspace.id == workspace_id).with_for_update())
        save = asyncio.create_task(_save(postgres_sessions, workspace_id, people[1], {"do": "write", "set": {"plan": 1}}))
        try:
            await _waits_on_or_ends(postgres_sessions, pid, save)
            await owner.execute(text("SET LOCAL lock_timeout = '5s'"))
            await owner.execute(update(User).where(User.id == people[1]).values(theme=None))
            await owner.commit()
        finally:
            result = await _outcome(save)
    assert result == {"wrote": True}, result
    assert await _kept(postgres_sessions) == {"plan": 1}


async def test_a_value_saved_elsewhere_after_the_call_read_it_refuses_the_calls_save(postgres_sessions, clean_db, monkeypatch, tmp_path):
    """A write without a version saves from the one the call read: a save made elsewhere since refuses it."""
    _runner(monkeypatch, tmp_path, 1)
    workspace_id, people = await _seed(postgres_sessions)
    await _save(postgres_sessions, workspace_id, people[0], {"do": "write", "set": {"plan": "start"}})
    real = storage.Access.answer

    async def then_saved_elsewhere(self, question):
        answer = await real(self, question)
        if question.get("op") == "entry" and self.writable:
            async with postgres_sessions() as other:
                await storage.save(other, workspace_id, PLUGIN, [{"op": "set", "key": "plan", "value": "theirs"}])
                await other.commit()
        return answer

    monkeypatch.setattr(storage.Access, "answer", then_saved_elsewhere)
    with pytest.raises(ActionFailed) as refused:
        await _save(postgres_sessions, workspace_id, people[1], {"do": "write", "read": ["plan"], "set": {"plan": "mine"}})
    assert refused.value.problem == "conflict"
    assert await _kept(postgres_sessions) == {"plan": "theirs"}


async def test_a_page_comes_in_byte_order_whatever_the_databases_language(postgres_sessions, clean_db):
    workspace_id = uuid.uuid4()
    async with postgres_sessions() as session:
        session.add(Workspace(id=workspace_id, name="Ordered"))
        await session.flush()
        await storage.save(session, workspace_id, PLUGIN, [{"op": "set", "key": key, "value": key} for key in ("b", "B", "a-b", "a_b", "a.b", "A")])
        await session.commit()
        access = storage.Access(session, workspace_id, PLUGIN, writable=False)
        keys, after = [], None
        while True:
            page = await access.answer({"op": "list", "limit": 2, **({"after": after} if after else {})})
            keys += [item["key"] for item in page["items"]]
            if (after := page["next"]) is None:
                break
    assert keys == sorted(["b", "B", "a-b", "a_b", "a.b", "A"])


async def test_a_backup_restored_on_postgres_brings_the_store_back(postgres_sessions, clean_db):
    from app.services import backup_service
    from app.schemas.backup import BackupContent, BackupRestoreMode

    workspace_id, owner = uuid.uuid4(), _user("owner")
    async with postgres_sessions() as session:
        session.add_all([owner, Workspace(id=workspace_id, name="Kept")])
        await session.flush()
        session.add(WorkspaceMember(workspace_id=workspace_id, user_id=owner.id, role="owner"))
        await storage.save(session, workspace_id, PLUGIN, [
            {"op": "set", "key": "plan", "value": {"goal": 5, "ids": ["x"]}},
            {"op": "set", "key": "s.key", "value": "sk-live-0123456789", "secret": True},
        ])
        await session.commit()
        workspace = await session.get_one(Workspace, workspace_id)
        archive = await backup_service.build_backup_zip(session, workspace, content=BackupContent.data)
    async with postgres_sessions() as session:
        # Over the workspace: the encrypted value stays, the plain one comes back from the archive.
        await storage.save(session, workspace_id, PLUGIN, [{"op": "set", "key": "plan", "value": "changed"}])
        await session.commit()
        workspace = await session.get_one(Workspace, workspace_id)
        await backup_service.restore_backup_bytes(
            session, data=archive, target_user_id=owner.id, current_workspace=workspace,
            content=BackupContent.data, mode=BackupRestoreMode.current_workspace, confirmation="RESTORE",
        )
    async with postgres_sessions() as session:
        rows = {row.key: row for row in (await session.scalars(select(PluginStoreEntry))).all()}
    assert rows["plan"].value == {"goal": 5, "ids": ["x"]} and rows["s.key"].sealed is not None


# --- Row security (ADR 0043) ----------------------------------------------------------


async def _workspaces(stack) -> None:  # noqa: F811
    async with stack.owner() as session:
        session.add_all([Workspace(id=A, name="A"), Workspace(id=B, name="B")])
        await session.flush()
        for workspace_id, value in ((A, "A's"), (B, "B's")):
            await storage.save(session, workspace_id, PLUGIN, [{"op": "set", "key": "plan", "value": value}])
        await session.commit()


async def test_a_call_reads_its_store_only_in_the_workspace_it_is_bound_to(stack):  # noqa: F811
    await _workspaces(stack)
    async with stack.bound(A)() as session:
        own = storage.Access(session, A, PLUGIN, writable=False)
        assert (await own.answer({"op": "entry", "key": "plan"}))["entry"]["value"] == "A's"
        # Even told the other workspace, it finds nothing of it.
        other = storage.Access(session, B, PLUGIN, writable=False)
        assert await other.answer({"op": "entry", "key": "plan"}) == {"entry": None}
        assert await other.answer({"op": "list"}) == {"items": [], "next": None}
    async with stack.app() as session:
        # Bound to none, the store is empty.
        assert await storage.Access(session, A, PLUGIN, writable=False).answer({"op": "entry", "key": "plan"}) == {"entry": None}


async def test_a_save_bound_to_one_workspace_writes_nothing_into_another(stack):  # noqa: F811
    await _workspaces(stack)
    async with stack.bound(A)() as session:
        with pytest.raises(DBAPIError, match="row-level security"):
            await storage.save(session, B, PLUGIN, [{"op": "set", "key": "new", "value": 1}])
        await session.rollback()
        await storage.save(session, A, PLUGIN, [{"op": "set", "key": "plan", "value": "A's, again"}])
        await session.commit()
    async with stack.owner() as session:
        rows = {(row.workspace_id, row.key): row.value for row in (await session.scalars(select(PluginStoreEntry))).all()}
    assert rows == {(A, "plan"): "A's, again", (B, "plan"): "B's"}
