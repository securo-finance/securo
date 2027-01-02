import logging
import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.module_gate import require_module
from app.services.module_service import ModuleId
from app.core.database import get_async_session
from app.core.workspace_context import (
    WorkspaceContext,
    current_workspace,
    current_writable_workspace,
)
from app.schemas.goal import (
    GoalAdjustmentCreate,
    GoalAllocationRead,
    GoalCreate,
    GoalRead,
    GoalSummary,
    GoalUpdate,
)
from app.services import goal_service

logger = logging.getLogger(__name__)

GOAL_SAVE_FAILED = "The goal could not be saved. Try again."

router = APIRouter(
    prefix="/api/goals", tags=["goals"],
    dependencies=[Depends(require_module(ModuleId.GOALS))],
)


@router.get("", response_model=list[GoalRead])
async def list_goals(
    status: Optional[str] = Query(None),
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    return await goal_service.get_goals(session, ctx.workspace.id, ctx.user_id, status)


@router.get("/summary", response_model=list[GoalSummary])
async def goal_summary(
    limit: int = Query(3, ge=1, le=10),
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    return await goal_service.get_goal_summary(session, ctx.workspace.id, ctx.user_id, limit)


@router.post("", response_model=GoalRead, status_code=status.HTTP_201_CREATED)
async def create_goal(
    data: GoalCreate,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    # Read before the call: a failed write rolls the session back and expires
    # the loaded workspace, so reading it in the handler would raise again.
    workspace_id = ctx.workspace.id
    try:
        return await goal_service.create_goal(session, workspace_id, ctx.user_id, data)
    except ValueError as e:
        # The service's own refusals ("Linked account not found").
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception:
        # A database error's text carries the SQL and its parameters: it goes
        # to the log, and the client gets a fixed message (task 645).
        logger.exception("Creating a goal failed in workspace %s", workspace_id)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=GOAL_SAVE_FAILED)


@router.get("/{goal_id}/activity", response_model=list[GoalAllocationRead])
async def goal_activity(
    goal_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    activity = await goal_service.get_pocket_activity(session, goal_id, ctx.workspace.id)
    if activity is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Goal not found")
    return activity


@router.post("/{goal_id}/adjustments", response_model=GoalRead)
async def adjust_pocket(
    goal_id: uuid.UUID,
    data: GoalAdjustmentCreate,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    try:
        goal = await goal_service.adjust_pocket(
            session, goal_id, ctx.workspace.id, ctx.user_id, data
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    if goal is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Goal not found")
    return goal


@router.get("/{goal_id}", response_model=GoalRead)
async def get_goal(
    goal_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    goal = await goal_service.get_goal(session, goal_id, ctx.workspace.id, ctx.user_id)
    if not goal:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Goal not found")
    return goal


@router.patch("/{goal_id}", response_model=GoalRead)
async def update_goal(
    goal_id: uuid.UUID,
    data: GoalUpdate,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    # Same handling as create_goal: read the id first, log unexpected errors
    # and answer them with the fixed message.
    workspace_id = ctx.workspace.id
    try:
        goal = await goal_service.update_goal(session, goal_id, workspace_id, ctx.user_id, data)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception:
        logger.exception("Updating goal %s failed in workspace %s", goal_id, workspace_id)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=GOAL_SAVE_FAILED)
    if not goal:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Goal not found")
    return goal


@router.delete("/{goal_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_goal(
    goal_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    deleted = await goal_service.delete_goal(session, goal_id, ctx.workspace.id)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Goal not found")
