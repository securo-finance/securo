"""Bring the built-in rule packs workspaces installed up to date (ADR 0079).

Dispatched at startup, and hourly by beat in case that message reached a
worker still on the previous version. Each workspace records the pack
version and content it has (`Workspace.rule_packs_applied`), in the same
transaction as its rule changes, so one is refreshed once and a retry only
reaches the others. A suspended workspace is skipped and stays pending until
it is active again. Once nothing is pending, a checksum of the packs is kept
in Redis, so later runs with the same packs read one key and stop.
"""
import asyncio
import logging
import uuid
from typing import Optional
from dataclasses import dataclass

import redis.asyncio as redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.core.row_security import in_session_workspace, workspace_makers
from app.models.rule import Rule
from app.models.workspace import Workspace, WorkspaceMember
from app.services.rule_packs import built_in_packs, packs_fingerprint, refresh_installed_pack
from app.services.workspace_status_service import is_held
from app.worker import celery_app

logger = logging.getLogger(__name__)

#: Redis key prefix; the packs' checksum completes it.
REFRESHED_KEY = "securo:rule_packs_refreshed"
#: Held while a refresh runs: two at once could both create a new pack rule.
LOCK_KEY = "securo:rule_packs_refresh_lock"
LOCK_SECONDS = 15 * 60


@dataclass
class RefreshTotals:
    workspaces: int = 0
    created: int = 0
    updated: int = 0
    deleted: int = 0
    skipped: int = 0
    """Suspended workspaces, left for a run after they are active again."""
    failed: int = 0


async def _a_member(session: AsyncSession, workspace_id) -> Optional[uuid.UUID]:
    """Who new pack rules are written as when the workspace's creator is gone:
    an owner who stayed, else the earliest member."""
    return await session.scalar(
        select(WorkspaceMember.user_id)
        .where(WorkspaceMember.workspace_id == workspace_id)
        .order_by((WorkspaceMember.role != "owner"), WorkspaceMember.id)
        .limit(1)
    )


async def refresh_all(session_maker) -> RefreshTotals:
    """Refresh every installed built-in pack in every workspace.

    A workspace that fails is rolled back and logged; the others go on.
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
                    # Locked before the pack's rules, as installing locks them,
                    # and read under the lock: a suspension waits for this
                    # commit, and one that committed first is seen (ADR 0052).
                    workspace = await session.get(
                        Workspace, workspace_id, with_for_update=True, populate_existing=True
                    )
                    if workspace is None:
                        await session.rollback()
                        continue
                    if is_held(workspace):
                        await session.rollback()
                        totals.skipped += 1
                        continue
                    user_id = workspace.created_by_user_id or await _a_member(session, workspace_id)
                    if user_id is None:
                        await session.rollback()
                        totals.skipped += 1
                        continue
                    touched = False
                    for pack in installed:
                        result = await refresh_installed_pack(session, workspace, user_id, pack)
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
    totals = await refresh_all(session_maker)
    logger.info(
        "Rule packs: %d workspaces changed, %d rules created, %d updated, %d deleted, %d skipped, %d failed",
        totals.workspaces, totals.created, totals.updated, totals.deleted, totals.skipped, totals.failed,
    )
    if not totals.failed and not totals.skipped:
        await client.set(key, "1")
    return f"{totals.workspaces} workspaces changed"


@celery_app.task(name="app.tasks.rule_pack_tasks.refresh_installed_rule_packs")
def refresh_installed_rule_packs() -> str:
    """Celery task: follow the built-in packs' updates where they are installed."""
    return asyncio.run(_run())
