"""Bring the built-in rule packs workspaces installed up to date (ADR 0079).

Dispatched at startup, and hourly by beat in case that message reached a
worker still on the previous version. Two records keep it cheap and safe:

- `app_settings` holds, per pack, the version this instance last applied. A
  rule the pack added after it is created where the pack is installed; a
  rule added before it is not, so one the user deleted stays deleted.
- Redis holds a checksum of the packs once they were applied everywhere, so
  a restart with the same packs reads one key and stops.
"""
import asyncio
import logging
from dataclasses import dataclass

import redis.asyncio as redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.core.row_security import in_session_workspace, workspace_makers
from app.models.rule import Rule
from app.models.workspace import Workspace
from app.services.admin_service import get_app_setting, set_app_setting
from app.services.rule_packs import (
    REFRESH_BASELINE_VERSION,
    built_in_packs,
    packs_fingerprint,
    refresh_installed_pack,
)
from app.worker import celery_app

logger = logging.getLogger(__name__)

#: Redis key prefix; the packs' checksum completes it.
REFRESHED_KEY = "securo:rule_packs_refreshed"
#: Held while a refresh runs: two at once could both create a new pack rule.
LOCK_KEY = "securo:rule_packs_refresh_lock"
LOCK_SECONDS = 15 * 60
#: `app_settings` key prefix; the pack's id completes it. Holds a version.
APPLIED_SETTING = "rule_pack_applied_version"


@dataclass
class RefreshTotals:
    workspaces: int = 0
    created: int = 0
    updated: int = 0
    deleted: int = 0
    failed: int = 0


async def applied_versions(session: AsyncSession) -> dict[str, str]:
    """The version of each built-in pack this instance last applied everywhere."""
    applied = {}
    for pack in built_in_packs().values():
        setting = await get_app_setting(session, f"{APPLIED_SETTING}:{pack.source}")
        applied[pack.source] = setting.value if setting else REFRESH_BASELINE_VERSION
    return applied


async def mark_applied(session: AsyncSession) -> None:
    for pack in built_in_packs().values():
        await set_app_setting(session, f"{APPLIED_SETTING}:{pack.source}", pack.manifest.version, commit=False)
    await session.commit()


async def refresh_all(session_maker, applied: dict[str, str]) -> RefreshTotals:
    """Refresh every installed built-in pack in every workspace.

    `applied` is the version of each pack the instance last applied. A
    workspace that fails is rolled back and logged; the others go on.
    """
    packs = {pack.source: pack for pack in built_in_packs().values()}
    totals = RefreshTotals()
    for maker in await workspace_makers(session_maker):
        async with maker() as session:
            rows = (
                await session.execute(
                    select(Rule.workspace_id, Rule.source)
                    .where(Rule.source.in_(packs), in_session_workspace(session, Rule.workspace_id))
                    .distinct()
                )
            ).all()
            by_workspace: dict = {}
            for workspace_id, source in rows:
                by_workspace.setdefault(workspace_id, []).append(packs[source])
            for workspace_id, installed in by_workspace.items():
                try:
                    user_id = await session.scalar(
                        select(Workspace.created_by_user_id).where(Workspace.id == workspace_id)
                    )
                    if user_id is None:
                        continue
                    touched = False
                    for pack in installed:
                        result = await refresh_installed_pack(
                            session, workspace_id, user_id, pack, added_after=applied.get(pack.source)
                        )
                        totals.created += result.created
                        totals.updated += result.updated
                        totals.deleted += result.deleted
                        touched |= any((result.created, result.updated, result.deleted, result.released))
                    await session.commit()
                    totals.workspaces += touched
                except Exception:
                    await session.rollback()
                    totals.failed += 1
                    logger.exception("Rule packs: could not refresh workspace %s", workspace_id)
    return totals


async def _run() -> str:
    settings = get_settings()
    key = f"{REFRESHED_KEY}:{packs_fingerprint()}"
    client = redis.from_url(settings.redis_url, decode_responses=True)
    engine = create_async_engine(settings.database_url)
    try:
        if await client.exists(key):
            return "up to date"
        if not await client.set(LOCK_KEY, "1", nx=True, ex=LOCK_SECONDS):
            return "running elsewhere"
        try:
            return await _refresh(engine, client, key)
        finally:
            await client.delete(LOCK_KEY)
    finally:
        await engine.dispose()
        await client.aclose()


async def _refresh(engine, client, key: str) -> str:
    session_maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with session_maker() as session:
        applied = await applied_versions(session)
    totals = await refresh_all(session_maker, applied)
    logger.info(
        "Rule packs: %d workspaces changed, %d rules created, %d updated, %d deleted, %d failed",
        totals.workspaces, totals.created, totals.updated, totals.deleted, totals.failed,
    )
    if not totals.failed:
        async with session_maker() as session:
            await mark_applied(session)
        await client.set(key, "1")
    return f"{totals.workspaces} workspaces changed"


@celery_app.task(name="app.tasks.rule_pack_tasks.refresh_installed_rule_packs")
def refresh_installed_rule_packs() -> str:
    """Celery task: follow the built-in packs' updates where they are installed."""
    return asyncio.run(_run())
