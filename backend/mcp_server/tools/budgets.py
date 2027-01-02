from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.services import budget_service, financial_month
from mcp_server.auth import CallContext
from mcp_server.registry import tool
from mcp_server.tools._helpers import num, parse_date, resolve_workspace_id


@tool(
    name="get_budget_vs_actual",
    description=(
        "For each category in the given month, return the budget and posted spending. "
        "Remaining excludes pending and planned transactions. "
        "Cleared or missing limits return null for budget_amount and remaining. "
        "Defaults to the current month."
    ),
    parameters={
        "type": "object",
        "properties": {
            "month": {"type": "string", "format": "date", "description": (
                "The target month, as any date whose year and month name it "
                "(YYYY-MM-DD). Omit for the current one. A workspace may start its "
                "months on another day; the reply gives the dates covered."
            )},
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
    ws_id = await resolve_workspace_id(session, ctx)
    span = await financial_month.span_for(session, ws_id, parse_date(month), app_today())
    target = financial_month.key_date(span)
    rows = await budget_service.get_budget_vs_actual(session, ws_id, ctx.user_id, month=target)
    items = []
    for row in rows:
        # Clearing a limit on the Budgets page stores a zero amount.
        budget = None if row.budget_cleared else row.budget_amount
        actual = row.actual_amount
        items.append({
            "category_id": str(row.category_id),
            "category_name": row.category_name,
            "budget_amount": num(budget),
            "actual_amount": num(actual),
            "remaining": num(budget - actual) if budget is not None else None,
            # BudgetVsActual does not currently expose currency.
            "currency": getattr(row, "currency", None),
        })
    return {
        "month": target.isoformat(),
        "from": span.start.isoformat(),
        "to": span.end.isoformat(),
        "items": items,
        "total": len(items),
    }
