from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.core.module_gate import assert_module, require_module
from app.services.module_service import ModuleId
from app.core.database import get_async_session
from app.core.workspace_context import (
    WorkspaceContext,
    current_workspace,
    current_writable_workspace,
)
from app.models.import_log import ImportLog
from app.schemas.import_log import ImportLogRead
from app.services import asset_import_service, import_log_service

router = APIRouter(
    prefix="/api/import-logs", tags=["import-logs"],
    dependencies=[Depends(require_module(ModuleId.IMPORT))],
)


@router.get("", response_model=list[ImportLogRead])
async def list_import_logs(
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    result = await session.execute(
        select(ImportLog)
        .options(joinedload(ImportLog.account))
        .where(ImportLog.workspace_id == ctx.workspace.id)
        .order_by(ImportLog.created_at.desc())
    )
    logs = result.scalars().unique().all()
    return [
        ImportLogRead(
            id=log.id,
            user_id=log.user_id,
            account_id=log.account_id,
            account_name=log.account.shown_name if log.account else None,
            account_currency=log.account.currency if log.account else None,
            entity=log.entity,
            filename=log.filename,
            format=log.format,
            transaction_count=log.transaction_count,
            total_credit=log.total_credit,
            total_debit=log.total_debit,
            created_at=log.created_at,
        )
        for log in logs
    ]


@router.delete("/{import_log_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_import_log(
    import_log_id: str,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    import uuid as _uuid
    log_id = _uuid.UUID(import_log_id)

    result = await session.execute(
        select(ImportLog).where(
            ImportLog.id == log_id, ImportLog.workspace_id == ctx.workspace.id
        )
    )
    log = result.scalar_one_or_none()
    if not log:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Import log not found")

    if log.entity == "asset_orders":
        # Undoing orders writes holdings, so it needs the assets module
        # as well as import.
        assert_module(ctx, ModuleId.ASSETS)
        # Orders derive a position, so undoing them is more than a delete:
        # the service recomputes what is left and drops holdings the import
        # itself created.
        await asset_import_service.undo_import(session, ctx.workspace.id, log)
        return

    try:
        await import_log_service.undo_transaction_import(session, ctx.workspace.id, log)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
