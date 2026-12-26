"""Routines: work an agent does on its own, on a schedule (ADR 0070).

GET    /api/agents/routines?agent_id=        the workspace's routines (or one agent's)
POST   /api/agents/routines                  set one up
GET    /api/agents/routines/runs/{run_id}    one run and its report
PATCH  /api/agents/routines/{id}             change it, pause or resume it
DELETE /api/agents/routines/{id}             remove it
POST   /api/agents/routines/{id}/run         run it now
GET    /api/agents/routines/{id}/runs        what it ran and reported

A run acts with the access of whoever set the routine up, so only that
person or the workspace's owner changes it; whoever rewrites what it does
or when becomes the person it acts as.
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.models.routine import AgentRoutine, AgentRoutineRun
from app.agents.services import routine_service as service
from app.agents.services.managed_assistant import refuse_on_managed_instance
from app.core.database import get_async_session
from app.core.workspace_context import WorkspaceContext, current_workspace, current_writable_workspace

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/agents/routines", tags=["agents"])


class RunSummary(BaseModel):
    id: uuid.UUID
    status: str
    trigger: str
    report_title: Optional[str] = None
    error: Optional[str] = None
    #: Why a run failed, as a code the page words: creator_left, cannot_write,
    #: agent_gone, timeout, stopped or agent_error.
    reason: Optional[str] = None
    conversation_id: Optional[uuid.UUID] = None
    created_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None


class RunRead(RunSummary):
    routine_id: uuid.UUID
    report: Optional[str] = None


class RoutineRead(BaseModel):
    id: uuid.UUID
    agent_id: uuid.UUID
    name: str
    instructions: str
    schedule: dict[str, Any]
    notify: str
    active: bool
    paused_reason: Optional[str] = None
    next_run_at: Optional[datetime] = None
    last_run_at: Optional[datetime] = None
    created_by: uuid.UUID
    mine: bool
    can_manage: bool
    last_run: Optional[RunSummary] = None


class RoutineCreate(BaseModel):
    agent_id: uuid.UUID
    name: str = Field(min_length=1, max_length=120)
    instructions: str = Field(min_length=1, max_length=service.INSTRUCTIONS_MAX)
    schedule: dict[str, Any]
    notify: Optional[str] = None


class RoutineUpdate(BaseModel):
    name: Optional[str] = Field(default=None, max_length=120)
    instructions: Optional[str] = Field(default=None, max_length=service.INSTRUCTIONS_MAX)
    schedule: Optional[dict[str, Any]] = None
    notify: Optional[str] = None
    active: Optional[bool] = None


def _summary(run: AgentRoutineRun) -> RunSummary:
    return RunSummary(
        id=run.id, status=run.status, trigger=run.trigger, report_title=run.report_title, error=run.error,
        reason=(run.data or {}).get("reason") if run.status == "failed" else None,
        conversation_id=run.conversation_id, created_at=run.created_at, finished_at=run.finished_at,
    )


def _can_manage(ctx: WorkspaceContext, routine: AgentRoutine) -> bool:
    return ctx.can_write and (routine.user_id == ctx.user_id or ctx.is_owner)


def _read(ctx: WorkspaceContext, routine: AgentRoutine, last: Optional[AgentRoutineRun]) -> RoutineRead:
    return RoutineRead(
        id=routine.id, agent_id=routine.agent_id, name=routine.name, instructions=routine.instructions,
        schedule=routine.schedule, notify=routine.notify, active=routine.active,
        paused_reason=routine.paused_reason, next_run_at=routine.next_run_at, last_run_at=routine.last_run_at,
        created_by=routine.user_id, mine=routine.user_id == ctx.user_id,
        can_manage=_can_manage(ctx, routine), last_run=_summary(last) if last else None,
    )


def _refused(exc: service.RoutineError) -> HTTPException:
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc))


async def _managed(session: AsyncSession, ctx: WorkspaceContext, routine_id: uuid.UUID) -> AgentRoutine:
    routine = await service.get(session, ctx.workspace.id, routine_id)
    if routine is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Routine not found")
    if not _can_manage(ctx, routine):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only who set it up, or the owner, changes it")
    return routine


def dispatch(workspace_id: uuid.UUID, run_id: uuid.UUID) -> None:
    """Hand a run to the worker. With the broker down the run stays queued,
    and the scheduler hands it off again within minutes."""
    from app.worker import celery_app

    try:
        celery_app.send_task("app.agents.tasks.routines.run_agent_routine", args=[str(workspace_id), str(run_id)])
    except Exception:  # noqa: BLE001
        logger.warning("could not hand routine run %s to the worker; the scheduler will", run_id)


@router.get("", response_model=list[RoutineRead])
async def list_routines(
    agent_id: Optional[uuid.UUID] = Query(None),
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
) -> list[RoutineRead]:
    routines = await service.list_routines(session, ctx.workspace.id, agent_id)
    last = await service.last_runs(session, [r.id for r in routines])
    return [_read(ctx, r, last.get(r.id)) for r in routines]


@router.post(
    "", response_model=RoutineRead, status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(refuse_on_managed_instance)],
)
async def create_routine(
    body: RoutineCreate,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
) -> RoutineRead:
    try:
        routine = await service.create(
            session, ctx.workspace.id, ctx.user_id, agent_id=body.agent_id, name=body.name,
            instructions=body.instructions, schedule=body.schedule, notify=body.notify,
        )
    except service.RoutineError as exc:
        raise _refused(exc) from exc
    return _read(ctx, routine, None)


@router.get("/runs/{run_id}", response_model=RunRead)
async def get_run(
    run_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
) -> RunRead:
    run = await service.get_run(session, ctx.workspace.id, run_id)
    if run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Run not found")
    return RunRead(**_summary(run).model_dump(), routine_id=run.routine_id, report=run.report)


@router.patch("/{routine_id}", response_model=RoutineRead, dependencies=[Depends(refuse_on_managed_instance)])
async def update_routine(
    routine_id: uuid.UUID,
    body: RoutineUpdate,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
) -> RoutineRead:
    routine = await _managed(session, ctx, routine_id)
    changes = body.model_dump(exclude_unset=True)
    if any(k in changes for k in ("instructions", "schedule")):
        # Whoever decides what it does, and when, is who it acts as.
        routine.user_id = ctx.user_id
    try:
        routine = await service.update_routine(session, routine, **changes)
    except service.RoutineError as exc:
        raise _refused(exc) from exc
    last = (await service.last_runs(session, [routine.id])).get(routine.id)
    return _read(ctx, routine, last)


@router.delete("/{routine_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_routine(
    routine_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
) -> None:
    await service.delete(session, await _managed(session, ctx, routine_id))


@router.post("/{routine_id}/run", response_model=RunSummary, status_code=status.HTTP_202_ACCEPTED)
async def run_routine(
    routine_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
) -> RunSummary:
    routine = await _managed(session, ctx, routine_id)
    try:
        run = await service.run_now(session, routine)
    except service.RoutineError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    dispatch(routine.workspace_id, run.id)
    return _summary(run)


@router.get("/{routine_id}/runs", response_model=list[RunSummary])
async def list_runs(
    routine_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
) -> list[RunSummary]:
    routine = await service.get(session, ctx.workspace.id, routine_id)
    if routine is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Routine not found")
    return [_summary(r) for r in await service.runs_of(session, routine)]
