"""propose_create_transaction can record that the money already moved."""

import uuid

import pytest

import mcp_server.tools  # noqa: F401 - registers the tools
from app.models.transaction import Transaction
from mcp_server.auth import CallContext
from mcp_server.registry import REGISTRY


@pytest.mark.parametrize(
    ("args", "paid"), [({}, False), ({"is_paid": False}, False), ({"is_paid": True}, True)]
)
async def test_create_transaction_paid_mark(
    session, test_user, test_workspace, test_account, args, paid
):
    result = await REGISTRY["propose_create_transaction"].handler(
        session=session,
        ctx=CallContext(user_id=test_user.id, workspace_id=test_workspace.id, external=True),
        description="Lunch",
        amount=50,
        type="debit",
        account_id=str(test_account.id),
        apply=True,
        **args,
    )
    assert result["proposed"]["is_paid"] is paid
    assert (await session.get(Transaction, uuid.UUID(result["id"]))).is_paid is paid
