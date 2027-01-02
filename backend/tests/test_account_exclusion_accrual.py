"""Account participation in the accrual balance-history straddle (F1).

The public ``get_balance_history`` caller and the helper it reaches are both
exercised with real synthetic credit-card rows. A flagged card's charge must
not leak into the opening balance or the daily curve when the caller made no
explicit selection; an explicit selection restores it.
"""
from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from app.models.account import Account
from app.models.category import Category
from app.models.transaction import Transaction
from app.models.workspace import Workspace
from app.services import admin_service, dashboard_service
from app.services.credit_card_service import compute_effective_date

TODAY = date(2026, 11, 12)
NOVEMBER = date(2026, 11, 1)
FORWARD_PURCHASE = date(2026, 10, 20)


@pytest.fixture(autouse=True)
def frozen_today(monkeypatch):
    monkeypatch.setattr("app.services.dashboard_service.app_today", lambda: TODAY)


async def _set_accrual(session) -> None:
    await admin_service.set_app_setting(session, "credit_card_accounting_mode", "accrual")


async def _card(session, user, workspace, name: str, *, flagged: bool) -> Account:
    account = Account(
        id=uuid.uuid4(),
        user_id=user.id,
        workspace_id=workspace.id,
        name=name,
        type="credit_card",
        balance=Decimal("0.00"),
        currency="BRL",
        statement_close_day=4,
        payment_due_day=11,
        exclude_from_reports=flagged,
    )
    session.add(account)
    await session.flush()
    return account


async def _category(session, user, workspace) -> Category:
    category = Category(
        id=uuid.uuid4(),
        user_id=user.id,
        workspace_id=workspace.id,
        name="Accrual groceries",
        icon="shopping-cart",
        color="#DC2626",
    )
    session.add(category)
    await session.flush()
    return category


async def _charge(
    session,
    user,
    workspace,
    account: Account,
    category: Category,
    amount: str,
    *,
    tx_date: date,
    effective_date: date | None = None,
    reporting_date_override: date | None = None,
) -> Transaction:
    effective = effective_date or compute_effective_date(
        tx_date, account.statement_close_day, account.payment_due_day
    )
    transaction = Transaction(
        id=uuid.uuid4(),
        user_id=user.id,
        workspace_id=workspace.id,
        account_id=account.id,
        category_id=category.id,
        description=f"Accrual charge {amount}",
        amount=Decimal(amount),
        amount_primary=Decimal(amount),
        currency="BRL",
        date=tx_date,
        effective_date=effective,
        reporting_date_override=reporting_date_override,
        type="debit",
        source="manual",
        status="posted",
        created_at=datetime.now(timezone.utc),
    )
    session.add(transaction)
    await session.flush()
    return transaction


async def _two_cards(session, user, workspace):
    category = await _category(session, user, workspace)
    included = await _card(session, user, workspace, "Included accrual card", flagged=False)
    flagged = await _card(session, user, workspace, "Flagged accrual card", flagged=True)
    await _charge(session, user, workspace, included, category, "200.00", tx_date=FORWARD_PURCHASE)
    await _charge(session, user, workspace, flagged, category, "100.00", tx_date=FORWARD_PURCHASE)
    await session.commit()
    await _set_accrual(session)
    return included, flagged


async def test_implicit_flagged_straddle_absent_from_public_history_and_helper(
    session, test_user, test_workspace
):
    included, flagged = await _two_cards(session, test_user, test_workspace)

    history = await dashboard_service.get_balance_history(
        session, test_workspace.id, test_user.id, month=NOVEMBER
    )
    # Both charges belong to November in accrual mode; the included card's 200
    # is present, the flagged card's 100 is absent. Opening is zero because
    # neither charge belongs before November.
    assert history.opening_balance == pytest.approx(0.0)
    assert next(day.balance for day in history.current if day.day == 11) == pytest.approx(-200.0)

    adjustment = await dashboard_service._accrual_straddle_adjustment(
        session, test_workspace.id, date(2026, 10, 31)
    )
    assert adjustment == pytest.approx(200.0)


async def test_no_loan_and_irrelevant_loan_agree_for_implicit_flagged_straddle(
    session, test_user, test_workspace
):
    await _two_cards(session, test_user, test_workspace)

    without_loan = await dashboard_service.get_balance_history(
        session, test_workspace.id, test_user.id, month=NOVEMBER
    )
    session.add(Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Irrelevant loan", type="loan", balance=Decimal("0"), currency="BRL",
    ))
    await session.commit()
    with_loan = await dashboard_service.get_balance_history(
        session, test_workspace.id, test_user.id, month=NOVEMBER
    )

    assert [without_loan.opening_balance, with_loan.opening_balance] == pytest.approx([0.0, 0.0])
    assert [next(d.balance for d in without_loan.current if d.day == 11),
            next(d.balance for d in with_loan.current if d.day == 11)] == pytest.approx([-200.0, -200.0])


async def test_included_card_straddle_positive_control(
    session, test_user, test_workspace
):
    category = await _category(session, test_user, test_workspace)
    included = await _card(session, test_user, test_workspace, "Included positive card", flagged=False)
    await _charge(session, test_user, test_workspace, included, category, "200.00", tx_date=FORWARD_PURCHASE)
    await session.commit()
    await _set_accrual(session)

    history = await dashboard_service.get_balance_history(
        session, test_workspace.id, test_user.id, month=NOVEMBER
    )
    assert history.opening_balance == pytest.approx(0.0)
    assert next(day.balance for day in history.current if day.day == 11) == pytest.approx(-200.0)
    adjustment = await dashboard_service._accrual_straddle_adjustment(
        session, test_workspace.id, date(2026, 10, 31)
    )
    assert adjustment == pytest.approx(200.0)


async def test_explicit_flagged_selection_restores_the_straddle(
    session, test_user, test_workspace
):
    included, flagged = await _two_cards(session, test_user, test_workspace)

    history = await dashboard_service.get_balance_history(
        session, test_workspace.id, test_user.id, month=NOVEMBER,
        account_ids=[flagged.id],
    )
    assert history.opening_balance == pytest.approx(0.0)
    assert next(day.balance for day in history.current if day.day == 11) == pytest.approx(-100.0)

    adjustment = await dashboard_service._accrual_straddle_adjustment(
        session, test_workspace.id, date(2026, 10, 31), account_ids=[flagged.id]
    )
    assert adjustment == pytest.approx(100.0)


async def test_explicit_empty_and_foreign_selection_are_zero(
    session, test_user, test_workspace
):
    await _two_cards(session, test_user, test_workspace)
    foreign_workspace = Workspace(
        id=uuid.uuid4(), name="Foreign accrual workspace", kind="personal",
        default_currency="BRL", locale="pt-BR",
    )
    session.add(foreign_workspace)
    await session.flush()
    foreign = Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=foreign_workspace.id,
        name="Foreign card", type="credit_card", balance=Decimal("0"), currency="BRL",
    )
    session.add(foreign)
    await session.commit()

    empty = await dashboard_service.get_balance_history(
        session, test_workspace.id, test_user.id, month=NOVEMBER, account_ids=[]
    )
    foreign_history = await dashboard_service.get_balance_history(
        session, test_workspace.id, test_user.id, month=NOVEMBER, account_ids=[foreign.id]
    )
    assert empty.opening_balance == 0.0
    assert foreign_history.opening_balance == 0.0
    assert all(day.balance in (0.0, None) for day in empty.current)
    assert all(day.balance in (0.0, None) for day in foreign_history.current)


async def test_backward_straddle_flagged_charge_is_absent(
    session, test_user, test_workspace
):
    category = await _category(session, test_user, test_workspace)
    included = await _card(session, test_user, test_workspace, "Included backward card", flagged=False)
    flagged = await _card(session, test_user, test_workspace, "Flagged backward card", flagged=True)
    # The physical date is after the April report's March 31 cutoff, but the
    # reporting override puts the charge on 2026-03-30, inside that cutoff.
    await _charge(
        session, test_user, test_workspace, included, category, "80.00",
        tx_date=date(2026, 4, 2), effective_date=date(2026, 4, 2),
        reporting_date_override=date(2026, 3, 30),
    )
    await _charge(
        session, test_user, test_workspace, flagged, category, "40.00",
        tx_date=date(2026, 4, 2), effective_date=date(2026, 4, 2),
        reporting_date_override=date(2026, 3, 30),
    )
    await session.commit()
    await _set_accrual(session)

    history = await dashboard_service.get_balance_history(
        session, test_workspace.id, test_user.id, month=date(2026, 4, 1)
    )
    assert history.opening_balance == pytest.approx(-80.0)
    assert next(day.balance for day in history.current if day.day == 1) == pytest.approx(-80.0)
