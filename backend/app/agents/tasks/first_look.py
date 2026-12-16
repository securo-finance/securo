"""Celery side of the assistant's first look (ADR 0078).

Queued only with AGENTS_ENABLED, after the recurring detection that follows
a connection's first sync or a file import, so the look sees the recurring
records that run created. One task per workspace, in a session bound to it through its assistant's row.
"""
from __future__ import annotations

import asyncio
import uuid

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.app_clock import use_timezone
from app.core.config import get_settings
from app.core.row_security import maker_for_row
from app.worker import celery_app


async def _look(workspace_id: str, agent_id: str) -> str:
    from app.agents.services import first_look_service

    engine = create_async_engine(get_settings().database_url)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    workspace = uuid.UUID(workspace_id)
    try:
        # Bound to the workspace of the first-run chat's assistant.
        scoped = await maker_for_row(maker, "agents", uuid.UUID(agent_id))
        async with scoped() as session, use_timezone(session, workspace, fresh=True):
            return (await first_look_service.run(session, workspace)).status
    finally:
        await engine.dispose()


@celery_app.task(name="app.agents.tasks.first_look.first_look")
def first_look(workspace_id: str, agent_id: str) -> dict:
    return {"status": asyncio.run(_look(workspace_id, agent_id))}
