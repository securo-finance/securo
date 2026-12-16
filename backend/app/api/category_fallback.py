"""The agent for transactions no rule categorized (ADR 0076).

Part of the agents module: mounted only while AGENTS_ENABLED is on. On a
managed instance the operator configures it, so the settings routes answer
404 there; the suggestions, reviewed in the rules page's waiting list, stay.
"""
import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_async_session
from app.core.module_gate import require_module
from app.core.workspace_context import WorkspaceContext, current_workspace, current_writable_workspace
from app.schemas.category_fallback import (
    CategoryFallbackRead,
    CategoryFallbackRunResponse,
    CategoryFallbackUpdate,
    CategorySuggestionRead,
    SimilarTransactionRead,
    SimilarTransactionsRead,
    FallbackAgent,
    RuleHintRead,
    SuggestionAcceptResponse,
    SuggestionChoices,
    SuggestionDecision,
    SuggestionRejectResponse,
)
from app.services import category_fallback_service as fallback
from app.services.module_service import ModuleId


def _available() -> None:
    if not fallback.available():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not enabled")


def _configurable() -> None:
    if not fallback.configurable():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not configurable here")


router = APIRouter(
    prefix="/api/category-fallback",
    tags=["category-fallback"],
    dependencies=[Depends(_available), Depends(require_module(ModuleId.RULES))],
)


async def _read(session: AsyncSession, ctx: WorkspaceContext) -> CategoryFallbackRead:
    row = await fallback.get_settings_row(session, ctx.workspace.id)
    agents = await fallback.selectable_agents(session, ctx.workspace.id, ctx.user.id)
    out = CategoryFallbackRead(
        agent_id=row.agent_id if row else None,
        mode="apply" if row and row.mode == "apply" else "suggest",
        agents=[FallbackAgent(id=a.id, name=a.name, model=a.model) for a in agents],
        waiting=await fallback.count_waiting(session, ctx.workspace.id),
        older=(
            await fallback.count_waiting(session, ctx.workspace.id, created_before=row.enabled_at)
            if row is not None and row.agent_id is not None and row.enabled_at is not None
            else 0
        ),
        pending=await fallback.count_pending(session, ctx.workspace.id),
        last_run_at=row.last_run_at if row else None,
    )
    if out.agent_id is not None:
        mine = next((a for a in agents if a.id == out.agent_id), None)
        if mine is not None:
            out.agent_name = mine.name
        else:
            other = await fallback._agent(session, ctx.workspace.id, out.agent_id)
            if other is None:
                out.agent_id = None
            else:
                out.agent_name, out.agent_is_mine = other.name, False
    return out


@router.get("", response_model=CategoryFallbackRead, dependencies=[Depends(_configurable)])
async def get_fallback(
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    return await _read(session, ctx)


@router.put("", response_model=CategoryFallbackRead, dependencies=[Depends(_configurable)])
async def update_fallback(
    data: CategoryFallbackUpdate,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    try:
        await fallback.save_settings(
            session, ctx.workspace.id, ctx.user.id, agent_id=data.agent_id, mode=data.mode
        )
    except LookupError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent not found")
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))
    return await _read(session, ctx)


@router.post("/run", response_model=CategoryFallbackRunResponse, dependencies=[Depends(_configurable)])
async def run_now(
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """Read the uncategorized history too, not only what came after the agent.

    New transactions never need this: the background pass reads them.
    """
    row = await fallback.get_settings_row(session, ctx.workspace.id)
    if row is None or row.agent_id is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Pick an agent first")
    from app.tasks.category_fallback_tasks import categorize_workspace

    try:
        categorize_workspace.delay(str(ctx.workspace.id), True)
    except Exception:  # broker down past Celery's own publish retries
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Queue unavailable")
    return CategoryFallbackRunResponse(queued=True)


@router.get("/suggestions", response_model=list[CategorySuggestionRead])
async def list_suggestions(
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """Suggestions waiting for a person, for the rules page's waiting list."""
    rows = await fallback.pending_suggestions(session, ctx.workspace.id)
    return [CategorySuggestionRead(**r.__dict__) for r in rows]


@router.post("/suggestions/accept", response_model=SuggestionAcceptResponse)
async def accept_suggestions(
    data: SuggestionDecision,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    try:
        changed, hints = await fallback.accept(session, ctx.workspace.id, data.transaction_ids)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    return _decided(changed, hints)


@router.post("/suggestions/decide", response_model=SuggestionAcceptResponse)
async def decide_suggestions(
    data: SuggestionChoices,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """File transactions under the category the person chose.

    The agent's category or a correction, and similar transactions filed
    along with it; the agent reads these choices back on its next run.
    """
    try:
        changed, hints = await fallback.decide(
            session, ctx.workspace.id, [(d.transaction_id, d.category_id) for d in data.decisions]
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    return _decided(changed, hints)


@router.get("/suggestions/{transaction_id}/similar", response_model=SimilarTransactionsRead)
async def similar_transactions(
    transaction_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """Uncategorized transactions with a description like this one's, and how many."""
    try:
        rows, total = await fallback.similar(session, ctx.workspace.id, transaction_id)
    except LookupError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transaction not found")
    return SimilarTransactionsRead(transactions=[SimilarTransactionRead(**r.__dict__) for r in rows], total=total)


def _decided(changed: int, hints: list) -> SuggestionAcceptResponse:
    return SuggestionAcceptResponse(
        changed=changed,
        rule_hints=[
            RuleHintRead(
                field=h.field,
                value=h.value,
                label=h.label,
                category_id=h.category_id,
                category_name=h.category_name,
                count=h.count,
            )
            for h in hints
        ],
    )


@router.post("/suggestions/reject", response_model=SuggestionRejectResponse)
async def reject_suggestions(
    data: SuggestionDecision,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    return SuggestionRejectResponse(rejected=await fallback.reject(session, ctx.workspace.id, data.transaction_ids))
