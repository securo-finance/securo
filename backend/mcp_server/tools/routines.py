"""Routines from the chat (ADR 0070): see them and read what they reported.

Changing one is a proposal (`propose_update_routine`, `propose_delete_routine`
in `proposals.py`): the person applies it, as they do creating one.
"""
from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.services import routine_service
from mcp_server.auth import CallContext
from mcp_server.registry import tool
from mcp_server.tools._helpers import resolve_workspace_id


def _when(value: Any) -> str | None:
    return value.isoformat() if value is not None else None


@tool(
    name="list_routines",
    description=(
        "List the workspace's routines (ADR 0070): work agents do on their own on a schedule. "
        "Each has its id, name, instructions, schedule (in the workspace's timezone), whether it "
        "is on, when it runs next, and its last run (status, report title, run_id). Use it "
        "before changing or removing one, and to find a report to read with read_routine_report. "
        "Pass mine_only=true for this agent's routines only."
    ),
    parameters={
        "type": "object",
        "properties": {"mine_only": {"type": "boolean", "description": "Only the routines of this agent"}},
        "additionalProperties": False,
    },
    tags=["read", "routines"],
)
async def list_routines(*, session: AsyncSession, ctx: CallContext, mine_only: bool = False) -> dict[str, Any]:
    ws_id = await resolve_workspace_id(session, ctx)
    agent_id = ctx.agent_id if mine_only else None
    routines = await routine_service.list_routines(session, ws_id, agent_id)
    last = await routine_service.last_runs(session, [r.id for r in routines])
    items = []
    for r in routines:
        run = last.get(r.id)
        items.append({
            "id": str(r.id),
            "agent_id": str(r.agent_id),
            "name": r.name,
            "instructions": r.instructions,
            "schedule": r.schedule,
            "notify": r.notify,
            "active": r.active,
            "paused_reason": r.paused_reason,
            "next_run_at": _when(r.next_run_at),
            "last_run": {
                "run_id": str(run.id), "status": run.status, "report_title": run.report_title,
                "at": _when(run.finished_at or run.created_at), "error": run.error,
            } if run else None,
        })
    return {"items": items, "total": len(items)}


@tool(
    name="read_routine_report",
    description=(
        "Read what a routine reported (ADR 0070). Pass run_id (from list_routines' last_run) for "
        "one report, or routine_id for that routine's latest reports, newest first. Use it when the "
        "user asks what a routine found."
    ),
    parameters={
        "type": "object",
        "properties": {
            "run_id": {"type": "string", "format": "uuid"},
            "routine_id": {"type": "string", "format": "uuid"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 10},
        },
        "additionalProperties": False,
    },
    tags=["read", "routines"],
)
async def read_routine_report(
    *,
    session: AsyncSession,
    ctx: CallContext,
    run_id: str | None = None,
    routine_id: str | None = None,
    limit: int = 3,
) -> dict[str, Any]:
    ws_id = await resolve_workspace_id(session, ctx)

    def shown(run: Any) -> dict[str, Any]:
        return {
            "run_id": str(run.id), "status": run.status, "title": run.report_title, "report": run.report,
            "at": _when(run.finished_at or run.created_at), "error": run.error,
        }

    try:
        if run_id:
            run = await routine_service.get_run(session, ws_id, uuid.UUID(run_id))
            return shown(run) if run is not None else {"error": "no such report"}
        if routine_id:
            routine = await routine_service.get(session, ws_id, uuid.UUID(routine_id))
            if routine is None:
                return {"error": "no such routine"}
            runs = [r for r in await routine_service.runs_of(session, routine, limit=30) if r.status == "reported"]
            return {"routine": routine.name, "reports": [shown(r) for r in runs[:limit]]}
    except ValueError:
        return {"error": "ids must be UUIDs"}
    return {"error": "pass run_id or routine_id"}
