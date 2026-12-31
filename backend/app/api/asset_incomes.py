"""Payouts a holding made, and their links to credits (issue #2457).

Under /api/assets so the assets module gate and the `assets` access-token
scope cover them, the link routes included: a link writes the holding's
payouts and leaves the credit as it is. What a response says of a credit
(its amount, its parts) is a transaction's data, so a token also needs the
transactions scope to read it.
"""

import uuid
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_async_session
from app.core.module_gate import require_module
from app.core.workspace_context import (
    WorkspaceContext,
    current_workspace,
    current_writable_workspace,
)
from app.models.transaction import Transaction
from app.schemas.asset_income import (
    AssetIncomeCreate,
    AssetIncomeLinksInput,
    AssetIncomeList,
    AssetIncomeRead,
    AssetIncomeSummary,
    AssetIncomeUpdate,
    CreditsLinked,
    CreditsLinkInput,
    TransactionAssetLinksRead,
)
from app.services import asset_income_service, asset_income_summary_service, transaction_service
from app.services.module_service import ModuleId

router = APIRouter(
    prefix="/api/assets",
    tags=["assets"],
    dependencies=[Depends(require_module(ModuleId.ASSETS))],
)


def _credit_side(ctx: WorkspaceContext, read: AssetIncomeRead) -> AssetIncomeRead:
    """`read`, without what it says of its credit when an access token may
    not read transactions: the part of the credit and its description are
    the credit's data, not the holding's."""
    if ctx.token_grants("transactions:read"):
        return read
    return read.model_copy(update={"cash_amount": None, "cash_currency": None, "cash_description": None})


def _reads_transactions(ctx: WorkspaceContext) -> None:
    """A credit's links show its amount and its parts: an access token needs
    the transactions scope as well as the assets one."""
    if not ctx.token_grants("transactions:read"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This access token's scopes don't cover this request.",
        )


def _not_found(e: LookupError) -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))


# Raised when the form is out of date rather than wrong: reopening fixes it.
_STALE = {"asset_income_links_changed", "asset_income_currency_changed"}


def _invalid(e: asset_income_service.IncomeLinkError) -> HTTPException:
    """A broken rule, coded so the app translates it (`asset_income_*`)."""
    code = status.HTTP_409_CONFLICT if e.code in _STALE else status.HTTP_422_UNPROCESSABLE_CONTENT
    return HTTPException(status_code=code, detail=e.detail())


@router.get("/incomes/summary", response_model=AssetIncomeSummary)
async def asset_income_summary(
    start_date: date | None = Query(None),
    asset_group_ids: list[uuid.UUID] | None = Query(None),
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """Income received by month, by type and by holding, up to today."""
    return await asset_income_summary_service.get_summary(
        session, ctx.workspace.id, ctx.user_id, start_date=start_date, asset_group_ids=asset_group_ids
    )


@router.get("/{asset_id}/incomes", response_model=AssetIncomeList)
async def list_asset_incomes(
    asset_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    try:
        listed = await asset_income_service.list_for_asset(session, ctx.workspace.id, asset_id)
    except LookupError as e:
        raise _not_found(e)
    return listed.model_copy(update={"items": [_credit_side(ctx, item) for item in listed.items]})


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
    return _credit_side(ctx, read)


@router.post("/{asset_id}/income-links", response_model=CreditsLinked)
async def link_credits(
    asset_id: uuid.UUID,
    data: CreditsLinkInput,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """Link several credits to one holding, each for its whole amount.

    One already linked, or that cannot be linked, is skipped, never
    overwritten: splitting a credit or changing its links goes through
    `PUT /income-links/{transaction_id}`.
    """
    _reads_transactions(ctx)
    try:
        linked = await asset_income_service.link_credits(
            session, ctx.workspace.id, asset_id, data.transaction_ids,
            data.income_type, data.withholding_rate, data.cash_basis,
        )
    except LookupError as e:
        raise _not_found(e)
    await session.commit()
    return linked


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
    return _credit_side(ctx, read)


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
    _reads_transactions(ctx)
    # Shared with other reads, held to the end: a save, which locks the
    # credit for update, lands before this read or after it, never between
    # the credit and its links, so the version matches what is shown.
    await session.execute(
        select(Transaction.id)
        .where(Transaction.id == transaction_id, Transaction.workspace_id == ctx.id)
        .with_for_update(read=True)
    )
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
    _reads_transactions(ctx)
    # Held until the commit: two saves of one credit queue, and the second
    # checks the cap against what the first committed.
    tx = await _transaction(session, transaction_id, ctx, for_update=True)
    try:
        await asset_income_service.replace_links(
            session, ctx.workspace.id, tx, data.links, version=data.version
        )
    except asset_income_service.IncomeLinkError as e:
        raise _invalid(e)
    # Read back under the credit's lock: after the commit another save could
    # already have replaced what this one wrote.
    saved = await asset_income_service.get_links(session, tx)
    await session.commit()
    return saved
