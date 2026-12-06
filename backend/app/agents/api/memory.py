"""What an agent remembers, from its page (ADR 0071).

GET    /api/agents/memory?agent_id=   what this agent reads: general, and about you
POST   /api/agents/memory             add an entry (also Undo of a removal)
PATCH  /api/agents/memory/{id}        rewrite an entry, or keep it for every agent or one
DELETE /api/agents/memory/{id}        forget an entry

Entries about a person are theirs alone: no one else lists, edits or removes
them. General entries are read in everyone's conversations, so changing them
takes someone who can change the workspace. Entries are read by every agent
unless kept for one.
"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.models.memory import AgentMemory
from app.agents.runtime.memory_tool import write_refusal
from app.agents.services import agent_service, memory_service
from app.core.database import get_async_session
from app.core.workspace_context import WorkspaceContext, current_workspace

router = APIRouter(prefix="/api/agents/memory", tags=["agents"])


class MemoryEntry(BaseModel):
    id: uuid.UUID
    scope: Literal["person", "general"]
    #: Read by this agent only; otherwise by every agent of the workspace.
    agent_only: bool
    content: str
    source: str
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class MemoryList(BaseModel):
    enabled: bool
    general: list[MemoryEntry]
    mine: list[MemoryEntry]
    can_edit_general: bool
    #: Entries stored of each kind, other agents' own included: what the
    #: limit counts, so it can read more than this agent's list.
    mine_used: int = 0
    general_used: int = 0
    max_entries: int = memory_service.MAX_ENTRIES
    max_chars: int = memory_service.KIND_MAX_CHARS


class MemoryCreate(BaseModel):
    agent_id: uuid.UUID
    scope: Literal["person", "general"] = "person"
    agent_only: bool = False
    content: str = Field(min_length=1, max_length=memory_service.ENTRY_MAX)


class MemoryUpdate(BaseModel):
    content: Optional[str] = Field(default=None, min_length=1, max_length=memory_service.ENTRY_MAX)
    agent_only: Optional[bool] = None
    #: The agent whose page the entry is kept for, when moved to one agent.
    agent_id: Optional[uuid.UUID] = None
    #: The text the caller last saw (Undo): refused with 409 if it changed since.
    expected: Optional[str] = Field(default=None, max_length=memory_service.ENTRY_MAX)


def _read(entry: AgentMemory) -> MemoryEntry:
    return MemoryEntry(
        id=entry.id, scope="person" if entry.user_id is not None else "general",
        agent_only=entry.agent_id is not None, content=entry.content, source=entry.source,
        created_at=entry.created_at, updated_at=entry.updated_at,
    )


async def _check_write(session: AsyncSession, ctx: WorkspaceContext, scope: str) -> None:
    if scope == memory_service.GENERAL and not ctx.can_write:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="What the agent knows in general is changed by who can change the workspace",
        )
    held = await write_refusal(session, ctx.workspace.id, ctx.user_id)
    if held:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=held)


def _refused(exc: memory_service.MemoryRefused) -> HTTPException:
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc))


@router.get("", response_model=MemoryList)
async def list_memory(
    agent_id: uuid.UUID = Query(...),
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
) -> MemoryList:
    agent = await agent_service.get_agent(session, agent_id, ctx.workspace.id)
    if agent is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent not found")
    rows = await memory_service.entries(session, ctx.workspace.id, agent.id, ctx.user_id)
    return MemoryList(
        enabled=agent.memory_enabled,
        general=[_read(r) for r in rows if r.user_id is None],
        mine=[_read(r) for r in rows if r.user_id is not None],
        can_edit_general=ctx.can_write,
        mine_used=await memory_service.stored_count(session, ctx.workspace.id, ctx.user_id),
        general_used=await memory_service.stored_count(session, ctx.workspace.id, None),
    )


@router.post("", response_model=MemoryEntry, status_code=status.HTTP_201_CREATED)
async def add_memory(
    body: MemoryCreate,
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
) -> MemoryEntry:
    agent = await agent_service.get_agent(session, body.agent_id, ctx.workspace.id)
    if agent is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent not found")
    await _check_write(session, ctx, body.scope)
    try:
        entry = await memory_service.add(
            session, workspace_id=ctx.workspace.id, agent_id=agent.id, user_id=ctx.user_id,
            scope=body.scope, content=body.content, agent_only=body.agent_only,
        )
    except memory_service.MemoryRefused as exc:
        raise _refused(exc) from exc
    return _read(entry)


async def _entry(session: AsyncSession, ctx: WorkspaceContext, memory_id: uuid.UUID) -> AgentMemory:
    entry = await memory_service.get(session, ctx.workspace.id, memory_id, ctx.user_id)
    if entry is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Memory not found")
    await _check_write(session, ctx, memory_service.scope_of(entry))
    return entry


@router.patch("/{memory_id}", response_model=MemoryEntry)
async def edit_memory(
    memory_id: uuid.UUID,
    body: MemoryUpdate,
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
) -> MemoryEntry:
    entry = await _entry(session, ctx, memory_id)
    if body.content is None and body.agent_only is None:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Nothing to change")
    if body.agent_id is not None and await agent_service.get_agent(session, body.agent_id, ctx.workspace.id) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent not found")
    try:
        return _read(await memory_service.edit(
            session, entry, body.content, agent_id=body.agent_id, agent_only=body.agent_only,
            expected=body.expected,
        ))
    except memory_service.MemoryChanged as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except memory_service.MemoryRefused as exc:
        raise _refused(exc) from exc


@router.delete("/{memory_id}", status_code=status.HTTP_204_NO_CONTENT)
async def forget_memory(
    memory_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
) -> None:
    await memory_service.remove(session, await _entry(session, ctx, memory_id))
