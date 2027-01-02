"""Ask for the fiscal documents invoices left to be issued by themselves, and find
out what became of those still waiting for an answer.

Loaded and scheduled only with FISCAL_DOCUMENTS_ENABLED on (ADR 0004). Each
document has a session of its own, so one that fails stops none of the others.
"""
import asyncio
import logging
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.core.row_security import workspace_makers
from app.services import fiscal_automatic_service, fiscal_issue_service
from app.worker import celery_app

logger = logging.getLogger(__name__)


async def issue_due(session_maker: Any) -> int:
    """Ask for those waiting to be. Returns how many were tried."""
    total = 0
    for maker in await workspace_makers(session_maker):
        async with maker() as session:
            ids = await fiscal_automatic_service.due_ids(session)
        for request_id in ids:
            try:
                async with maker() as session:
                    await fiscal_automatic_service.process(session, request_id)
            except Exception:
                logger.exception("Automatic fiscal document %s failed", request_id)
        total += len(ids)
    return total


async def resolve_due(session_maker: Any) -> int:
    """Go through what is due. Returns how many documents that was."""
    total = 0
    for maker in await workspace_makers(session_maker):
        async with maker() as session:
            ids = await fiscal_issue_service.due_ids(session)
        for document_id in ids:
            try:
                async with maker() as session:
                    await fiscal_issue_service.resolve(session, document_id)
            except Exception:
                logger.exception("Resolving fiscal document %s failed", document_id)
        total += len(ids)
    return total


async def _run() -> int:
    engine = create_async_engine(get_settings().database_url)
    try:
        maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
        return await issue_due(maker) + await resolve_due(maker)
    finally:
        await engine.dispose()


@celery_app.task(name="app.tasks.fiscal_document_tasks.resolve_fiscal_documents")
def resolve_fiscal_documents() -> dict:
    total = asyncio.run(_run())
    if total:
        logger.info("Fiscal documents: %d looked into", total)
    return {"resolved": total}
