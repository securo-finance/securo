"""The MCP servers a workspace's agents may use (ADR 0069).

GET    /api/agents/mcp-servers              every server: Securo's, the instance's, the workspace's
POST   /api/agents/mcp-servers              add one by hand
PATCH  /api/agents/mcp-servers/{id}         rename, switch on or off, change its address,
                                            header or (a plugin's) fields
DELETE /api/agents/mcp-servers/{id}         remove one added by hand
POST   /api/agents/mcp-servers/{id}/check   ask it for its tools now

Changing anything is for the workspace's owner, as installing a plugin
that reaches outside is: these servers get what the agents send them.
"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.services import mcp_server_service as service
from app.agents.services.managed_assistant import refuse_on_managed_instance
from app.core.database import get_async_session
from app.core.workspace_context import WorkspaceContext, current_workspace, current_writable_workspace

router = APIRouter(prefix="/api/agents/mcp-servers", tags=["agents"])


class FieldRead(BaseModel):
    key: str
    label: str
    secret: bool
    required: bool
    value: Optional[str] = None
    filled: bool


class ServerRead(BaseModel):
    id: Optional[uuid.UUID]
    name: str
    label: str
    source: str
    address: str
    enabled: bool
    ready: bool
    plugin_id: Optional[str] = None
    description: Optional[str] = None
    header_name: Optional[str] = None
    has_secret: bool = False
    fields: list[FieldRead] = []
    tool_count: Optional[int] = None
    last_error: Optional[str] = None
    checked_at: Optional[datetime] = None


class ServerCreate(BaseModel):
    label: str = Field(min_length=1, max_length=120)
    url: str = Field(min_length=1, max_length=2000)
    header_name: Optional[str] = Field(default=None, max_length=100)
    header_value: Optional[str] = Field(default=None, max_length=4000)


class ServerUpdate(BaseModel):
    label: Optional[str] = Field(default=None, max_length=120)
    enabled: Optional[bool] = None
    url: Optional[str] = Field(default=None, max_length=2000)
    header_name: Optional[str] = Field(default=None, max_length=100)
    header_value: Optional[str] = Field(default=None, max_length=4000)
    clear_header: bool = False
    values: Optional[dict[str, Optional[str]]] = None


class CheckResult(BaseModel):
    server: ServerRead
    tools: list[dict[str, str]]


def _lang(ctx: WorkspaceContext) -> str:
    return (ctx.user.preferences or {}).get("language") or ctx.workspace.locale or "en"


def _read(view: service.ServerView) -> ServerRead:
    return ServerRead(
        **{k: v for k, v in view.__dict__.items() if k != "fields"},
        fields=[FieldRead(**f.__dict__) for f in view.fields],
    )


async def _own(session: AsyncSession, ctx: WorkspaceContext, server_id: uuid.UUID):
    ctx.require_owner()
    row = await service.get(session, ctx.workspace.id, server_id)
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="MCP server not found")
    return row


def _refused(exc: service.McpServerError) -> HTTPException:
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc))


@router.get("", response_model=list[ServerRead])
async def list_servers(
    ctx: WorkspaceContext = Depends(current_workspace),
    session: AsyncSession = Depends(get_async_session),
) -> list[ServerRead]:
    return [_read(v) for v in await service.list_servers(session, ctx.workspace.id, lang=_lang(ctx))]


@router.post(
    "", response_model=ServerRead, status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(refuse_on_managed_instance)],
)
async def create_server(
    body: ServerCreate,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
) -> ServerRead:
    ctx.require_owner()
    try:
        row = await service.create_manual(
            session, ctx.workspace.id, ctx.user_id,
            label=body.label, url=body.url, header_name=body.header_name, header_value=body.header_value,
        )
    except service.McpServerError as exc:
        raise _refused(exc) from exc
    return _read(await service.view_of(session, row, lang=_lang(ctx)))


@router.patch("/{server_id}", response_model=ServerRead, dependencies=[Depends(refuse_on_managed_instance)])
async def update_server(
    server_id: uuid.UUID,
    body: ServerUpdate,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
) -> ServerRead:
    row = await _own(session, ctx, server_id)
    changes: dict[str, Any] = body.model_dump(exclude_unset=True)
    try:
        row = await service.update(session, row, **changes)
    except service.McpServerError as exc:
        raise _refused(exc) from exc
    return _read(await service.view_of(session, row, lang=_lang(ctx)))


@router.delete(
    "/{server_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(refuse_on_managed_instance)]
)
async def delete_server(
    server_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
) -> None:
    row = await _own(session, ctx, server_id)
    try:
        await service.delete(session, row)
    except service.McpServerError as exc:
        raise _refused(exc) from exc


@router.post("/{server_id}/check", response_model=CheckResult)
async def check_server(
    server_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(current_writable_workspace),
    session: AsyncSession = Depends(get_async_session),
) -> CheckResult:
    row = await _own(session, ctx, server_id)
    tools = await service.check(session, row)
    return CheckResult(server=_read(await service.view_of(session, row, lang=_lang(ctx))), tools=tools)
