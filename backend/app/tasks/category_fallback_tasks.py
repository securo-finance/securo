"""Celery side of the category fallback (ADR 0076).

Scheduled only with AGENTS_ENABLED. Every few minutes the sweep finds the
workspaces that picked an agent and hands each its own task, which reads the
transactions created since the agent was picked and still without a
category. "Run now" dispatches the same task with `backfill`, which reads
older ones too. Each task opens a session bound to its workspace (ADR 0043).
"""
from __future__ import annotations

import asyncio
import logging
import uuid

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import get_settings
from app.core.row_security import scoped_maker, workspace_makers
from app.worker import celery_app

logger = logging.getLogger(__name__)


def _engine_and_maker():
    # A fresh engine per task: a pooled asyncpg connection is bound to the
    # event loop that created it, and asyncio.run() closes that loop.
    engine = create_async_engine(get_settings().database_url, poolclass=NullPool)
    return engine, async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def _workspaces() -> list[str]:
    from app.services import category_fallback_service as fallback

    if not fallback.available():
        return []
    engine, maker = _engine_and_maker()
    out: list[str] = []
    try:
        if get_settings().managed_instance:
            # Every active workspace: one query, not one per scoped session.
            async with maker() as session:
                out = [str(w) for w in await fallback.workspaces_with_agent(session)]
        else:
            for scoped in await workspace_makers(maker):
                async with scoped() as session:
                    out.extend(str(w) for w in await fallback.workspaces_with_agent(session))
    finally:
        await engine.dispose()
    return list(dict.fromkeys(out))


@celery_app.task(name="app.tasks.category_fallback_tasks.sweep")
def sweep() -> dict:
    workspaces = asyncio.run(_workspaces())
    for workspace_id in workspaces:
        categorize_workspace.delay(workspace_id, False)
    return {"workspaces": len(workspaces)}


# One run per workspace at a time: the sweep and "Categorize older ones"
# could otherwise read the same transactions and pay the model twice. The
# lease is renewed before each request to the model and released only by
# its holder, so a long run never shares the workspace with a second one.
_LEASE_SECONDS = 5 * 60
# A request for older transactions that finds a run going waits for it.
_BUSY_RETRY_SECONDS = 30
_BUSY_RETRIES = 10

_RENEW = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  return redis.call('expire', KEYS[1], ARGV[2])
end
return 0
"""
_RELEASE = """
if redis.call('get', KEYS[1]) == ARGV[1] then
  return redis.call('del', KEYS[1])
end
return 0
"""


async def _categorize(workspace_id: uuid.UUID, backfill: bool) -> dict:
    import redis.asyncio as redis

    from app.services import category_fallback_service as fallback

    client = redis.from_url(get_settings().redis_url, decode_responses=True)
    key, token = f"category-fallback:{workspace_id}", uuid.uuid4().hex
    if not await client.set(key, token, nx=True, ex=_LEASE_SECONDS):
        await client.aclose()
        return {"status": "busy"}

    async def renew() -> bool:
        """False once another run holds the lease: this one must stop."""
        return bool(await client.eval(_RENEW, 1, key, token, _LEASE_SECONDS))

    engine, maker = _engine_and_maker()
    try:
        async with scoped_maker(maker, workspace_id)() as session:
            result = await fallback.run(session, workspace_id, backfill=backfill, heartbeat=renew)
            return result.as_dict()
    finally:
        await engine.dispose()
        await client.eval(_RELEASE, 1, key, token)
        await client.aclose()


@celery_app.task(name="app.tasks.category_fallback_tasks.categorize_workspace")
def categorize_workspace(workspace_id: str, backfill: bool = False, attempt: int = 0) -> dict:
    result = asyncio.run(_categorize(uuid.UUID(workspace_id), backfill))
    if result.get("status") == "busy" and backfill and attempt < _BUSY_RETRIES:
        # Someone asked for the older ones: do not drop it because a scheduled
        # pass was running. A scheduled pass that finds one running just skips.
        categorize_workspace.apply_async((workspace_id, True, attempt + 1), countdown=_BUSY_RETRY_SECONDS)
        return {"status": "retrying"}
    if result.get("status") == "failed":
        logger.warning("category fallback failed for workspace %s: %s", workspace_id, result.get("error"))
    return result
