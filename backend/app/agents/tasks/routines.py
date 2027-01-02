"""Celery side of routines (ADR 0070): find what is due, run each claimed run.

Scheduled only with AGENTS_ENABLED. Each run is its own task, so one slow
agent never holds back the others, and each opens a session bound to its
workspace with the access of whoever set the routine up (ADR 0043).
"""
from __future__ import annotations

import asyncio
import logging
import uuid

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.core.row_security import bind_workspace, scoped_maker, workspace_makers
from app.worker import celery_app

logger = logging.getLogger(__name__)


def _engine_and_maker():
    engine = create_async_engine(get_settings().database_url)
    return engine, async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def _fire() -> list[tuple[str, str]]:
    from app.agents.models.routine import AgentRoutineRun
    from app.agents.services import routine_service

    engine, maker = _engine_and_maker()
    out: list[tuple[str, str]] = []
    try:
        for scoped in await workspace_makers(maker):
            async with scoped() as session:
                await routine_service.mark_stale(session)
                for run_id in await routine_service.fire_due(session):
                    run = await session.get(AgentRoutineRun, run_id)
                    if run is not None:
                        out.append((str(run.workspace_id), str(run_id)))
                # Claimed earlier but never picked up (a worker restart): again.
                for run in await routine_service.pending_runs(session):
                    out.append((str(run.workspace_id), str(run.id)))
    finally:
        await engine.dispose()
    return out


@celery_app.task(name="app.agents.tasks.routines.fire_due_routines")
def fire_due_routines() -> dict:
    """Every minute: claim the routines that are due and hand each run off."""
    claimed = asyncio.run(_fire())
    for workspace_id, run_id in dict.fromkeys(claimed):
        run_agent_routine.delay(workspace_id, run_id)
    return {"runs": len(claimed)}


async def _run(workspace_id: str, run_id: str) -> str:
    from app.agents.models.routine import AgentRoutine, AgentRoutineRun
    from app.agents.services import routine_service

    engine, maker = _engine_and_maker()
    try:
        async with scoped_maker(maker, uuid.UUID(workspace_id))() as session:
            run = await session.get(AgentRoutineRun, uuid.UUID(run_id))
            routine = await session.get(AgentRoutine, run.routine_id) if run is not None else None
            if run is None or routine is None or run.status != "queued":
                return "skipped"
            # The run acts as the person who set the routine up.
            await bind_workspace(session, routine.workspace_id, routine.user_id)
            done = await routine_service.execute(session, run.id)
            return done.status
    finally:
        await engine.dispose()


@celery_app.task(name="app.agents.tasks.routines.run_agent_routine")
def run_agent_routine(workspace_id: str, run_id: str) -> dict:
    try:
        return {"status": asyncio.run(_run(workspace_id, run_id))}
    except Exception:  # noqa: BLE001
        logger.exception("routine run %s failed to start", run_id)
        return {"status": "error"}
