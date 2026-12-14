from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.services import category_group_service, category_service
from mcp_server.auth import CallContext
from mcp_server.registry import tool
from mcp_server.tools._helpers import resolve_workspace_id


@tool(
    name="list_categories",
    description=(
        "List the user's categories. Each category has an id, name, icon, color, "
        "and the group_id and group_name it belongs to (null if ungrouped). "
        "`category_groups` maps every visible category group id to its name, "
        "including groups with no categories. These are not the shared expense "
        "groups of `list_groups`. Use the ids when filtering or proposing "
        "categorization."
    ),
    parameters={"type": "object", "properties": {}, "additionalProperties": False},
    tags=["read", "categories"],
)
async def list_categories(
    *,
    session: AsyncSession,
    ctx: CallContext,
) -> dict[str, Any]:
    ws_id = await resolve_workspace_id(session, ctx)
    cats = await category_service.get_categories(session, ws_id)
    groups = await category_group_service.get_groups(session, ws_id)
    group_names = {g.id: g.name for g in groups}
    items = [
        {
            "id": str(c.id),
            "name": c.name,
            "group_id": str(c.group_id) if c.group_id else None,
            "group_name": group_names.get(c.group_id),
            "icon": c.icon,
            "color": c.color,
            "is_system": bool(c.is_system),
            "treat_as_transfer": bool(getattr(c, "treat_as_transfer", False)),
            "is_income": bool(c.is_income),
        }
        for c in cats
    ]
    return {
        "items": items,
        "total": len(items),
        "category_groups": {str(gid): name for gid, name in group_names.items()},
    }
