"""get_cash_flow passes `baseline` through to the report (#1260)."""

import pytest

import mcp_server.tools  # noqa: F401 - registers the tools
from mcp_server.auth import CallContext
from mcp_server.registry import REGISTRY


@pytest.mark.parametrize(
    ("kwargs", "active"),
    [({}, False), ({"baseline": True}, True), ({"baseline": "false"}, False)],
)
async def test_get_cash_flow_baseline(session, test_user, test_workspace, kwargs, active):
    ctx = CallContext(user_id=test_user.id, workspace_id=test_workspace.id)
    report = await REGISTRY["get_cash_flow"].handler(session=session, ctx=ctx, **kwargs)
    assert report["meta"]["baseline_active"] is active
