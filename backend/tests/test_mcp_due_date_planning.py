"""The agent must see the same bill dates as the transaction list."""
import uuid
from datetime import date
from decimal import Decimal

import pytest

import mcp_server.tools  # noqa: F401
from app.models.category import Category
from app.models.transaction import Transaction
from mcp_server.auth import CallContext
from mcp_server.registry import REGISTRY, ToolInputError


@pytest.fixture
def ctx(test_user, test_workspace):
    return CallContext(user_id=test_user.id, workspace_id=test_workspace.id)


async def seed(session, test_user, test_workspace, test_account, **changes):
    fields = dict(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        account_id=test_account.id, description="Installment purchase", amount=Decimal("10"),
        amount_primary=Decimal("50"), currency="USD", type="debit", status="posted",
        date=date(2026, 11, 10), effective_date=date(2026, 12, 7), source="manual",
    )
    fields.update(changes)
    tx = Transaction(**fields)
    session.add(tx)
    await session.commit()
    return tx


@pytest.mark.parametrize("group_by,expected", [("account", None), ("day", "2026-12-07"), ("month", "2026-12")])
async def test_aggregate_effective_period_and_buckets(session, ctx, test_user, test_workspace, test_account, group_by, expected):
    await seed(session, test_user, test_workspace, test_account)
    aggregate = REGISTRY["aggregate"].handler
    args = dict(session=session, ctx=ctx, group_by=group_by, from_date="2026-12-01", to_date="2026-12-31")
    assert (await aggregate(**args))["items"] == []
    result = await aggregate(**args, accounting_mode="accrual")
    assert result["date_basis"] == "reporting_date"
    assert result["items"][0]["value"] == 50
    assert result["items"][0]["count"] == 1
    assert result["items"][0]["bucket"] == (expected or str(test_account.id))


async def test_bill_and_reporting_overrides_win(session, ctx, test_user, test_workspace, test_account):
    await seed(session, test_user, test_workspace, test_account, effective_bill_date=date(2027, 1, 9))
    await seed(session, test_user, test_workspace, test_account, effective_bill_date=date(2027, 1, 9), reporting_date_override=date(2027, 2, 9))
    result = await REGISTRY["aggregate"].handler(session=session, ctx=ctx, accounting_mode="accrual", group_by="month")
    assert {r["bucket"]: r["value"] for r in result["items"]} == {"2027-01": 50, "2027-02": 50}


async def test_ignore_filter_and_installment_metadata(session, ctx, test_user, test_workspace, test_account):
    series = uuid.uuid4()
    tx = await seed(session, test_user, test_workspace, test_account, installment_number=3,
                    total_installments=6, installment_series_id=series,
                    installment_purchase_date=date(2026, 9, 10))
    await seed(session, test_user, test_workspace, test_account, is_ignored=True)
    category = Category(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
                        name="Ignored", is_ignored=True)
    session.add(category)
    await session.commit()
    await seed(session, test_user, test_workspace, test_account, category_id=category.id)
    await seed(session, test_user, test_workspace, test_account, source="opening_balance")
    result = await REGISTRY["list_transactions"].handler(session=session, ctx=ctx, exclude_ignored=True, accounting_mode="accrual")
    assert result["total"] == 1
    row = result["items"][0]
    assert row["id"] == str(tx.id)
    assert (row["installment_number"], row["total_installments"]) == (3, 6)
    assert row["installment_series_id"] == str(series)
    assert row["installment_purchase_date"] == "2026-09-10"
    assert row["reporting_date"] == "2026-12-07"
    assert row["is_ignored"] is False
    aggregate = REGISTRY["aggregate"].handler
    assert sum(r["value"] for r in (await aggregate(session=session, ctx=ctx))["items"]) == 150
    assert (await aggregate(session=session, ctx=ctx, exclude_ignored=True))["items"][0]["value"] == 50


async def test_accounts_expose_cycle(session, ctx, test_account):
    test_account.statement_close_day = 30
    test_account.payment_due_day = 7
    test_account.display_name = "Household card"
    await session.commit()
    result = await REGISTRY["list_accounts"].handler(session=session, ctx=ctx)
    row = next(r for r in result["items"] if r["id"] == str(test_account.id))
    assert row["statement_close_day"] == 30
    assert row["payment_due_day"] == 7
    assert row["display_name"] == "Household card"


async def test_unknown_accounting_mode_is_rejected(session, ctx):
    with pytest.raises(ToolInputError, match="accounting_mode"):
        await REGISTRY["aggregate"].handler(session=session, ctx=ctx, accounting_mode="due")


async def test_ignored_category_part_uses_shared_filter(session, ctx, test_user, test_workspace, test_account):
    from app.models.transaction_category_line import TransactionCategoryLine

    counted = Category(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Counted")
    ignored = Category(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Ignored part", is_ignored=True)
    session.add_all([counted, ignored])
    await session.commit()
    row = await seed(session, test_user, test_workspace, test_account, amount=Decimal("100"),
                     amount_primary=Decimal("100"), currency="BRL", has_category_lines=True)
    session.add_all([
        TransactionCategoryLine(workspace_id=test_workspace.id, transaction_id=row.id,
                                category_id=counted.id, amount=Decimal("60"), position=0),
        TransactionCategoryLine(workspace_id=test_workspace.id, transaction_id=row.id,
                                category_id=ignored.id, amount=Decimal("40"), position=1),
    ])
    await session.commit()
    aggregate = REGISTRY["aggregate"].handler
    args = dict(session=session, ctx=ctx, group_by="account", accounting_mode="accrual")
    assert (await aggregate(**args))["items"][0]["value"] == 100
    result = await aggregate(**args, exclude_ignored=True)
    assert result["items"][0]["value"] == 60
    assert result["items"][0]["count"] == 1
