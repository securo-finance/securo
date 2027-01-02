"""Explicit account selection changes link eligibility, not cash movements."""

from datetime import date
from decimal import Decimal

import pytest
import pytest_asyncio

from app.models.account import Account
from app.models.transaction import Transaction
from app.schemas.reimbursement import ReimbursementAllocationInput
from app.services.dashboard_service import get_balance_history
from app.services.month_sheet_service import get_month_sheet
from app.services.reimbursement_service import replace_allocations
from app.services.transaction_service import get_transactions

MONTH = date(2025, 5, 1)


@pytest_asyncio.fixture
async def pair(session, test_workspace, test_user, test_superuser):
    async def make(*, separate=False, excluded=True, anchor_excluded=False, status="posted"):
        owner = dict(workspace_id=test_workspace.id, user_id=test_user.id)
        wallet = Account(
            **owner, name="Wallet", type="checking", balance=0, currency="BRL",
            exclude_from_reports=excluded,
        )
        session.add(wallet)
        origin = wallet
        if separate:
            origin = Account(
                **owner, name="Origin", type="checking", balance=0, currency="BRL",
                exclude_from_reports=anchor_excluded,
            )
            session.add(origin)
        await session.flush()
        rows = []
        for account, user, kind, day in [(origin, test_superuser, "debit", 3), (wallet, test_user, "credit", 4)]:
            row = Transaction(
                workspace_id=test_workspace.id, user_id=user.id, account_id=account.id,
                date=MONTH.replace(day=day), description=kind, type=kind, amount=Decimal(100),
                amount_primary=Decimal(100), currency="BRL", source="manual", status=status, is_paid=True,
            )
            session.add(row)
            rows.append(row)
        await session.flush()
        await replace_allocations(session, rows[0], [
            ReimbursementAllocationInput(counterpart_id=rows[1].id, amount=Decimal(100)),
        ])
        await session.commit()
        return origin.id, wallet.id

    return make


@pytest.mark.parametrize("separate,excluded", [(False, True), (True, True), (True, False)])
async def test_selected_payback_stays_a_movement(session, test_workspace, test_user, pair, separate, excluded):
    _, wallet = await pair(separate=separate, excluded=excluded)
    sheet = await get_month_sheet(session, test_workspace.id, test_user.id, MONTH, [wallet])
    assert (sheet.income.total, sheet.variable.total, sheet.outside) == (0, 0 if separate else 100, 100)
    assert sheet.balance == (100 if separate else 0)


async def test_unselected_excluded_anchor_stays_inactive(session, test_workspace, test_user, pair):
    origin, wallet = await pair(separate=True, excluded=False, anchor_excluded=True)
    for selection in (None, [wallet]):
        sheet = await get_month_sheet(session, test_workspace.id, test_user.id, MONTH, selection)
        assert (sheet.income.total, sheet.variable.total, sheet.outside) == (100, 0, 0)
    both = await get_month_sheet(session, test_workspace.id, test_user.id, MONTH, [wallet, origin])
    assert (both.income.total, both.variable.total, both.outside) == (0, 100, 100)


@pytest.mark.parametrize("status", ["posted", "pending"])
async def test_selected_list_keeps_reimbursement_annotation(session, test_workspace, test_user, pair, status):
    _, wallet = await pair(status=status)
    rows, _, _ = await get_transactions(
        session, test_workspace.id, test_user.id, account_id=wallet, user_pnl_only=True,
        txn_type="income", from_date=MONTH, to_date=MONTH.replace(day=31), primary_currency="BRL",
    )
    assert [row.reimbursed_part for row in rows] == [100]


async def test_selected_balance_comparison_stays_real(session, test_workspace, test_user, pair):
    _, wallet = await pair()
    history = await get_balance_history(
        session, test_workspace.id, test_user.id, MONTH.replace(month=6),
        account_ids=[wallet], comparison_months=[MONTH],
    )
    assert not history.netted
    assert history.comparison is not None
    assert [point.balance for point in history.comparison[2:4]] == [-100, 0]
