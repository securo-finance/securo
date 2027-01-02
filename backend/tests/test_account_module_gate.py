"""A module off the account's list is off on the API and on MCP, not just in the menu.

ADR 0054 says a module left off the operator's list "resolves as off and its
routes answer 404". These tests hold every gated module to that, through its
HTTP routes and its MCP tools, and check nothing changes with
MANAGED_INSTANCE off or with no list.
"""
from __future__ import annotations

import pytest
from httpx import AsyncClient
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

import mcp_server.tools  # noqa: F401  (registers the tools)
from app.core.config import get_settings
from app.models.transaction_split import TransactionSplit
from app.services import module_limit_service
from app.services.module_service import ModuleId
from mcp_server.auth import CallContext, ToolAccessDenied
from mcp_server.registry import REGISTRY, call_tool
from mcp_server.tool_modules import TOOL_MODULES

TOKEN = "operator-secret-token"

# At least one read and, where the module writes, one write route per module.
ROUTES: list[tuple[ModuleId, str, str]] = [
    (ModuleId.SPLIT_GROUPS, "GET", "/api/groups"),
    (ModuleId.SPLIT_GROUPS, "POST", "/api/groups"),
    (ModuleId.BUDGETS, "GET", "/api/budgets"),
    (ModuleId.BUDGETS, "POST", "/api/budgets"),
    (ModuleId.ASSETS, "GET", "/api/assets"),
    (ModuleId.ASSETS, "POST", "/api/assets"),
    (ModuleId.ASSETS, "GET", "/api/asset-groups"),
    (ModuleId.GOALS, "GET", "/api/goals"),
    (ModuleId.GOALS, "POST", "/api/goals"),
    (ModuleId.RECURRING, "GET", "/api/recurring-transactions"),
    (ModuleId.RECURRING, "POST", "/api/recurring-transactions"),
    (ModuleId.RULES, "GET", "/api/rules"),
    (ModuleId.RULES, "POST", "/api/rules"),
    (ModuleId.PAYEES, "GET", "/api/payees"),
    (ModuleId.PAYEES, "POST", "/api/payees"),
    (ModuleId.IMPORT, "GET", "/api/import-logs"),
    (ModuleId.IMPORT, "POST", "/api/transactions/import/preview"),
]


def _without(module: ModuleId) -> list[str]:
    return [m.value for m in ModuleId if m is not module]


async def _call(client: AsyncClient, method: str, path: str, headers: dict) -> int:
    if method == "GET":
        return (await client.get(path, headers=headers)).status_code
    return (await client.post(path, json={}, headers=headers)).status_code


@pytest.mark.parametrize(("module", "method", "path"), ROUTES, ids=lambda v: str(v))
async def test_a_module_off_the_list_answers_404_only_on_a_managed_instance(
    monkeypatch,
    client: AsyncClient,
    session: AsyncSession,
    test_user,
    test_workspace,
    auth_headers,
    module: ModuleId,
    method: str,
    path: str,
):
    headers = {**auth_headers, "X-Workspace-Id": str(test_workspace.id)}
    await module_limit_service.set_limit(session, test_user.id, _without(module))
    await session.commit()

    # MANAGED_INSTANCE off: the list is never read, the route is as on main.
    assert await _call(client, method, path, headers) != 404

    monkeypatch.setattr(get_settings(), "managed_instance", True)
    assert await _call(client, method, path, headers) == 404

    # No list: every module again.
    await module_limit_service.set_limit(session, test_user.id, None)
    await session.commit()
    assert await _call(client, method, path, headers) != 404


async def test_a_module_on_the_list_stays_open(
    monkeypatch, client: AsyncClient, session: AsyncSession, test_user, test_workspace, auth_headers
):
    monkeypatch.setattr(get_settings(), "managed_instance", True)
    await module_limit_service.set_limit(session, test_user.id, _without(ModuleId.BUDGETS))
    await session.commit()
    headers = {**auth_headers, "X-Workspace-Id": str(test_workspace.id)}
    assert (await client.get("/api/goals", headers=headers)).status_code == 200
    assert (await client.get("/api/budgets", headers=headers)).status_code == 404


async def test_bulk_add_to_group_is_part_of_split_groups(
    monkeypatch,
    client: AsyncClient,
    session: AsyncSession,
    test_user,
    test_workspace,
    auth_headers,
    test_transactions,
):
    """The route lives on the transactions router but writes split rows, so
    with split_groups off it answers 404 like /api/groups and writes nothing."""
    headers = {**auth_headers, "X-Workspace-Id": str(test_workspace.id)}
    created = await client.post(
        "/api/groups", json={"name": "Trip", "default_currency": "BRL"}, headers=headers
    )
    assert created.status_code in (200, 201), created.text
    group_id = created.json()["id"]
    for name in ("Ana", "Bia"):
        member = await client.post(
            f"/api/groups/{group_id}/members", json={"name": name}, headers=headers
        )
        assert member.status_code in (200, 201), member.text
    body = {
        "transaction_ids": [str(test_transactions[0].id)],
        "group_id": group_id,
        "share_type": "equal",
    }

    monkeypatch.setattr(get_settings(), "managed_instance", True)
    user_id = test_user.id  # read before expire_all() drops the loaded row
    await module_limit_service.set_limit(session, user_id, _without(ModuleId.SPLIT_GROUPS))
    await session.commit()
    # The group requests above loaded the workspace into this shared session;
    # drop that copy so the request reads the list just written onto it.
    session.expire_all()
    refused = await client.patch("/api/transactions/bulk-add-to-group", json=body, headers=headers)
    assert refused.status_code == 404, refused.text
    assert await session.scalar(select(func.count()).select_from(TransactionSplit)) == 0

    # With the module back on, the same request goes through.
    await module_limit_service.set_limit(session, user_id, None)
    await session.commit()
    session.expire_all()
    allowed = await client.patch("/api/transactions/bulk-add-to-group", json=body, headers=headers)
    assert allowed.status_code == 200, allowed.text
    assert await session.scalar(select(func.count()).select_from(TransactionSplit)) == 2  # one per member


def test_every_gated_tool_exists():
    assert set(TOOL_MODULES) <= set(REGISTRY)


@pytest.mark.parametrize(
    ("module", "tool"),
    [
        (ModuleId.GOALS, "list_goals"),
        (ModuleId.BUDGETS, "list_budgets"),
        (ModuleId.SPLIT_GROUPS, "list_groups"),
        (ModuleId.ASSETS, "list_assets"),
        (ModuleId.RECURRING, "list_recurring_transactions"),
        (ModuleId.RULES, "list_rules"),
        (ModuleId.PAYEES, "list_payees"),
    ],
)
async def test_a_tool_of_a_module_off_the_list_is_refused(
    monkeypatch, session: AsyncSession, test_user, test_workspace, module: ModuleId, tool: str
):
    ctx = CallContext(user_id=test_user.id, workspace_id=test_workspace.id, external=True)
    await module_limit_service.set_limit(session, test_user.id, _without(module))
    await session.commit()

    await call_tool(session, ctx, tool, {})  # managed off: as on main

    monkeypatch.setattr(get_settings(), "managed_instance", True)
    with pytest.raises(ToolAccessDenied, match="isn't available"):
        await call_tool(session, ctx, tool, {})
    # A tool of a module every workspace keeps is untouched.
    await call_tool(session, ctx, "list_categories", {})


@pytest.mark.parametrize(
    "body",
    [{}, {"extra": 1}, {"module": ["transactions"]}, {"modules": ["transactions"], "extra": 1}],
    ids=["empty", "unknown-field", "misspelt-key", "extra-beside-modules"],
)
async def test_a_put_without_modules_or_with_an_unknown_field_is_refused(
    monkeypatch, client: AsyncClient, session: AsyncSession, test_user, body: dict
):
    monkeypatch.setattr(get_settings(), "operator_token", SecretStr(TOKEN))
    headers = {"Authorization": f"Bearer {TOKEN}"}
    path = f"/api/operator/modules/{test_user.id}"
    assert (await client.put(path, json={"modules": ["accounts"]}, headers=headers)).status_code == 200

    refused = await client.put(path, json=body, headers=headers)
    assert refused.status_code == 422, refused.text
    assert (await client.get(path, headers=headers)).json()["modules"] == ["accounts"]

    cleared = await client.put(path, json={"modules": None}, headers=headers)
    assert cleared.status_code == 200
    assert cleared.json()["modules"] is None
