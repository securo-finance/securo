"""Installed built-in packs follow the pack's updates, never the user's edits (ADR 0079)."""
import json
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.rule import Rule
from app.plugins import sync
from app.plugins.manifest import parse_manifest
from app.services.rule_packs import (
    PACKS_DIR,
    REFRESH_BASELINE_VERSION,
    RULES_ADDED_IN,
    built_in_packs,
    get_pack,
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

    result = await refresh_installed_pack(session, workspace_id, user_id, _br())
    await session.commit()
    after = await _rules(session, workspace_id)

    # Untouched and dropped by the pack: gone.
    assert "Pix Enviado" not in after
    # Untouched and changed in the pack: the new content.
    ifood = after["iFood / Rappi"]
    assert {c["op"] for c in ifood.conditions} == {"contains"}
    # Edited and dropped by the pack: kept, now the user's own.
    assert after["Pix Recebido"].priority == 3
    assert after["Pix Recebido"].source is None
    # Edited and still in the pack: kept as the user left it.
    assert after["Transferência entre contas próprias"].priority == 7
    assert after["Transferência entre contas próprias"].source == SOURCE
    # Deleted by the user, or added to the pack since: not created.
    assert "Aluguel" not in after
    assert "Uber (viagens)" not in after
    assert result.deleted == 1
    assert result.released == 1
    assert result.updated >= 1


@pytest.mark.asyncio
async def test_refresh_is_a_no_op_once_up_to_date(session: AsyncSession, ids):
    workspace_id, user_id = ids
    await _install_older(session, workspace_id, user_id)
    await refresh_installed_pack(session, workspace_id, user_id, _br())
    await session.commit()
    snapshot = {name: (r.conditions, r.priority) for name, r in (await _rules(session, workspace_id)).items()}

    again = await refresh_installed_pack(session, workspace_id, user_id, _br())

    assert (again.updated, again.deleted, again.released) == (0, 0, 0)
    assert {name: (r.conditions, r.priority) for name, r in (await _rules(session, workspace_id)).items()} == snapshot


@pytest.mark.asyncio
async def test_refresh_leaves_a_workspace_without_the_pack_alone(session: AsyncSession, ids):
    workspace_id, user_id = ids
    result = await refresh_installed_pack(session, workspace_id, user_id, _br())
    assert (result.updated, result.deleted, result.released) == (0, 0, 0)
    assert await _rules(session, workspace_id) == {}


@pytest.mark.asyncio
async def test_rules_added_since_the_applied_version_are_created(session: AsyncSession, ids):
    """An install from before 1.2.0 gets the rules 1.2.0 added; one the user
    deleted from the older pack stays deleted."""
    workspace_id, user_id = ids
    await _install_older(session, workspace_id, user_id)
    await session.delete((await _rules(session, workspace_id))["Aluguel"])
    await session.commit()

    result = await refresh_installed_pack(session, workspace_id, user_id, _br(), added_after="1.1.0")
    await session.commit()
    after = await _rules(session, workspace_id)

    assert "Uber (viagens)" in after and after["Uber (viagens)"].source == SOURCE
    assert result.created == 1
    assert "Aluguel" not in after


@pytest.mark.asyncio
async def test_rules_added_before_the_applied_version_are_not_created(session: AsyncSession, ids):
    """Once 1.2.0 was applied, a 1.2.0 rule the user deleted does not come back."""
    workspace_id, user_id = ids
    await _install_older(session, workspace_id, user_id)

    result = await refresh_installed_pack(session, workspace_id, user_id, _br(), added_after="1.2.0")
    await session.commit()

    assert "Uber (viagens)" not in await _rules(session, workspace_id)
    assert result.created == 0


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

    totals = await rule_pack_tasks.refresh_all(TestSessionLocal, {SOURCE: "1.1.0"})

    assert (totals.workspaces, totals.failed) == (1, 0)
    assert totals.deleted == 2 and totals.created == 1 and totals.updated >= 1
    after = await _rules(session, workspace_id)
    assert "Pix Enviado" not in after and "Uber (viagens)" in after


@pytest.mark.asyncio
async def test_applied_versions_start_at_the_baseline_and_follow_the_packs(session: AsyncSession):
    assert set((await rule_pack_tasks.applied_versions(session)).values()) == {REFRESH_BASELINE_VERSION}

    await rule_pack_tasks.mark_applied(session)

    applied = await rule_pack_tasks.applied_versions(session)
    assert applied[SOURCE] == _br().manifest.version


def _fake_redis(exists: bool, locked: bool = False) -> MagicMock:
    client = MagicMock()
    client.exists = AsyncMock(return_value=exists)
    # SET NX answers None when another run holds the lock.
    client.set = AsyncMock(side_effect=lambda key, *a, **k: None if locked and key == rule_pack_tasks.LOCK_KEY else True)
    client.delete = AsyncMock()
    client.aclose = AsyncMock()
    return client


def _no_db():
    return (
        patch.object(rule_pack_tasks, "create_async_engine", return_value=MagicMock(dispose=AsyncMock())),
        patch.object(rule_pack_tasks, "applied_versions", AsyncMock(return_value={SOURCE: "1.1.0"})),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("failed,marked", [(0, True), (1, False)])
async def test_the_run_marks_the_packs_done_only_without_failures(failed, marked):
    client = _fake_redis(exists=False)
    mark = AsyncMock()
    engine_patch, applied_patch = _no_db()
    totals = rule_pack_tasks.RefreshTotals(workspaces=1, updated=2, deleted=1, failed=failed)
    with patch.object(rule_pack_tasks.redis, "from_url", return_value=client), engine_patch, applied_patch, \
         patch.object(rule_pack_tasks, "mark_applied", mark), \
         patch.object(rule_pack_tasks, "refresh_all", AsyncMock(return_value=totals)) as refresh:
        await rule_pack_tasks._run()
    refresh.assert_awaited_once()
    assert refresh.await_args is not None and refresh.await_args.args[1] == {SOURCE: "1.1.0"}
    done_key = f"{rule_pack_tasks.REFRESHED_KEY}:{packs_fingerprint()}"
    marked_keys = [c.args[0] for c in client.set.await_args_list if c.args[0] == done_key]
    assert bool(marked_keys) is marked
    assert bool(mark.await_count) is marked
    # The lock is given back either way.
    client.delete.assert_awaited_once_with(rule_pack_tasks.LOCK_KEY)


@pytest.mark.asyncio
async def test_the_run_steps_aside_while_another_holds_the_lock():
    refresh = AsyncMock()
    engine_patch, applied_patch = _no_db()
    client = _fake_redis(exists=False, locked=True)
    with patch.object(rule_pack_tasks.redis, "from_url", return_value=client), \
         engine_patch, applied_patch, patch.object(rule_pack_tasks, "refresh_all", refresh):
        assert await rule_pack_tasks._run() == "running elsewhere"
    refresh.assert_not_awaited()
    client.delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_run_skips_packs_already_applied():
    refresh = AsyncMock()
    engine_patch, applied_patch = _no_db()
    with patch.object(rule_pack_tasks.redis, "from_url", return_value=_fake_redis(exists=True)), \
         engine_patch, applied_patch, patch.object(rule_pack_tasks, "refresh_all", refresh):
        assert await rule_pack_tasks._run() == "up to date"
    refresh.assert_not_awaited()


def test_beat_sends_the_refresh_hourly():
    """A startup message can reach a worker still on the previous version."""
    from app.worker import celery_app

    entry = celery_app.conf.beat_schedule["refresh-installed-rule-packs-hourly"]
    assert entry["task"] == "app.tasks.rule_pack_tasks.refresh_installed_rule_packs"
    assert entry["schedule"] == 60 * 60
