from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.services import budget_service
from mcp_server.auth import CallContext
from mcp_server.registry import tool
from mcp_server.tools._helpers import num, parse_date, resolve_workspace_id


def _first_present(d: dict[str, Any], *keys: str) -> Any:
    """Return the first key whose value is not None (preserving explicit 0 / Decimal('0.00'))."""
    for key in keys:
        value = d.get(key)
        if value is not None:
            return value
    return None


@tool(
    name="get_budget_vs_actual",
    description=(
        "For each budgeted category in the given month, return budget amount, "
        "actual spending, and the variance. Defaults to the current month."
    ),
    parameters={
        "type": "object",
        "properties": {
            "month": {"type": "string", "format": "date", "description": "Any date inside the target month (YYYY-MM-DD)"},
        },
        "additionalProperties": False,
    },
    tags=["read", "budgets"],
)
async def get_budget_vs_actual(
    *,
    session: AsyncSession,
    ctx: CallContext,
    month: str | None = None,
) -> dict[str, Any]:
    target = parse_date(month) or app_today().replace(day=1)
    ws_id = await resolve_workspace_id(session, ctx)
    rows = await budget_service.get_budget_vs_actual(session, ws_id, ctx.user_id, month=target)
    items = []
    for r in rows:
        # BudgetVsActual is a Pydantic model; serialize defensively.
        d = r.model_dump() if hasattr(r, "model_dump") else r.__dict__
        items.append({
            "category_id": str(d.get("category_id")) if d.get("category_id") else None,
            "category_name": d.get("category_name"),
            "budget_amount": num(_first_present(d, "budget_amount", "amount")),
            "actual_amount": num(_first_present(d, "actual_amount", "actual", "spent")),
            "remaining": num(d.get("remaining")),
            "currency": d.get("currency"),
            "rollover": bool(d.get("rollover", False)),
            "reset_rollover": bool(d.get("reset_rollover", False)),
            "carryover_amount": num(d.get("carryover_amount")),
            "effective_budget_amount": num(d.get("effective_budget_amount")),
        })
    return {"month": target.isoformat(), "items": items, "total": len(items)}
