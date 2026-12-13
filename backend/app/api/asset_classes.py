import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_async_session
from app.core.module_gate import require_module
from app.core.workspace_context import WorkspaceContext, current_writable_workspace, current_workspace
from app.schemas.asset_class import (
    AssetClassCreate,
    AssetClassAllocationRead,
    AssetClassRead,
    AssetClassReorder,
    AssetClassUpdate,
)
from app.services import asset_class_service
from app.services.module_service import ModuleId

router = APIRouter(
    prefix="/api/asset-classes",
    tags=["asset-classes"],
    dependencies=[Depends(require_module(ModuleId.ASSETS))],
)


@router.get("", response_model=AssetClassAllocationRead)
async def list_classes(
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    return await asset_class_service.get_classes(
        session, ctx.workspace.id, ctx.workspace.default_currency
    )


@router.post("", response_model=AssetClassRead, status_code=status.HTTP_201_CREATED)
async def create_class(
    data: AssetClassCreate,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    return await asset_class_service.create_class(
        session, ctx.workspace.id, ctx.user_id, data
    )


@router.put("/order", status_code=status.HTTP_204_NO_CONTENT)
async def reorder_classes(
    data: AssetClassReorder,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    if not await asset_class_service.reorder_classes(
        session, ctx.workspace.id, data.class_ids
    ):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Asset class not found"
        )


@router.patch("/{class_id}", response_model=AssetClassRead)
async def update_class(
    class_id: uuid.UUID,
    data: AssetClassUpdate,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    item = await asset_class_service.update_class(
        session, class_id, ctx.workspace.id, data, ctx.workspace.default_currency
    )
    if item is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Asset class not found"
        )
    return item


@router.delete("/{class_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_class(
    class_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    if not await asset_class_service.delete_class(
        session, class_id, ctx.workspace.id
    ):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Asset class not found"
        )
