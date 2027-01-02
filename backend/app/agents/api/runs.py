"""Following and stopping agent runs (ADR 0068).

A run belongs to a conversation; whoever can read the conversation (same
workspace) can follow its run, and whoever can write in the workspace can
stop it.
"""
from __future__ import annotations

import uuid
from typing import AsyncIterator, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import StreamingResponse

from app.agents.runtime import runs
from app.agents.services import conversation_service
from app.core.database import get_async_session
from app.core.workspace_context import WorkspaceContext, current_workspace, current_writable_workspace

router = APIRouter(prefix="/api/agents", tags=["agents"])

SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"}


async def _run_in_workspace(run_id: uuid.UUID, ctx: WorkspaceContext) -> dict[str, str]:
    info = await runs.run_info(str(run_id))
    # Another workspace's run reads as no run at all.
    if info is None or info.get("workspace_id") != str(ctx.workspace.id):
        raise HTTPException(status_code=404, detail="run not found")
    return info


@router.get("/conversations/{conversation_id}/run")
async def conversation_run(
    conversation_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
):
    """The run going in this conversation, so a chat that opens on it follows
    the answer as it arrives."""
    conv = await conversation_service.get_conversation(session, conversation_id, ctx.workspace.id)
    if conv is None:
        raise HTTPException(status_code=404, detail="conversation not found")
    going = await runs.active_run(conversation_id)
    if not going:
        return {"run_id": None, "status": None}
    return {"run_id": going["run_id"], "status": going.get("status")}


@router.get("/runs/active")
async def my_active_runs(ctx: WorkspaceContext = Depends(current_workspace)):
    """What the agents are doing for this person in this workspace right now:
    the app shows it on the agent button while anything runs."""
    return {
        "items": [
            {
                "run_id": item["run_id"],
                "conversation_id": item.get("conversation_id"),
                "agent_id": item.get("agent_id") or None,
                "label": item.get("label") or "",
                "activity": item.get("activity") or "thinking",
                "started_at": float(item.get("started") or 0),
            }
            for item in await runs.runs_of(ctx.user_id, ctx.workspace.id)
        ],
    }


_MAX_STREAM_PART = 2**64 - 1


@router.get("/runs/{run_id}/events")
async def follow_run(
    run_id: uuid.UUID,
    # A Redis stream id (`<ms>` or `<ms>-<seq>`), checked here so a bad one
    # is a 422 rather than a stream that breaks after it started.
    after: Optional[str] = Query(None, max_length=40, pattern=r"^[0-9]+(-[0-9]+)?$"),
    ctx: WorkspaceContext = Depends(current_workspace),
):
    # Each part must also fit Redis's 64-bit stream id.
    if after and any(int(part) > _MAX_STREAM_PART for part in after.split("-")):
        raise HTTPException(status_code=422, detail="invalid event cursor")
    await _run_in_workspace(run_id, ctx)

    async def gen() -> AsyncIterator[bytes]:
        async for entry_id, payload in runs.follow(str(run_id), after):
            yield runs.sse(entry_id, payload)

    return StreamingResponse(gen(), media_type="text/event-stream", headers=SSE_HEADERS)


@router.post("/runs/{run_id}/cancel", status_code=202)
async def cancel_run(
    run_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
):
    info = await _run_in_workspace(run_id, ctx)
    if info.get("status") in runs.ACTIVE:
        await runs.request_cancel(str(run_id))
    return {"run_id": str(run_id), "status": info.get("status")}
