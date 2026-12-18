"""Payouts a holding made, and their links to credits (issue #2457).

Under /api/assets so the assets module gate and the `assets` access-token
scope cover them, the link routes included: a link writes the holding's
payouts and leaves the credit as it is.
"""

import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_async_session
from app.core.module_gate import require_module
from app.core.workspace_context import (
    WorkspaceContext,
    current_workspace,
    current_writable_workspace,
)
from app.schemas.asset_income import (
    AssetIncomeCreate,
    AssetIncomeLinksInput,
    AssetIncomeList,
    AssetIncomeRead,
    AssetIncomeUpdate,
    TransactionAssetLinksRead,
)
from app.services import asset_income_service, transaction_service
from app.services.module_service import ModuleId

router = APIRouter(
    prefix="/api/assets",
    tags=["assets"],
    dependencies=[Depends(require_module(ModuleId.ASSETS))],
)


def _not_found(e: LookupError) -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))


def _invalid(e: asset_income_service.IncomeLinkError) -> HTTPException:
    """A broken rule, coded so the app translates it (`asset_income_*`)."""
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=e.detail())


@router.get("/{asset_id}/incomes", response_model=AssetIncomeList)
async def list_asset_incomes(
    asset_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    try:
        return await asset_income_service.list_for_asset(session, ctx.workspace.id, asset_id)
    except LookupError as e:
        raise _not_found(e)


@router.post(
    "/{asset_id}/incomes", response_model=AssetIncomeRead, status_code=status.HTTP_201_CREATED
)
async def create_asset_income(
    asset_id: uuid.UUID,
    data: AssetIncomeCreate,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    try:
        read = await asset_income_service.create(session, ctx.workspace.id, asset_id, data)
    except LookupError as e:
        raise _not_found(e)
    except asset_income_service.IncomeLinkError as e:
        raise _invalid(e)
    await session.commit()
    return read


@router.patch("/incomes/{income_id}", response_model=AssetIncomeRead)
async def update_asset_income(
    income_id: uuid.UUID,
    data: AssetIncomeUpdate,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    try:
        read = await asset_income_service.update(session, ctx.workspace.id, income_id, data)
    except LookupError as e:
        raise _not_found(e)
    except asset_income_service.IncomeLinkError as e:
        raise _invalid(e)
    await session.commit()
    return read


@router.delete("/incomes/{income_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_asset_income(
    income_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    try:
        await asset_income_service.delete_income(session, ctx.workspace.id, income_id)
    except LookupError as e:
        raise _not_found(e)
    await session.commit()


async def _transaction(
    session: AsyncSession, transaction_id: uuid.UUID, ctx: WorkspaceContext, *, for_update: bool = False
):
    tx = await transaction_service.get_transaction(
        session, transaction_id, ctx.workspace.id, for_update=for_update
    )
    if not tx:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transaction not found")
    return tx


@router.get("/income-links/{transaction_id}", response_model=TransactionAssetLinksRead)
async def get_income_links(
    transaction_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    tx = await _transaction(session, transaction_id, ctx)
    return await asset_income_service.get_links(session, tx)


@router.put("/income-links/{transaction_id}", response_model=TransactionAssetLinksRead)
async def replace_income_links(
    transaction_id: uuid.UUID,
    data: AssetIncomeLinksInput,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """Replace every holding the credit `transaction_id` pays out for."""
    # Held until the commit: two saves of one credit queue, and the second
    # checks the cap against what the first committed.
    tx = await _transaction(session, transaction_id, ctx, for_update=True)
    try:
        await asset_income_service.replace_links(session, ctx.workspace.id, tx, data.links)
    except asset_income_service.IncomeLinkError as e:
        raise _invalid(e)
    # Read back under the credit's lock: after the commit another save could
    # already have replaced what this one wrote.
    saved = await asset_income_service.get_links(session, tx)
    await session.commit()
    return saved
