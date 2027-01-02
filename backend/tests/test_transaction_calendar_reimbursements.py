"""Reimbursements in the transaction calendar (ADR 0033).

A purchase of 200 paid back with an 80 Pix linked to it is 120 of spending
on the purchase's day and no income on the Pix's day, as on the dashboard.
Balances keep every row whole.
"""

import uuid
from datetime import date
from decimal import Decimal

import pytest

from app.core.app_clock import app_today
from app.models.account import Account
from app.models.category import Category
from app.models.transaction import Transaction
from app.schemas.reimbursement import ReimbursementAllocationInput
from app.services import reimbursement_service
from app.services.transaction_calendar_service import get_transaction_calendar


@pytest.fixture
async def scene(session, test_user, test_workspace):
    account = Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Checking", type="checking", balance=Decimal("0"), currency="BRL",
    )
    shopping = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Shopping", icon="x", color="#000000",
    )
    # A credit here is income (#2436); one in Shopping is money back.
    paybacks = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Paybacks", icon="x", color="#000000", is_income=True,
    )
    session.add_all([account, shopping, paybacks])
    await session.flush()

    async def tx(amount, type_, category, on, **extra):
        row = Transaction(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
            account_id=account.id, category_id=category.id, description=f"{type_} {amount}",
            amount=Decimal(amount), currency="BRL", date=on, type=type_, source="manual",
            **extra,
        )
        session.add(row)
        await session.flush()
        return row

    async def link(anchor, counterpart, amount):
        await reimbursement_service.replace_allocations(
            session, anchor,
            [ReimbursementAllocationInput(counterpart_id=counterpart.id, amount=Decimal(amount))],
        )
        await session.commit()

    return {"account": account, "shopping": shopping, "paybacks": paybacks, "tx": tx, "link": link}


def _day(calendar, on: date):
    return next(day for day in calendar.days if day.date == on)


@pytest.mark.asyncio
async def test_a_linked_pix_nets_the_purchase_day_and_is_not_income(
    session, test_user, test_workspace, scene
):
    purchase = await scene["tx"]("200", "debit", scene["shopping"], date(2026, 7, 10))
    pix = await scene["tx"]("80", "credit", scene["paybacks"], date(2026, 7, 12))
    await scene["link"](purchase, pix, "80")

    calendar = await get_transaction_calendar(
        session, test_workspace.id, test_user.id, month=date(2026, 7, 1)
    )

    bought, paid_back = _day(calendar, date(2026, 7, 10)), _day(calendar, date(2026, 7, 12))
    assert (bought.expense, bought.actual_expense, bought.has_expense) == (120.0, 120.0, True)
    assert (paid_back.income, paid_back.actual_income, paid_back.has_income) == (0.0, 0.0, False)
    # Both rows stay listed with their own amounts, and the balance moves by
    # the whole of each one.
    assert [item.amount_primary for item in bought.items] == [200.0]
    assert [item.amount_primary for item in paid_back.items] == [80.0]
    assert paid_back.ending_balance - bought.ending_balance == pytest.approx(80.0)


@pytest.mark.asyncio
async def test_the_bank_date_basis_nets_the_same_way(session, test_user, test_workspace, scene):
    purchase = await scene["tx"]("200", "debit", scene["shopping"], date(2026, 7, 10))
    pix = await scene["tx"]("80", "credit", scene["paybacks"], date(2026, 7, 12))
    await scene["link"](purchase, pix, "80")

    calendar = await get_transaction_calendar(
        session, test_workspace.id, test_user.id, month=date(2026, 7, 1), date_basis="bank",
    )

    assert _day(calendar, date(2026, 7, 10)).actual_expense == 120.0
    assert _day(calendar, date(2026, 7, 12)).actual_income == 0.0


@pytest.mark.asyncio
async def test_an_account_filter_keeps_linked_rows_whole_as_the_dashboard_does(
    session, test_user, test_workspace, scene
):
    # The dashboard and the reports skip netting under an account filter, so
    # the calendar does too and the two read the same month alike.
    today = app_today()
    purchase = await scene["tx"]("200", "debit", scene["shopping"], date(2026, 7, 10))
    pix = await scene["tx"]("80", "credit", scene["paybacks"], date(2026, 7, 12))
    await scene["link"](purchase, pix, "80")
    pending_buy = await scene["tx"]("50", "debit", scene["shopping"], today)
    pending_back = await scene["tx"]("20", "credit", scene["paybacks"], today, status="pending")
    await scene["link"](pending_buy, pending_back, "20")

    july = await get_transaction_calendar(
        session, test_workspace.id, test_user.id, month=date(2026, 7, 1),
        account_ids=[scene["account"].id],
    )
    now = await get_transaction_calendar(
        session, test_workspace.id, test_user.id, month=today.replace(day=1),
        account_ids=[scene["account"].id],
    )

    assert _day(july, date(2026, 7, 10)).actual_expense == 200.0
    assert _day(july, date(2026, 7, 12)).actual_income == 80.0
    day = _day(now, today)
    assert (day.actual_expense, day.projected_income) == (50.0, 20.0)


@pytest.mark.asyncio
async def test_the_bank_date_basis_nets_rows_reported_in_another_month(
    session, test_user, test_workspace, scene
):
    # Both rows are reported in August, but the bank calendar places them in
    # July, so July is where they net.
    purchase = await scene["tx"](
        "200", "debit", scene["shopping"], date(2026, 7, 10),
        reporting_date_override=date(2026, 8, 10),
    )
    pix = await scene["tx"](
        "80", "credit", scene["paybacks"], date(2026, 7, 12),
        reporting_date_override=date(2026, 8, 12),
    )
    await scene["link"](purchase, pix, "80")

    calendar = await get_transaction_calendar(
        session, test_workspace.id, test_user.id, month=date(2026, 7, 1), date_basis="bank",
    )

    assert _day(calendar, date(2026, 7, 10)).actual_expense == 120.0
    assert _day(calendar, date(2026, 7, 12)).actual_income == 0.0


@pytest.mark.asyncio
async def test_an_unlinked_payback_still_counts_as_income(
    session, test_user, test_workspace, scene
):
    await scene["tx"]("200", "debit", scene["shopping"], date(2026, 7, 10))
    await scene["tx"]("80", "credit", scene["paybacks"], date(2026, 7, 12))
    await session.commit()

    calendar = await get_transaction_calendar(
        session, test_workspace.id, test_user.id, month=date(2026, 7, 1)
    )

    assert _day(calendar, date(2026, 7, 10)).actual_expense == 200.0
    assert _day(calendar, date(2026, 7, 12)).actual_income == 80.0


@pytest.mark.asyncio
async def test_a_pending_payback_nets_the_purchase_and_projects_no_income(
    session, test_user, test_workspace, scene
):
    today = app_today()
    purchase = await scene["tx"]("50", "debit", scene["shopping"], today)
    pending = await scene["tx"]("20", "credit", scene["paybacks"], today, status="pending")
    await scene["link"](purchase, pending, "20")

    calendar = await get_transaction_calendar(
        session, test_workspace.id, test_user.id, month=today.replace(day=1)
    )

    day = _day(calendar, today)
    assert day.actual_expense == 30.0
    assert (day.projected_income, day.income) == (0.0, 0.0)


@pytest.mark.asyncio
async def test_a_linked_refund_in_the_spending_category_nets_once(
    session, test_user, test_workspace, scene
):
    # Money back on Shopping already takes off the expense on its own day
    # (#1177); the link moves it to the purchase's day instead of taking it
    # off a second time, as on the dashboard.
    purchase = await scene["tx"]("200", "debit", scene["shopping"], date(2026, 7, 10))
    refund = await scene["tx"]("80", "credit", scene["shopping"], date(2026, 7, 12))
    await scene["link"](purchase, refund, "80")

    calendar = await get_transaction_calendar(
        session, test_workspace.id, test_user.id, month=date(2026, 7, 1)
    )

    bought, refunded = _day(calendar, date(2026, 7, 10)), _day(calendar, date(2026, 7, 12))
    assert (bought.expense, bought.actual_expense) == (120.0, 120.0)
    assert (refunded.expense, refunded.income) == (0.0, 0.0)
    assert (refunded.has_expense, refunded.has_income) == (False, False)
    assert sum(day.expense for day in calendar.days) == pytest.approx(120.0)


@pytest.mark.asyncio
async def test_a_pending_refund_in_the_spending_category_nets_once(
    session, test_user, test_workspace, scene
):
    today = app_today()
    purchase = await scene["tx"]("50", "debit", scene["shopping"], today)
    pending = await scene["tx"]("20", "credit", scene["shopping"], today, status="pending")
    await scene["link"](purchase, pending, "20")

    calendar = await get_transaction_calendar(
        session, test_workspace.id, test_user.id, month=today.replace(day=1)
    )

    day = _day(calendar, today)
    assert (day.actual_expense, day.projected_expense, day.income) == (30.0, 0.0, 0.0)
    assert day.expense == pytest.approx(30.0)
