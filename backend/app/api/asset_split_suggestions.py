"""Splits a price refresh suggested for a holding (ADR 0103).

Under /api/assets so the assets module gate and the `assets` access-token
scope cover them. Answering one writes the holding's ledger, so it needs a
writable workspace. Included before the assets router: its `GET /{asset_id}`
would take `/split-suggestions` for a holding.
"""

import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_async_session
from app.core.module_gate import require_module
from app.core.workspace_context import WorkspaceContext, current_workspace, current_writable_workspace
from app.schemas.asset import AssetRead
from app.schemas.asset_split_suggestion import AssetSplitSuggestionAccept, AssetSplitSuggestionRead
from app.services import asset_split_suggestion_service
from app.services.module_service import ModuleId

router = APIRouter(
    prefix="/api/assets",
    tags=["assets"],
    dependencies=[Depends(require_module(ModuleId.ASSETS))],
)


def _not_found(e: LookupError) -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))


def _answered(e: asset_split_suggestion_service.AlreadyAnswered) -> HTTPException:
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))


@router.get("/split-suggestions", response_model=list[AssetSplitSuggestionRead])
async def list_split_suggestions(
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    return await asset_split_suggestion_service.list_pending(session, ctx.workspace.id)


@router.post(
    "/split-suggestions/{suggestion_id}/accept",
    response_model=AssetRead,
    status_code=status.HTTP_201_CREATED,
)
async def accept_split_suggestion(
    suggestion_id: uuid.UUID,
    data: AssetSplitSuggestionAccept | None = None,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    try:
        return await asset_split_suggestion_service.accept(
            session, ctx.workspace.id, suggestion_id, data or AssetSplitSuggestionAccept()
        )
    except LookupError as e:
        raise _not_found(e)
    except asset_split_suggestion_service.AlreadyAnswered as e:
        raise _answered(e)


@router.post("/split-suggestions/{suggestion_id}/dismiss", status_code=status.HTTP_204_NO_CONTENT)
async def dismiss_split_suggestion(
    suggestion_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    try:
        await asset_split_suggestion_service.dismiss(session, ctx.workspace.id, suggestion_id)
    except LookupError as e:
        raise _not_found(e)
    except asset_split_suggestion_service.AlreadyAnswered as e:
        raise _answered(e)
