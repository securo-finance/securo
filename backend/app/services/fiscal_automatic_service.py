"""Issuing the fiscal document of an invoice as soon as it is issued.

Imported only with FISCAL_DOCUMENTS_ENABLED on (ADR 0004). The invoice leaves a
`FiscalAutomaticRequest` behind (`fiscal_need_service.on_issue`) and goes on; a
job takes it from there through the same `issue` a person uses, with the same
lock, so the two never make two documents.
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.fiscal_documents.contract import Environment, InvalidCredential, MissingData
from app.models.fiscal_document import FiscalAutomaticRequest
from app.models.workspace import Workspace
from app.services import (
    fiscal_document_service,
    fiscal_issue_service,
    fiscal_need_service,
    invoice_service,
)
from app.services.fiscal_issue_service import CannotIssue
from app.services.workspace_status_service import hold_active, in_active_workspace

logger = logging.getLogger(__name__)

#: Attempts at one that fails for no reason the person could put right.
MAX_ATTEMPTS = 5
#: The invoice no longer asks for one, or has one: nothing to tell anybody.
_OVER = (
    "already_requested",
    "environment_changed",
    "turned_off",
    "not_needed",
    "draft_invoice",
    "void_invoice",
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def of_invoice(
    session: AsyncSession, workspace_id: uuid.UUID, invoice_id: uuid.UUID
) -> FiscalAutomaticRequest | None:
    return await session.scalar(
        select(FiscalAutomaticRequest).where(
            FiscalAutomaticRequest.workspace_id == workspace_id,
            FiscalAutomaticRequest.invoice_id == invoice_id,
        )
    )


async def due_ids(session: AsyncSession, limit: int = 200) -> list[uuid.UUID]:
    rows = await session.scalars(
        select(FiscalAutomaticRequest.id)
        .where(
            FiscalAutomaticRequest.status == "queued",
            FiscalAutomaticRequest.next_try_at <= _now(),
            in_active_workspace(FiscalAutomaticRequest.workspace_id),
        )
        .order_by(FiscalAutomaticRequest.next_try_at)
        .limit(limit)
    )
    return list(rows)


async def _wanted(
    session: AsyncSession, workspace: Workspace, request: FiscalAutomaticRequest
) -> bool:
    """Whether the workspace still issues this one by itself, where it did back then."""
    settings = await invoice_service.get_settings(session, workspace.id)
    invoice = await invoice_service.get_invoice(session, request.invoice_id, workspace.id)
    if invoice is None or not settings.fiscal_documents_enabled:
        return False
    need = await fiscal_need_service.of_invoice(session, invoice, settings)
    if need.document_type is None:
        return False
    found = await fiscal_document_service.active_settings(session, workspace, need.document_type)
    return found is not None and found[1].automatic and found[1].environment == request.environment


async def process(session: AsyncSession, request_id: uuid.UUID) -> None:
    """Ask for one document. What stops it is written down for the person."""
    request = await session.get(FiscalAutomaticRequest, request_id)
    if request is None or request.status != "queued":
        return
    workspace_id = request.workspace_id
    # Held until the commit that saves the document, before it is sent (ADR 0052).
    if workspace_id not in await hold_active(session, [workspace_id]):
        await session.commit()
        return
    workspace = await session.get(Workspace, workspace_id)
    assert workspace is not None
    if not await _wanted(session, workspace, request):
        await _drop(session, request_id)
        return
    invoice_id = request.invoice_id
    missing: list[dict[str, str]] = []
    try:
        await fiscal_issue_service.issue(
            session, workspace, invoice_id, Environment(request.environment)
        )
        return  # The request went with the commit that saved the document.
    except MissingData as exc:
        code = exc.code
        missing = [{"field": each.field, "message": each.message} for each in exc.fields]
    except (CannotIssue, InvalidCredential) as exc:
        code = exc.code
    except Exception:
        logger.exception("Issuing the document of invoice %s by itself failed", invoice_id)
        code = "failed"
    await session.rollback()
    if workspace_id not in await hold_active(session, [workspace_id]):
        await session.commit()
        return  # It stays queued.
    if code in _OVER:
        await _drop(session, request_id)
        return
    row = await session.scalar(
        select(FiscalAutomaticRequest)
        .where(FiscalAutomaticRequest.id == request_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is None:
        return
    row.attempts += 1
    if code == "failed" and row.attempts < MAX_ATTEMPTS:
        row.next_try_at = _now() + timedelta(minutes=2**row.attempts)
    else:
        row.status, row.code, row.missing = "blocked", code, missing
    await session.commit()


async def _drop(session: AsyncSession, request_id: uuid.UUID) -> None:
    await session.execute(
        delete(FiscalAutomaticRequest).where(FiscalAutomaticRequest.id == request_id)
    )
    await session.commit()


async def nudge(session: AsyncSession, workspace_id: uuid.UUID) -> None:
    """Start now on what this workspace just queued, instead of at the next minute.

    Call it after the commit. Never raises: the job gets there anyway.
    """
    try:
        waiting = await session.scalar(
            select(FiscalAutomaticRequest.id)
            .where(
                FiscalAutomaticRequest.workspace_id == workspace_id,
                FiscalAutomaticRequest.status == "queued",
            )
            .limit(1)
        )
        if waiting is None:
            return
        from app.tasks.fiscal_document_tasks import resolve_fiscal_documents

        resolve_fiscal_documents.delay()
    except Exception:
        logger.exception("Could not start on the documents of workspace %s", workspace_id)
