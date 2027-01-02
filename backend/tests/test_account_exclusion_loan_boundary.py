"""Closing an account preserves history; exclusion changes totals, not the ledger."""

from datetime import timedelta

from app.core.app_clock import app_today
from app.schemas.account import AccountCreate, AccountUpdate
from app.schemas.transaction import TransactionCreate, TransferCreate
from app.services import account_service, transaction_service
from app.services.report_service import _net_worth_at


async def _open(session, workspace_id, user_id, name, kind, balance, when):
    return await account_service.create_account(
        session, workspace_id, user_id,
        AccountCreate(name=name, type=kind, balance=balance, balance_date=when, currency="BRL"),
    )


async def test_closed_account_counts_in_history_but_excluded_mirror_is_still_searchable(
    session, test_workspace, test_user
):
    workspace_id, user_id = test_workspace.id, test_user.id
    today = app_today()
    when = today - timedelta(days=3)
    original = await _open(session, workspace_id, user_id, "Old checking", "checking", 500, when)
    mirror = await _open(session, workspace_id, user_id, "Mirror", "checking", 500, when)
    for account, amount in ((original, 37), (mirror, 51)):
        await transaction_service.create_transaction(
            session, workspace_id, user_id,
            TransactionCreate(
                account_id=account.id, description="Stationery", type="debit", amount=amount, date=when,
            ),
        )
    await account_service.close_account(session, original.id, workspace_id)
    await account_service.update_account(
        session, mirror.id, workspace_id, AccountUpdate(exclude_from_reports=True),
    )

    historical = await _net_worth_at(session, workspace_id, when, "BRL")
    current = await _net_worth_at(session, workspace_id, today, "BRL")
    assert historical.value == 500 - 37
    assert current.value == 0

    rows, total, summary = await transaction_service.get_transactions(
        session, workspace_id, user_id, search="Stationery", include_summary=True,
    )
    assert total == 2
    assert {(row.account_id, row.amount) for row in rows} == {(original.id, 37), (mirror.id, 51)}
    assert summary is not None
    assert summary["expense"] == 37
    assert summary["excluded"] == 51
    assert summary["net"] == -37


async def test_payment_from_included_checking_to_excluded_loan_mirror(
    session, test_workspace, test_user
):
    workspace_id, user_id = test_workspace.id, test_user.id
    today = app_today()
    opening = today - timedelta(days=3)
    checking = await _open(session, workspace_id, user_id, "Checking", "checking", 800, opening)
    loan = await _open(session, workspace_id, user_id, "Car loan", "loan", 1200, opening)
    mirror = await _open(session, workspace_id, user_id, "Car loan mirror", "loan", 1200, opening)

    both = await _net_worth_at(session, workspace_id, opening, "BRL")
    assert both.breakdowns["liabilities"] == 2 * 1200
    await account_service.update_account(
        session, mirror.id, workspace_id, AccountUpdate(exclude_from_reports=True),
    )
    before = await _net_worth_at(session, workspace_id, opening, "BRL")
    assert before.breakdowns["liabilities"] == 1200
    assert before.value == 800 - 1200

    # Only the mirror has received the payment. It must not pay down the other ledger.
    await transaction_service.create_transfer(
        session, workspace_id, user_id,
        TransferCreate(
            from_account_id=checking.id, to_account_id=mirror.id, amount=125,
            date=today, description="Car installment",
        ),
    )
    for account, balance in ((checking, 800 - 125), (loan, -1200), (mirror, -1200 + 125)):
        detail = await account_service.get_account_with_balances(session, account.id, workspace_id)
        assert detail is not None
        assert detail["current_balance"] == balance
        assert detail["exclude_from_reports"] is (account.id == mirror.id)

    after = await _net_worth_at(session, workspace_id, today, "BRL")
    assert after.breakdowns["accounts"] == 800 - 125
    assert after.breakdowns["liabilities"] == 1200
    assert after.value == 800 - 125 - 1200
    assert [item.key for item in after.composition if item.group == "liabilities"] == [str(loan.id)]

    rows, total, summary = await transaction_service.get_transactions(
        session, workspace_id, user_id, search="Car installment", include_summary=True,
    )
    assert total == 2
    assert {(row.account_id, row.type, row.amount) for row in rows} == {
        (checking.id, "debit", 125), (mirror.id, "credit", 125),
    }
    assert summary is not None
    assert summary["income"] == summary["expense"] == summary["net"] == 0
    assert summary["excluded"] == 2 * 125
