"""The month behind the balance card's detailed view."""

import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
import pytest_asyncio

from app.models.account import Account
from app.models.category import Category
from app.models.credit_card_bill import CreditCardBill
from app.models.recurring_transaction import RecurringTransaction
from app.models.transaction import Transaction
from app.models.workspace import Workspace
from app.services.month_sheet_service import get_month_sheet

TODAY = date(2026, 11, 12)
OCTOBER = date(2026, 10, 1)
NOVEMBER = date(2026, 11, 1)
DECEMBER = date(2026, 12, 1)


@pytest.fixture(autouse=True)
def frozen_today(monkeypatch):
    monkeypatch.setattr("app.services.month_sheet_service.app_today", lambda: TODAY)
    monkeypatch.setattr("app.services.dashboard_service.app_today", lambda: TODAY)
    monkeypatch.setattr("app.services.card_bill_status_service.app_today", lambda: TODAY, raising=False)


@pytest.fixture
def add(session, test_user, test_workspace):
    """Save a row of any model with the owner filled in."""

    async def _add(model, **fields):
        row = model(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, **fields)
        session.add(row)
        await session.commit()
        return row

    return _add


@pytest.fixture
def tx(add):
    async def _tx(account, day, amount, kind="debit", **fields):
        fields.setdefault("description", "Row")
        fields.setdefault("status", "posted")
        fields.setdefault("source", "manual")
        fields.setdefault("is_paid", True)
        fields.setdefault("effective_date", day)
        return await add(
            Transaction, account_id=account.id, date=day, amount=Decimal(amount), type=kind,
            currency="BRL", created_at=datetime.now(timezone.utc), **fields,
        )

    return _tx


@pytest_asyncio.fixture
async def checking(add, tx):
    account = await add(Account, name="Checking", type="checking", balance=Decimal("0"), currency="BRL")
    await tx(account, date(2026, 9, 1), "500.00", "credit", source="opening_balance", description="Opening")
    return account


@pytest_asyncio.fixture
async def card(add):
    return await add(
        Account, name="Card", type="credit_card", balance=Decimal("0"), currency="BRL",
        statement_close_day=4, payment_due_day=11,
    )


@pytest.fixture
def rent(add, checking):
    async def _rent(**fields):
        return await add(RecurringTransaction, **{
            "account_id": checking.id, "description": "Rent", "amount": Decimal("300.00"),
            "currency": "BRL", "type": "debit", "frequency": "monthly", "day_of_month": 20,
            "start_date": date(2026, 11, 20), "next_occurrence": date(2026, 11, 20),
            "is_active": True, "created_at": datetime.now(timezone.utc), **fields,
        })

    return _rent


@pytest.fixture
def sheet(session, test_user, test_workspace):
    async def _sheet(month=NOVEMBER, account_ids=None):
        return await get_month_sheet(session, test_workspace.id, test_user.id, month, account_ids)

    return _sheet


async def test_rows_land_in_their_section_and_the_sheet_ends_on_the_balance(checking, tx, rent, sheet):
    bill = await rent()
    await tx(checking, date(2026, 11, 2), "1000.00", "credit", description="Salary")
    await tx(checking, date(2026, 11, 3), "40.00", description="Market")
    await tx(checking, date(2026, 11, 5), "60.00", description="Internet", recurring_transaction_id=bill.id)

    result = await sheet()

    assert [row.description for row in result.income.rows] == ["Salary"]
    assert [row.description for row in result.variable.rows] == ["Market"]
    # The paid one and the one still to happen, both named by the bill.
    assert [(row.amount, row.status) for row in result.fixed.rows] == [
        (Decimal("60.00"), "settled"), (Decimal("300.00"), "planned"),
    ]
    assert result.opening_balance == Decimal("500.00")
    assert result.balance == Decimal("1400.00")
    assert result.expected_balance == Decimal("1100.00")
    assert result.outside == 0


async def test_days_hold_each_days_closing_balance_and_end_on_the_balance(checking, tx, sheet):
    await tx(checking, date(2026, 11, 2), "1000.00", "credit")
    await tx(checking, date(2026, 11, 2), "100.00")
    await tx(checking, date(2026, 11, 5), "250.00")

    result = await sheet()

    assert [(day.date.day, day.balance) for day in result.days] == [
        (2, Decimal("1400.00")), (5, Decimal("1150.00")),
    ]
    assert result.days[-1].balance == result.balance


async def test_marking_a_posted_row_as_unpaid_never_moves_the_balance(checking, tx, sheet):
    await tx(checking, date(2026, 11, 3), "40.00", is_paid=False)

    result = await sheet()

    (row,) = result.variable.rows
    assert (row.status, row.remaining, row.can_settle) == ("waiting", 0, True)
    assert result.expected_balance == result.balance == Decimal("460.00")


async def test_a_pending_row_is_still_to_move(checking, tx, sheet):
    await tx(checking, date(2026, 11, 11), "40.00", status="pending")

    result = await sheet()

    (row,) = result.variable.rows
    assert (row.status, row.remaining, row.can_settle) == ("waiting", Decimal("40.00"), False)
    assert result.balance == Decimal("500.00")
    assert result.expected_balance == Decimal("460.00")


async def test_a_one_sided_transfer_is_told_apart_with_its_date(add, checking, tx, sheet):
    loan = await add(
        Category, name="Loan", icon="circle", color="#000000", treat_as_transfer=True,
    )
    await tx(checking, date(2026, 11, 5), "200.00", description="Loan payment", category_id=loan.id)

    result = await sheet()

    assert result.variable.rows == []
    (item,) = result.outside_items
    assert (item.name, item.category, item.date, item.amount) == (
        "Loan payment", "Loan", date(2026, 11, 5), Decimal("-200.00"),
    )
    assert result.outside == Decimal("-200.00")
    assert result.balance == Decimal("300.00")


async def test_an_ignored_row_is_the_part_nothing_names(checking, tx, sheet):
    await tx(checking, date(2026, 11, 5), "25.00", is_ignored=True)

    result = await sheet()

    assert result.variable.rows == []
    assert result.outside == result.balance - result.opening_balance - result.result
    assert sum(item.amount for item in result.outside_items) == result.outside
    assert all(item.name is None and item.date is None for item in result.outside_items)


async def test_a_card_counts_once_by_the_bill_due_and_not_by_its_purchases(add, checking, card, tx, sheet):
    bill = await add(
        CreditCardBill, account_id=card.id, external_id="nov", due_date=date(2026, 11, 25),
        total_amount=Decimal("90.00"), currency="BRL",
    )
    await tx(card, date(2026, 11, 1), "90.00", bill_id=bill.id, effective_date=date(2026, 11, 25))

    result = await sheet()

    (row,) = result.cards.rows
    assert (row.description, row.amount, row.date) == ("Card", Decimal("90.00"), date(2026, 11, 25))
    assert row.remaining == Decimal("90.00")
    assert result.variable.rows == []
    assert result.expected_balance == Decimal("410.00")


async def test_a_bill_without_a_published_one_adds_up_the_cards_rows(card, checking, tx, sheet):
    await tx(card, date(2026, 11, 8), "70.00", effective_date=date(2026, 12, 11))
    await tx(card, date(2026, 11, 9), "20.00", "credit", effective_date=date(2026, 12, 11), card_credit_kind="refund")

    result = await sheet(DECEMBER)

    (row,) = result.cards.rows
    assert (row.amount, row.date, row.status) == (Decimal("50.00"), date(2026, 12, 11), "open")


async def test_a_past_month_has_no_expectation(checking, tx, sheet):
    await tx(checking, date(2026, 10, 7), "80.00")

    result = await sheet(OCTOBER)

    assert result.balance == Decimal("420.00")
    assert result.expected_balance is None
    assert (await sheet(NOVEMBER)).opening_balance == result.balance


async def test_a_month_ahead_opens_with_what_the_one_before_should_leave(rent, sheet):
    await rent()

    november, december = await sheet(NOVEMBER), await sheet(DECEMBER)

    assert november.expected_balance == Decimal("200.00")
    assert december.opening_balance == Decimal("200.00")
    assert december.expected_balance == Decimal("-100.00")
    assert december.balance is None
    assert december.days == []


async def test_a_month_too_far_ahead_has_no_balance(checking, sheet):
    result = await sheet(date(2028, 6, 1))

    assert (result.opening_balance, result.balance, result.expected_balance) == (None, None, None)


async def test_only_the_chosen_accounts_count(add, checking, tx, sheet):
    savings = await add(Account, name="Savings", type="savings", balance=Decimal("0"), currency="BRL")
    await tx(savings, date(2026, 11, 2), "30.00", "credit", description="Interest")
    await tx(checking, date(2026, 11, 3), "40.00", description="Market")

    result = await sheet(account_ids=[savings.id])

    assert [row.description for row in result.income.rows] == ["Interest"]
    assert result.variable.rows == []
    assert result.balance == Decimal("30.00")
    assert [day.balance for day in result.days] == [Decimal("30.00")]


async def test_another_workspace_never_shows(session, test_user, checking, sheet):
    other = Workspace(id=uuid.uuid4(), name="Other", created_by_user_id=test_user.id)
    session.add(other)
    await session.flush()
    account = Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=other.id, name="Elsewhere",
        type="checking", balance=Decimal("0"), currency="BRL",
    )
    session.add(account)
    await session.flush()
    session.add(Transaction(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=other.id, account_id=account.id,
        description="Hidden", amount=Decimal("99.00"), date=date(2026, 11, 2), type="credit",
        source="manual", status="posted", currency="BRL", created_at=datetime.now(timezone.utc),
    ))
    await session.commit()

    result = await sheet()

    assert result.income.rows == []
    assert result.balance == Decimal("500.00")


async def test_route_returns_the_sheet(client, auth_headers, checking, tx):
    await tx(checking, date(2026, 11, 3), "40.00", description="Market")

    response = await client.get("/api/dashboard/month-sheet?month=2026-11-01", headers=auth_headers)

    assert response.status_code == 200
    body = response.json()
    assert body["today"] == "2026-11-12"
    assert body["balance"] == "460.00"
    assert body["variable"]["rows"][0]["description"] == "Market"


async def test_a_read_can_ask_for_the_other_accounting_mode(client, auth_headers, card, tx):
    """ADR 0090: a purchase of October billed in November moves with the mode
    of the read, and the instance's setting stays as it was."""
    await tx(card, date(2026, 10, 17), "90.00", description="Shoes", effective_date=date(2026, 11, 11))

    async def spent(mode):
        query = f"&accounting_mode={mode}" if mode else ""
        response = await client.get(f"/api/dashboard/summary?month=2026-11-01{query}", headers=auth_headers)
        assert response.status_code == 200
        return response.json()["monthly_expenses"]

    assert await spent("accrual") == 90.0
    assert await spent("cash") == 0.0
    assert await spent(None) == 0.0

    async def listed(mode):
        response = await client.get(
            "/api/transactions", headers=auth_headers,
            params={"from": "2026-11-01", "to": "2026-11-30", "accounting_mode": mode},
        )
        return [item["description"] for item in response.json()["items"]]

    assert await listed("accrual") == ["Shoes"]
    assert await listed("cash") == []


async def test_projections_follow_the_mode_of_the_read(client, auth_headers, rent, card):
    await rent(account_id=card.id, start_date=date(2026, 11, 20))

    async def projected(month, mode):
        response = await client.get(
            "/api/dashboard/projected-transactions", headers=auth_headers,
            params={"month": month, "accounting_mode": mode},
        )
        return [item["date"] for item in response.json()]

    assert await projected("2026-11-01", "cash") == ["2026-11-20"]
    assert await projected("2026-11-01", "accrual") == []
    assert await projected("2026-12-01", "accrual") == ["2026-11-20"]


@pytest.mark.parametrize("path", ["/api/dashboard/summary", "/api/dashboard/projected-transactions", "/api/transactions"])
async def test_an_unknown_mode_is_refused(client, auth_headers, path):
    response = await client.get(f"{path}?accounting_mode=other", headers=auth_headers)

    assert response.status_code == 422
