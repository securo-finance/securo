"""Installed built-in packs follow the pack's updates, never the user's edits (ADR 0079)."""
import json
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.rule import Rule
from app.models.workspace import Workspace
from app.plugins import sync
from app.plugins.manifest import parse_manifest
from app.services.rule_packs import (
    PACKS_DIR,
    REFRESH_BASELINE_VERSION,
    RULES_ADDED_IN,
    built_in_packs,
    get_pack,
    install_rule_pack,
    pack_checksum,
    packs_fingerprint,
    refresh_installed_pack,
    version_tuple,
)
from app.tasks import rule_pack_tasks

SOURCE = "securo/rules-br"


def _br():
    pack = get_pack("BR")
    assert pack is not None
    return pack


@pytest.fixture
def ids(test_user, test_workspace) -> tuple[uuid.UUID, uuid.UUID]:
    return test_workspace.id, test_user.id


def _older_br() -> dict:
    """The BR pack as an earlier release shipped it: iFood only at the start of
    the line, Pix filed as transfers, and no Uber rides rule yet."""
    manifest = json.loads((PACKS_DIR / "br.json").read_text(encoding="utf-8"))
    manifest["version"] = "1.1.0"
    rules = manifest["contributes"]["rules"]
    for rule in rules:
        if rule["key"] == "ifood-rappi":
            rule["conditions"] = [
                {"field": "description", "op": "starts_with", "value": "IFOOD"},
                {"field": "description", "op": "starts_with", "value": "RAPPI"},
            ]
    manifest["contributes"]["rules"] = [r for r in rules if r["key"] != "uber-viagens"] + [
        {
            "key": key, "name": name, "conditions_op": "and",
            "conditions": [{"field": "description", "op": "regex", "value": pattern}],
            "actions": [{"op": "set_category", "value": "transfers"}], "priority": 10,
        }
        for key, name, pattern in (
            ("pix-enviado", "Pix Enviado", "PIX.*ENVIADO"),
            ("pix-recebido", "Pix Recebido", "PIX.*RECEBIDO"),
        )
    ]
    return manifest


async def _install_older(session: AsyncSession, workspace_id, user_id) -> None:
    """Installed by a release before refreshes: nothing recorded on the workspace."""
    manifest = parse_manifest(_older_br())
    plan = await sync.plan_sync(
        session, workspace_id, SOURCE, manifest, lang="pt-BR", create_default_categories=True
    )
    await sync.apply_sync(
        session, workspace_id, user_id, SOURCE, manifest, plan.token,
        lang="pt-BR", create_default_categories=True,
    )
    await session.commit()


async def _rules(session: AsyncSession, workspace_id) -> dict[str, Rule]:
    rows = (
        await session.execute(
            select(Rule).where(Rule.workspace_id == workspace_id).execution_options(populate_existing=True)
        )
    ).scalars().all()
    return {row.name: row for row in rows}


async def _workspace(session: AsyncSession, workspace_id) -> Workspace:
    workspace = await session.get(Workspace, workspace_id, populate_existing=True)
    assert workspace is not None
    return workspace


async def _refresh(session: AsyncSession, workspace_id, user_id):
    result = await refresh_installed_pack(session, await _workspace(session, workspace_id), user_id, _br())
    await session.commit()
    return result


@pytest.mark.asyncio
async def test_refresh_follows_the_pack_and_leaves_the_users_rules(session: AsyncSession, ids):
    workspace_id, user_id = ids
    await _install_older(session, workspace_id, user_id)
    before = await _rules(session, workspace_id)
    # The user edits two pack rules and deletes a third.
    before["Pix Recebido"].priority = 3
    before["Transferência entre contas próprias"].priority = 7
    await session.delete(before["Aluguel"])
    await session.commit()

    result = await _refresh(session, workspace_id, user_id)
    after = await _rules(session, workspace_id)

    # Untouched and dropped by the pack: gone.
    assert "Pix Enviado" not in after
    # Untouched and changed in the pack: the new content.
    assert {c["op"] for c in after["iFood / Rappi"].conditions} == {"contains"}
    # Edited and dropped by the pack: kept, now the user's own.
    assert after["Pix Recebido"].priority == 3
    assert after["Pix Recebido"].source is None
    # Edited and still in the pack: kept as the user left it.
    assert after["Transferência entre contas próprias"].priority == 7
    assert after["Transferência entre contas próprias"].source == SOURCE
    # Added to the pack after the version the workspace had: created once.
    assert after["Uber (viagens)"].source == SOURCE
    # Deleted by the user from the older pack: stays deleted.
    assert "Aluguel" not in after
    assert (result.created, result.deleted, result.released) == (1, 1, 1)
    assert result.updated >= 1
    # The workspace now records the pack it has.
    recorded = (await _workspace(session, workspace_id)).rule_packs_applied
    assert recorded == {SOURCE: {"version": _br().manifest.version, "checksum": pack_checksum(_br())}}


@pytest.mark.asyncio
async def test_a_new_rule_the_user_deleted_after_the_refresh_stays_deleted(session: AsyncSession, ids):
    workspace_id, user_id = ids
    await _install_older(session, workspace_id, user_id)
    await _refresh(session, workspace_id, user_id)
    await session.delete((await _rules(session, workspace_id))["Uber (viagens)"])
    # A later release changes the pack's content again.
    await session.execute(
        update(Workspace).where(Workspace.id == workspace_id).values(
            rule_packs_applied={SOURCE: {"version": _br().manifest.version, "checksum": "older"}}
        )
    )
    await session.commit()

    result = await _refresh(session, workspace_id, user_id)

    assert "Uber (viagens)" not in await _rules(session, workspace_id)
    assert result.created == 0


@pytest.mark.asyncio
async def test_installing_the_pack_records_it_so_a_refresh_changes_nothing(session: AsyncSession, ids):
    workspace_id, user_id = ids
    await install_rule_pack(session, workspace_id, user_id, "BR", "pt-BR", create_missing_categories=True)
    await session.delete((await _rules(session, workspace_id))["Uber (viagens)"])
    await session.commit()

    result = await _refresh(session, workspace_id, user_id)

    assert (result.created, result.updated, result.deleted, result.released) == (0, 0, 0, 0)
    assert "Uber (viagens)" not in await _rules(session, workspace_id)


@pytest.mark.asyncio
async def test_two_packs_installed_keep_both_records(session: AsyncSession, ids):
    workspace_id, user_id = ids
    await install_rule_pack(session, workspace_id, user_id, "BR", "pt-BR", create_missing_categories=True)
    await install_rule_pack(session, workspace_id, user_id, "US", "en", create_missing_categories=True)
    recorded = (await _workspace(session, workspace_id)).rule_packs_applied or {}
    assert set(recorded) == {SOURCE, "securo/rules-us"}


@pytest.mark.asyncio
async def test_refresh_is_a_no_op_once_up_to_date(session: AsyncSession, ids):
    workspace_id, user_id = ids
    await _install_older(session, workspace_id, user_id)
    await _refresh(session, workspace_id, user_id)
    snapshot = {name: (r.conditions, r.priority) for name, r in (await _rules(session, workspace_id)).items()}

    again = await _refresh(session, workspace_id, user_id)

    assert (again.created, again.updated, again.deleted, again.released) == (0, 0, 0, 0)
    assert {name: (r.conditions, r.priority) for name, r in (await _rules(session, workspace_id)).items()} == snapshot


@pytest.mark.asyncio
async def test_refresh_leaves_a_workspace_without_the_pack_alone(session: AsyncSession, ids):
    workspace_id, user_id = ids
    result = await _refresh(session, workspace_id, user_id)
    assert (result.created, result.updated, result.deleted, result.released) == (0, 0, 0, 0)
    assert await _rules(session, workspace_id) == {}


def test_added_rules_are_recorded_against_the_pack():
    for source, added in RULES_ADDED_IN.items():
        pack = next(p for p in built_in_packs().values() if p.source == source)
        keys = {rule.key for rule in pack.rules}
        for key, version in added.items():
            assert key in keys
            assert version_tuple(REFRESH_BASELINE_VERSION) < version_tuple(version) <= version_tuple(pack.manifest.version)


@pytest.mark.asyncio
async def test_refresh_all_walks_every_workspace_with_a_pack(session: AsyncSession, ids):
    from tests.conftest import TestSessionLocal

    workspace_id, user_id = ids
    await _install_older(session, workspace_id, user_id)

    totals = await rule_pack_tasks.refresh_all(TestSessionLocal)

    assert (totals.workspaces, totals.skipped, totals.failed) == (1, 0, 0)
    assert totals.deleted == 2 and totals.created == 1 and totals.updated >= 1
    after = await _rules(session, workspace_id)
    assert "Pix Enviado" not in after and "Uber (viagens)" in after


@pytest.mark.asyncio
async def test_refresh_all_leaves_a_suspended_workspace_pending(session: AsyncSession, ids):
    from tests.conftest import TestSessionLocal

    workspace_id, user_id = ids
    await _install_older(session, workspace_id, user_id)
    await session.execute(update(Workspace).where(Workspace.id == workspace_id).values(status="suspended"))
    await session.commit()

    totals = await rule_pack_tasks.refresh_all(TestSessionLocal)

    assert (totals.workspaces, totals.skipped) == (0, 1)
    assert "Pix Enviado" in await _rules(session, workspace_id)
    assert (await _workspace(session, workspace_id)).rule_packs_applied is None


@pytest.mark.asyncio
async def test_refresh_all_reaches_a_workspace_whose_creator_left(session: AsyncSession, ids):
    from tests.conftest import TestSessionLocal

    workspace_id, user_id = ids
    await _install_older(session, workspace_id, user_id)
    await session.execute(update(Workspace).where(Workspace.id == workspace_id).values(created_by_user_id=None))
    await session.commit()

    totals = await rule_pack_tasks.refresh_all(TestSessionLocal)

    assert (totals.workspaces, totals.skipped, totals.failed) == (1, 0, 0)
    uber = (await _rules(session, workspace_id))["Uber (viagens)"]
    assert uber.user_id == user_id


def _fake_redis(exists: bool, locked: bool = False) -> MagicMock:
    client = MagicMock()
    client.exists = AsyncMock(return_value=exists)
    # SET NX answers None when another run holds the lock.
    client.set = AsyncMock(side_effect=lambda key, *a, **k: None if locked and key == rule_pack_tasks.LOCK_KEY else True)
    client.delete = AsyncMock()
    client.aclose = AsyncMock()
    return client


def _no_engine():
    return patch.object(rule_pack_tasks, "create_async_engine", return_value=MagicMock(dispose=AsyncMock()))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failed,skipped,marked", [(0, 0, True), (1, 0, False), (0, 1, False)]
)
async def test_the_run_marks_the_packs_done_only_when_nothing_is_pending(failed, skipped, marked):
    client = _fake_redis(exists=False)
    totals = rule_pack_tasks.RefreshTotals(workspaces=1, updated=2, deleted=1, failed=failed, skipped=skipped)
    with patch.object(rule_pack_tasks.redis, "from_url", return_value=client), _no_engine(), \
         patch.object(rule_pack_tasks, "refresh_all", AsyncMock(return_value=totals)):
        await rule_pack_tasks._run()
    done_key = f"{rule_pack_tasks.REFRESHED_KEY}:{packs_fingerprint()}"
    assert any(c.args[0] == done_key for c in client.set.await_args_list) is marked
    # The lock is given back either way.
    client.delete.assert_awaited_once_with(rule_pack_tasks.LOCK_KEY)


@pytest.mark.asyncio
async def test_the_run_skips_packs_already_applied():
    refresh = AsyncMock()
    with patch.object(rule_pack_tasks.redis, "from_url", return_value=_fake_redis(exists=True)), _no_engine(), \
         patch.object(rule_pack_tasks, "refresh_all", refresh):
        assert await rule_pack_tasks._run() == "up to date"
    refresh.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_run_steps_aside_while_another_holds_the_lock():
    refresh = AsyncMock()
    client = _fake_redis(exists=False, locked=True)
    with patch.object(rule_pack_tasks.redis, "from_url", return_value=client), _no_engine(), \
         patch.object(rule_pack_tasks, "refresh_all", refresh):
        assert await rule_pack_tasks._run() == "running elsewhere"
    refresh.assert_not_awaited()
    client.delete.assert_not_awaited()


def test_beat_sends_the_refresh_hourly():
    """A startup message can reach a worker still on the previous version."""
    from app.worker import celery_app

    entry = celery_app.conf.beat_schedule["refresh-installed-rule-packs-hourly"]
    assert entry["task"] == "app.tasks.rule_pack_tasks.refresh_installed_rule_packs"
    assert entry["schedule"] == 60 * 60
