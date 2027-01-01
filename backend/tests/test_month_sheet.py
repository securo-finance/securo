"""The month behind the balance card's detailed view."""

import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
import pytest_asyncio

from app.models.account import Account
from app.models.bank_connection import BankConnection
from app.models.category import Category
from app.models.credit_card_bill import CreditCardBill
from app.models.fx_rate import FxRate
from app.models.recurring_transaction import RecurringTransaction
from app.models.reimbursement_allocation import ReimbursementAllocation
from app.models.transaction import Transaction
from app.models.transaction_category_line import TransactionCategoryLine
from app.models.workspace import Workspace
from app.services.month_sheet_service import _pays_a_card, get_month_sheet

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
            currency=fields.pop("currency", "BRL"), created_at=datetime.now(timezone.utc), **fields,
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
    assert result.balance == Decimal("500.00")
    assert result.outside_items == []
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


@pytest_asyncio.fixture
async def loan(add):
    return await add(Category, name="Loan", icon="circle", color="#000000", treat_as_transfer=True)


async def test_a_loan_payment_ahead_lowers_what_is_expected(checking, loan, tx, rent, sheet):
    """One already on the ledger, one a recurring rule will bring every month."""
    await tx(checking, date(2026, 11, 25), "200.00", description="Loan payment", category_id=loan.id)
    await rent(description="Savings plan", amount=Decimal("50.00"), category_id=loan.id)

    november, december = await sheet(NOVEMBER), await sheet(DECEMBER)

    assert november.variable.rows == november.fixed.rows == []
    assert [(item.name, item.date.day, item.amount) for item in november.outside_ahead] == [
        ("Savings plan", 20, Decimal("-50.00")), ("Loan payment", 25, Decimal("-200.00")),
    ]
    assert november.expected_balance == Decimal("250.00")
    assert (december.opening_balance, december.expected_balance) == (Decimal("250.00"), Decimal("200.00"))


async def test_a_split_row_ahead_moves_both_its_parts(session, test_workspace, add, checking, loan, tx, sheet):
    home = await add(Category, name="Home", icon="circle", color="#000000")
    row = await tx(checking, date(2026, 11, 25), "100.00", has_category_lines=True)
    for position, (category, amount) in enumerate(((home, "70.00"), (loan, "30.00"))):
        session.add(TransactionCategoryLine(
            workspace_id=test_workspace.id, transaction_id=row.id, category_id=category.id,
            amount=Decimal(amount), position=position,
        ))
    await session.commit()

    result = await sheet()

    assert [line.remaining for line in result.variable.rows] == [Decimal("70.00")]
    assert [item.amount for item in result.outside_ahead] == [Decimal("-30.00")]
    assert result.expected_balance == Decimal("400.00")


async def test_only_a_payment_of_a_waiting_bill_is_left_out(session, add, checking, card, loan, tx, sheet):
    """A card in the name is not enough, and neither is a payment with no bill."""
    card.display_name = "Visa Gold"
    await session.commit()
    await tx(checking, date(2026, 11, 25), "90.00", description="Visa Gold card payment", category_id=loan.id)
    assert (await sheet()).expected_balance == Decimal("410.00")

    await add(
        CreditCardBill, account_id=card.id, external_id="nov", due_date=date(2026, 11, 25),
        total_amount=Decimal("90.00"), currency="BRL",
    )
    await tx(checking, date(2026, 11, 26), "20.00", description="Card rewards investment", category_id=loan.id)

    result = await sheet()
    assert [item.name for item in result.outside_ahead] == ["Card rewards investment"]
    assert result.expected_balance == Decimal("390.00")


async def test_an_exchange_ahead_moves_only_its_difference(session, add, checking, tx, sheet):
    session.add(FxRate(
        id=uuid.uuid4(), base_currency="USD", quote_currency="BRL", rate=Decimal("5"),
        date=date(2026, 11, 1), source="test",
    ))
    dollars = await add(Account, name="Dollars", type="checking", balance=Decimal("0"), currency="USD")
    pair = uuid.uuid4()
    await tx(dollars, date(2026, 11, 25), "100.00", currency="USD", transfer_pair_id=pair, description="Exchange")
    await tx(checking, date(2026, 11, 25), "450.00", "credit", transfer_pair_id=pair)

    result = await sheet()

    assert [(item.name, item.amount) for item in result.outside_ahead] == [("Exchange", Decimal("-50.00"))]
    assert result.expected_balance == Decimal("450.00")


async def test_a_split_charge_converts_to_the_same_cents_as_the_whole(
    session, test_workspace, add, loan, tx, sheet
):
    session.add(FxRate(
        id=uuid.uuid4(), base_currency="USD", quote_currency="BRL", rate=Decimal("5.005"),
        date=date(2026, 11, 1), source="test",
    ))
    home = await add(Category, name="Home", icon="circle", color="#000000")
    account = await add(Account, name="Dollars", type="checking", balance=Decimal("0"), currency="USD")
    row = await tx(
        account, date(2026, 11, 25), "2.00", currency="USD", amount_primary=Decimal("10.01"),
        has_category_lines=True,
    )
    for position, category in enumerate((home, loan)):
        session.add(TransactionCategoryLine(
            workspace_id=test_workspace.id, transaction_id=row.id, category_id=category.id,
            amount=Decimal("1.00"), position=position,
        ))
    await session.commit()

    assert (await sheet(account_ids=[account.id])).expected_balance == Decimal("-10.01")


async def test_a_closed_account_has_nothing_ahead(add, loan, tx, rent, checking, sheet):
    closed = await add(
        Account, name="Old", type="checking", balance=Decimal("0"), currency="BRL", is_closed=True,
    )
    await rent(account_id=closed.id)
    await tx(closed, date(2026, 11, 25), "10.00")
    await tx(closed, date(2026, 11, 25), "20.00", category_id=loan.id)

    result = await sheet()

    assert result.fixed.rows == result.variable.rows == result.outside_ahead == []
    assert result.expected_balance == Decimal("500.00")


async def test_an_amount_under_a_cent_abroad_does_not_break_the_sheet(checking, tx, sheet):
    await tx(checking, date(2026, 11, 5), "0.00", currency="USD", amount_primary=Decimal("0.40"))

    assert [row.amount for row in (await sheet()).variable.rows] == [Decimal("0.40")]


async def test_a_late_recurring_purchase_stays_on_the_bill_still_open(card, rent, sheet):
    await rent(
        account_id=card.id, start_date=date(2026, 11, 8), next_occurrence=date(2026, 11, 8), day_of_month=8,
    )

    (row,) = (await sheet(DECEMBER)).cards.rows
    assert (row.amount, row.date) == (Decimal("300.00"), date(2026, 12, 11))


@pytest.mark.parametrize("month", ["0001-01-01", "9999-12-01"])
async def test_a_month_at_the_edge_of_the_calendar_is_refused(client, auth_headers, month):
    response = await client.get(f"/api/dashboard/month-sheet?month={month}", headers=auth_headers)
    assert response.status_code == 422


@pytest.mark.parametrize("paired", [True, False])
async def test_a_bill_payment_ahead_does_not_count_beside_its_bill(
    session, add, checking, card, loan, tx, sheet, paired
):
    card.display_name = "Visa Gold"
    await session.commit()
    await add(
        CreditCardBill, account_id=card.id, external_id="nov", due_date=date(2026, 11, 25),
        total_amount=Decimal("90.00"), currency="BRL",
    )
    pair = {"transfer_pair_id": uuid.uuid4()} if paired else {"category_id": loan.id}
    await tx(checking, date(2026, 11, 25), "90.00", description="Moved" if paired else "Pagamento fatura Visa Gold", **pair)
    if paired:
        await tx(card, date(2026, 11, 25), "90.00", "credit", **pair)

    result = await sheet()

    assert result.outside_ahead == []
    assert result.expected_balance == Decimal("410.00")


async def test_a_transfer_between_the_accounts_ahead_moves_nothing(add, checking, tx, sheet):
    savings = await add(Account, name="Savings", type="savings", balance=Decimal("0"), currency="BRL")
    pair = uuid.uuid4()
    await tx(checking, date(2026, 11, 25), "90.00", transfer_pair_id=pair)
    await tx(savings, date(2026, 11, 25), "90.00", "credit", transfer_pair_id=pair)

    both, one = await sheet(), await sheet(account_ids=[checking.id])

    assert (both.outside_ahead, both.expected_balance) == ([], Decimal("500.00"))
    assert one.expected_balance == Decimal("410.00")


async def test_a_pending_row_in_the_banks_balance_is_not_taken_twice(session, add, test_user, checking, tx, sheet):
    connection = await add(
        BankConnection, provider="test", external_id="c", institution_name="Bank", credentials={}, status="active",
    )
    account = await add(
        Account, name="Connected", type="checking", balance=Decimal("460.00"), currency="BRL",
        connection_id=connection.id,
    )
    await tx(account, date(2026, 11, 11), "40.00", status="pending", source="sync")
    await tx(account, date(2026, 11, 20), "10.00", status="pending", source="sync", description="Later")

    result = await sheet(account_ids=[account.id])

    assert [(row.description, row.remaining) for row in result.variable.rows] == [
        ("Row", Decimal("0")), ("Later", Decimal("10.00")),
    ]
    assert (result.balance, result.expected_balance) == (Decimal("460.00"), Decimal("450.00"))

    # A past month's balance is worked back without what is pending.
    held = await tx(account, date(2026, 10, 20), "5.00", status="pending", source="sync")
    october = await sheet(date(2026, 10, 1), account_ids=[account.id])
    assert [(row.transaction_id, row.remaining) for row in october.variable.rows] == [(held.id, Decimal("5.00"))]


async def test_the_forecast_takes_the_accounts_charge_and_not_a_typed_stamp(session, add, tx, sheet):
    session.add(FxRate(
        id=uuid.uuid4(), base_currency="USD", quote_currency="BRL", rate=Decimal("5"),
        date=date(2026, 11, 1), source="test",
    ))
    account = await add(Account, name="Dollars", type="checking", balance=Decimal("0"), currency="USD")
    await tx(account, date(2026, 9, 1), "500.00", "credit", source="opening_balance", currency="USD")
    await tx(
        account, date(2026, 11, 11), "100.00", status="pending", currency="USD", amount_primary=Decimal("450.00"),
    )

    result = await sheet()

    (row,) = result.variable.rows
    assert (row.amount, row.remaining) == (Decimal("450.00"), Decimal("500.00"))
    assert (result.balance, result.result, result.expected_balance) == (Decimal("2500.00"), 0, Decimal("2000.00"))


async def test_a_recurring_purchase_ahead_joins_the_bill_it_will_be_on(card, checking, rent, tx, sheet):
    await rent(account_id=card.id, description="Streaming")
    await tx(card, date(2026, 11, 8), "70.00", effective_date=date(2026, 12, 11))

    november, december = await sheet(NOVEMBER), await sheet(DECEMBER)

    assert november.cards.rows == november.fixed.rows == december.fixed.rows == []
    (row,) = december.cards.rows
    assert (row.amount, row.date, row.status) == (Decimal("370.00"), date(2026, 12, 11), "open")
    assert december.expected_balance == Decimal("130.00")
    assert (await sheet(date(2027, 1, 1))).opening_balance == Decimal("130.00")


async def test_a_payment_the_bank_has_not_confirmed_leaves_the_bill_to_pay(add, checking, card, tx, sheet):
    await add(
        CreditCardBill, account_id=card.id, external_id="nov", due_date=date(2026, 11, 25),
        total_amount=Decimal("100.00"), currency="BRL",
    )
    payment = await tx(
        card, date(2026, 11, 10), "100.00", "credit", status="pending", card_credit_kind="payment",
    )

    result = await sheet()

    (row,) = result.cards.rows
    assert (row.remaining, row.status) == (Decimal("100.00"), "waiting")
    assert result.expected_balance == Decimal("400.00")

    # Once the payer's side has posted, the money is out of the balance.
    payment.transfer_pair_id = uuid.uuid4()
    await tx(checking, date(2026, 11, 10), "100.00", transfer_pair_id=payment.transfer_pair_id)
    result = await sheet()
    assert result.cards.rows[0].remaining == 0
    assert result.expected_balance == result.balance == Decimal("400.00")


async def test_a_bill_without_a_rate_keeps_its_currency_and_stays_out_of_the_totals(add, checking, card, sheet):
    await add(
        CreditCardBill, account_id=card.id, external_id="nov", due_date=date(2026, 11, 25),
        total_amount=Decimal("100.00"), currency="CHF",
    )

    result = await sheet()

    (row,) = result.cards.rows
    assert (row.amount, row.unconverted_currency) == (Decimal("100.00"), "CHF")
    assert result.cards.total == 0
    assert result.expected_balance == Decimal("500.00")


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
    """ADR 0102: a purchase of October billed in November moves with the mode
    of the read, and the instance's setting stays as it was."""
    await tx(card, date(2026, 10, 17), "90.00", description="Shoes", effective_date=date(2026, 11, 11))

    async def spent(mode):
        query = f"&accounting_mode={mode}" if mode else ""
        response = await client.get(f"/api/dashboard/summary?month=2026-11-01{query}", headers=auth_headers)
        assert response.status_code == 200
        return response.json()["monthly_expenses"]

    assert await spent("accrual") == 90.0
    assert await spent(None) == 0.0
    assert await spent("cash") == 0.0
    assert await spent(None) == 0.0

    async def listed(mode):
        response = await client.get(
            "/api/transactions", headers=auth_headers,
            params={"from": "2026-11-01", "to": "2026-11-30", "accounting_mode": mode},
        )
        return [item["description"] for item in response.json()["items"]]

    assert await listed("accrual") == ["Shoes"]
    assert (await client.get("/api/dashboard/summary?month=2026-11-01", headers=auth_headers)).json()["monthly_expenses"] == 0.0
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
    plain = await client.get("/api/dashboard/projected-transactions?month=2026-11-01", headers=auth_headers)
    assert [item["date"] for item in plain.json()] == ["2026-11-20"]


@pytest.mark.parametrize("path", ["/api/dashboard/summary", "/api/dashboard/projected-transactions", "/api/transactions"])
async def test_an_unknown_mode_is_refused(client, auth_headers, path):
    response = await client.get(f"{path}?accounting_mode=other", headers=auth_headers)

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_money_back_comes_off_spending_not_income(sheet, add, tx, checking):
    """A credit in a category without `is_income` nets against spending (ADR 0086)."""
    shopping = await add(Category, name="Shopping", icon="tag", color="#000000", is_income=False)
    salary = await add(Category, name="Salary", icon="tag", color="#000000", is_income=True)
    await tx(checking, date(2026, 11, 2), "1000.00", "credit", category_id=salary.id)
    await tx(checking, date(2026, 11, 3), "200.00", category_id=shopping.id)
    await tx(checking, date(2026, 11, 4), "50.00", "credit", category_id=shopping.id)

    body = await sheet()

    assert body.income.total == Decimal("1000.00")
    assert body.variable.total == Decimal("150.00")
    assert body.result == Decimal("850.00")


@pytest.mark.parametrize("category, expected", [
    ("Card investments", False), ("Credit card", True), ("Cartão de crédito", True), ("Card payment", True),
])
def test_a_category_alone_pays_a_card_only_when_it_says_so(category, expected):
    assert _pays_a_card(category, "Transfer") is expected


async def test_an_account_closed_this_month_keeps_its_earlier_days(add, checking, tx, sheet):
    savings = await add(
        Account, name="Savings", type="savings", balance=Decimal("0"), currency="BRL",
        is_closed=True, closed_at=datetime(2026, 11, 5, 15, tzinfo=timezone.utc),
    )
    await tx(checking, date(2026, 11, 3), "100.00")
    await tx(savings, date(2026, 11, 3), "20.00", "credit")
    await tx(checking, date(2026, 11, 8), "10.00", "credit")

    result = await sheet()

    assert [(day.date.day, day.balance) for day in result.days] == [
        (3, Decimal("420.00")), (5, Decimal("400.00")), (8, Decimal("410.00")),
    ]


async def test_a_pending_charge_without_a_rate_of_its_own_is_still_expected(session, add, tx, sheet):
    session.add(FxRate(
        id=uuid.uuid4(), base_currency="USD", quote_currency="BRL", rate=Decimal("5"),
        date=date(2026, 11, 1), source="test",
    ))
    account = await add(Account, name="Dollars", type="checking", balance=Decimal("0"), currency="USD")
    await tx(account, date(2026, 9, 1), "500.00", "credit", source="opening_balance", currency="USD")
    await tx(account, date(2026, 11, 11), "100.00", status="pending", currency="USD", amount_primary=None)

    result = await sheet()

    (row,) = result.variable.rows
    assert row.unconverted_currency == "USD"
    assert result.expected_balance == Decimal("2000.00")


async def test_a_card_payment_ahead_counts_when_no_bill_is_due(checking, card, tx, sheet):
    pair = {"transfer_pair_id": uuid.uuid4()}
    await tx(checking, date(2026, 11, 25), "90.00", status="pending", **pair)
    await tx(card, date(2026, 11, 25), "90.00", "credit", status="pending", **pair)

    result = await sheet()

    assert result.cards.rows == []
    assert result.expected_balance == Decimal("410.00")


async def test_a_past_month_does_not_count_a_later_card_payment(add, checking, card, tx, sheet):
    await add(
        CreditCardBill, account_id=card.id, external_id="oct", due_date=date(2026, 10, 25),
        total_amount=Decimal("90.00"), currency="BRL",
    )
    await tx(card, date(2026, 11, 2), "90.00", "credit", description="Pagamento recebido")

    result = await sheet(OCTOBER)

    (bill,) = result.cards.rows
    assert (bill.settled_amount, bill.remaining) == (0, Decimal("90.00"))
    assert result.outside == 0


async def test_a_payment_to_one_card_is_not_hidden_by_the_bill_of_another(add, checking, card, tx, sheet):
    other = await add(
        Account, name="Other card", type="credit_card", balance=Decimal("0"), currency="BRL",
        statement_close_day=4, payment_due_day=11,
    )
    await add(
        CreditCardBill, account_id=card.id, external_id="nov", due_date=date(2026, 11, 25),
        total_amount=Decimal("90.00"), currency="BRL",
    )
    pair = {"transfer_pair_id": uuid.uuid4()}
    await tx(checking, date(2026, 11, 25), "100.00", status="pending", **pair)
    await tx(other, date(2026, 11, 25), "100.00", "credit", status="pending", **pair)

    result = await sheet()

    assert result.expected_balance == Decimal("310.00")


async def test_the_day_of_the_last_movement_keeps_its_own_balance(add, checking, tx, sheet):
    connection = await add(
        BankConnection, provider="test", external_id="c", institution_name="Bank", credentials={}, status="active",
    )
    account = await add(
        Account, name="Connected", type="checking", balance=Decimal("360.00"), currency="BRL",
        connection_id=connection.id,
    )
    await tx(account, date(2026, 11, 3), "100.00", source="sync")
    await tx(account, date(2026, 11, 11), "40.00", status="pending", source="sync")

    result = await sheet(account_ids=[account.id])

    assert [(day.date.day, day.balance) for day in result.days] == [
        (3, Decimal("400.00")), (11, Decimal("400.00")), (12, Decimal("360.00")),
    ]


async def test_a_debit_still_pending_from_last_month_stays_in_the_forecast(checking, tx, sheet):
    """Nothing moved on the first of the month: a debit pending since October
    is still to leave, outside November's spending."""
    await tx(checking, date(2026, 10, 30), "100.00", status="pending", is_paid=False, description="Late debit")

    november = await sheet()
    december = await sheet(DECEMBER)

    assert november.balance == Decimal("500.00")
    assert november.variable.total == Decimal("0")
    assert [(item.name, item.amount) for item in november.outside_ahead] == [("Late debit", Decimal("-100.00"))]
    assert november.expected_balance == Decimal("400.00")
    assert december.opening_balance == Decimal("400.00")


async def test_paying_more_than_a_bill_takes_the_rest_off_the_next_one(card, checking, add, tx, sheet):
    """150 paid on a 100 bill: the next bill, still built from its rows, owes 50."""
    await add(CreditCardBill, account_id=card.id, due_date=date(2026, 11, 11),
              total_amount=Decimal("100.00"), currency="BRL", external_id="bill-nov")
    await tx(card, date(2026, 11, 8), "150.00", "credit", description="Payment",
             card_credit_kind="payment", effective_date=date(2026, 12, 11))
    await tx(card, date(2026, 11, 10), "100.00", description="Purchase", effective_date=date(2026, 12, 11))

    december = await sheet(DECEMBER)

    assert [(row.amount, row.settled_amount, row.remaining) for row in december.cards.rows] == [
        (Decimal("100.00"), Decimal("50.00"), Decimal("50.00")),
    ]


@pytest_asyncio.fixture
async def waiting_bill(add, card):
    """November's card bill, closed and still unpaid: 100 to pay."""
    return await add(CreditCardBill, account_id=card.id, due_date=date(2026, 11, 11),
                     total_amount=Decimal("100.00"), currency="BRL", external_id="bill-nov")


async def test_a_card_payment_above_its_bill_keeps_the_excess_in_the_forecast(
    checking, card, waiting_bill, tx, sheet,
):
    pair = uuid.uuid4()
    await tx(checking, date(2026, 11, 25), "300.00", description="To the card",
             transfer_pair_id=pair, is_paid=False)
    await tx(card, date(2026, 11, 25), "300.00", "credit", description="Payment",
             transfer_pair_id=pair, card_credit_kind="payment", is_paid=False)

    november = await sheet()

    assert [row.remaining for row in november.cards.rows] == [Decimal("100.00")]
    assert [item.amount for item in november.outside_ahead] == [Decimal("-200.00")]
    assert november.expected_balance == Decimal("200.00")


@pytest.mark.parametrize(("text", "left"), [
    ("Pagamento fatura", Decimal("-300.00")),
    ("Pagamento fatura Visa Gold", Decimal("-200.00")),
])
async def test_a_card_payment_named_only_by_its_text_counts_unless_it_names_the_card(
    session, checking, card, waiting_bill, add, tx, sheet, text, left,
):
    """A payment whose card is unknown leaves whole; one that names the card
    whose bill is on the sheet counts only beyond that bill."""
    card.display_name = "Visa Gold"
    await session.commit()
    paying = await add(Category, name="Card payment", icon="credit-card", color="#000000",
                       treat_as_transfer=True)
    await tx(checking, date(2026, 11, 25), "300.00", description=text,
             category_id=paying.id, is_paid=False)

    november = await sheet()

    assert [item.amount for item in november.outside_ahead] == [left]
    assert november.expected_balance == Decimal("400.00") + left


async def test_a_recurring_debit_without_a_rate_moves_the_forecast_as_the_balance_reads(
    add, tx, sheet,
):
    """The balance reads a USD account without a rate one way; a USD bill
    still to happen on it is read the same way, so posting it changes nothing."""
    wallet = await add(Account, name="Dollars", type="checking", balance=Decimal("0"), currency="USD")
    await tx(wallet, date(2026, 9, 1), "500.00", "credit", source="opening_balance",
             description="Opening", currency="USD")
    await add(RecurringTransaction, account_id=wallet.id, description="Hosting",
              amount=Decimal("100.00"), currency="USD", type="debit", frequency="monthly",
              day_of_month=20, start_date=date(2026, 11, 20), next_occurrence=date(2026, 11, 20),
              is_active=True, created_at=datetime.now(timezone.utc))

    november = await sheet()

    (hosting,) = november.fixed.rows
    assert hosting.unconverted_currency == "USD"
    assert november.expected_balance == november.balance - hosting.remaining
    assert hosting.remaining > 0


async def test_a_foreign_bill_without_a_rate_reserves_what_the_account_will_count(add, checking, sheet):
    """A USD bill on a BRL account with no rate: once posted, the balance counts
    nothing for it, so the forecast reserves nothing either."""
    await add(RecurringTransaction, account_id=checking.id, description="Hosting",
              amount=Decimal("100.00"), currency="USD", type="debit", frequency="monthly",
              day_of_month=20, start_date=date(2026, 11, 20), next_occurrence=date(2026, 11, 20),
              is_active=True, created_at=datetime.now(timezone.utc))

    november = await sheet()

    (hosting,) = november.fixed.rows
    assert (hosting.unconverted_currency, hosting.remaining) == ("USD", Decimal("0.00"))
    assert november.expected_balance == november.balance


async def test_credit_left_by_an_earlier_bill_reaches_a_later_one(card, checking, add, tx, sheet):
    """150 paid on November's 100, December's published 20 paid with that
    credit: January, built from its rows, still has 30 of it."""
    await add(CreditCardBill, account_id=card.id, due_date=date(2026, 11, 11),
              total_amount=Decimal("100.00"), currency="BRL", external_id="bill-nov")
    await add(CreditCardBill, account_id=card.id, due_date=date(2026, 12, 11),
              total_amount=Decimal("20.00"), currency="BRL", external_id="bill-dec")
    await tx(card, date(2026, 11, 8), "150.00", "credit", description="Payment",
             card_credit_kind="payment", effective_date=date(2026, 12, 11))
    await tx(card, date(2026, 12, 10), "100.00", description="Purchase", effective_date=date(2027, 1, 11))

    january = await sheet(date(2027, 1, 1))

    assert [(row.amount, row.settled_amount, row.remaining) for row in january.cards.rows] == [
        (Decimal("100.00"), Decimal("30.00"), Decimal("70.00")),
    ]


async def test_credit_a_bill_was_published_net_of_is_not_carried_again(card, checking, add, tx, sheet):
    """December's 70 of purchases published as 20, net of November's 50 of
    credit: nothing is left for January."""
    await add(CreditCardBill, account_id=card.id, due_date=date(2026, 11, 11),
              total_amount=Decimal("100.00"), currency="BRL", external_id="bill-nov")
    await add(CreditCardBill, account_id=card.id, due_date=date(2026, 12, 11),
              total_amount=Decimal("20.00"), currency="BRL", external_id="bill-dec")
    await tx(card, date(2026, 11, 8), "150.00", "credit", description="Payment",
             card_credit_kind="payment", effective_date=date(2026, 12, 11))
    await tx(card, date(2026, 11, 20), "70.00", description="December purchase", effective_date=date(2026, 12, 11))
    await tx(card, date(2026, 12, 10), "100.00", description="Purchase", effective_date=date(2027, 1, 11))

    january = await sheet(date(2027, 1, 1))

    assert [(row.amount, row.remaining) for row in january.cards.rows] == [(Decimal("100.00"), Decimal("100.00"))]


async def test_a_zero_bill_takes_only_the_credit_its_purchases_used(card, checking, add, tx, sheet):
    """November's 50 of credit, December's 20 of purchases published as 0: 30
    of the credit is left for January's 100."""
    await add(CreditCardBill, account_id=card.id, due_date=date(2026, 11, 11),
              total_amount=Decimal("100.00"), currency="BRL", external_id="bill-nov")
    await add(CreditCardBill, account_id=card.id, due_date=date(2026, 12, 11),
              total_amount=Decimal("0.00"), currency="BRL", external_id="bill-dec")
    await tx(card, date(2026, 11, 8), "150.00", "credit", description="Payment",
             card_credit_kind="payment", effective_date=date(2026, 12, 11))
    await tx(card, date(2026, 11, 20), "20.00", description="December purchase", effective_date=date(2026, 12, 11))
    await tx(card, date(2026, 12, 10), "100.00", description="Purchase", effective_date=date(2027, 1, 11))

    january = await sheet(date(2027, 1, 1))

    assert [(row.amount, row.remaining) for row in january.cards.rows] == [(Decimal("100.00"), Decimal("70.00"))]


async def test_a_bill_published_above_zero_net_of_the_credit_used_all_of_it(card, checking, add, tx, sheet):
    """November paid 200 on 100. December's purchases here add up to 80, but
    the bank published 5 net of the 100 of credit: some of its purchases never
    reached these rows, and the 5 is what is still owed after all of the
    credit. None of it is left for January."""
    await add(CreditCardBill, account_id=card.id, due_date=date(2026, 11, 11),
              total_amount=Decimal("100.00"), currency="BRL", external_id="bill-nov")
    await add(CreditCardBill, account_id=card.id, due_date=date(2026, 12, 11),
              total_amount=Decimal("5.00"), currency="BRL", external_id="bill-dec")
    await tx(card, date(2026, 11, 8), "200.00", "credit", description="Payment",
             card_credit_kind="payment", effective_date=date(2026, 12, 11))
    await tx(card, date(2026, 11, 20), "80.00", description="December purchase", effective_date=date(2026, 12, 11))
    await tx(card, date(2026, 12, 10), "50.00", description="Purchase", effective_date=date(2027, 1, 11))

    january = await sheet(date(2027, 1, 1))

    assert [(row.amount, row.remaining) for row in january.cards.rows] == [(Decimal("50.00"), Decimal("50.00"))]


async def test_a_payment_two_bills_list_under_two_ids_is_no_credit(card, checking, add, tx, sheet):
    """The bank lists November's payment on November's bill and again on
    December's, under another id. It paid November once: December still owes
    all of its 100."""
    await add(CreditCardBill, account_id=card.id, due_date=date(2026, 11, 11),
              total_amount=Decimal("100.00"), currency="BRL", external_id="bill-nov",
              payments=[{"external_id": "p-1", "amount": "100.00", "date": "2026-11-08", "currency": "BRL"}])
    await add(CreditCardBill, account_id=card.id, due_date=date(2026, 12, 11),
              total_amount=Decimal("100.00"), currency="BRL", external_id="bill-dec",
              payments=[{"external_id": "p-2", "amount": "100.00", "date": "2026-11-08", "currency": "BRL"}])
    await tx(card, date(2026, 11, 8), "100.00", "credit", description="Payment",
             card_credit_kind="payment", effective_date=date(2026, 12, 11))

    december = await sheet(DECEMBER)

    assert [(row.amount, row.settled_amount, row.remaining) for row in december.cards.rows] == [
        (Decimal("100.00"), Decimal("0.00"), Decimal("100.00")),
    ]


async def test_a_bill_paid_to_zero_before_it_closed_shows_what_its_purchases_took(card, checking, add, tx, sheet):
    """October paid 100 on 100, then 100 more before November closed: the
    bank published November as 0. November's sheet shows the 60 its
    purchases took, as paid, not the whole 100, and the 40 left goes to
    December."""
    await add(CreditCardBill, account_id=card.id, due_date=date(2026, 10, 11),
              total_amount=Decimal("100.00"), currency="BRL", external_id="bill-oct",
              payments=[{"external_id": "p-1", "amount": "100.00", "date": "2026-10-08", "currency": "BRL"},
                        {"external_id": "p-2", "amount": "100.00", "date": "2026-11-02", "currency": "BRL"}])
    await add(CreditCardBill, account_id=card.id, due_date=date(2026, 11, 11),
              total_amount=Decimal("0.00"), currency="BRL", external_id="bill-nov")
    await tx(card, date(2026, 10, 8), "100.00", "credit", description="Payment",
             card_credit_kind="payment", effective_date=date(2026, 11, 11))
    await tx(card, date(2026, 11, 2), "100.00", "credit", description="Payment",
             card_credit_kind="payment", effective_date=date(2026, 11, 11))
    await tx(card, date(2026, 10, 20), "60.00", description="November purchase", effective_date=date(2026, 11, 11))
    await tx(card, date(2026, 11, 20), "70.00", description="December purchase", effective_date=date(2026, 12, 11))

    november, december = await sheet(), await sheet(DECEMBER)

    assert [(row.amount, row.settled_amount, row.status) for row in november.cards.rows] == [
        (Decimal("60.00"), Decimal("60.00"), "settled"),
    ]
    assert [(row.amount, row.remaining) for row in december.cards.rows] == [(Decimal("70.00"), Decimal("30.00"))]


async def test_credit_is_used_once_across_the_bills_not_published_yet(card, checking, add, tx, sheet):
    """October's 50 of credit pays November's 30 of purchases, and the 20 left
    goes to December's 30: each month built from rows takes what is left."""
    await add(CreditCardBill, account_id=card.id, due_date=date(2026, 10, 11),
              total_amount=Decimal("100.00"), currency="BRL", external_id="bill-oct")
    await tx(card, date(2026, 10, 8), "150.00", "credit", description="Payment",
             card_credit_kind="payment", effective_date=date(2026, 11, 11))
    await tx(card, date(2026, 10, 20), "30.00", description="November purchase", effective_date=date(2026, 11, 11))
    await tx(card, date(2026, 11, 20), "30.00", description="December purchase", effective_date=date(2026, 12, 11))
    await tx(card, date(2026, 12, 20), "30.00", description="January purchase", effective_date=date(2027, 1, 11))

    december, january = await sheet(DECEMBER), await sheet(date(2027, 1, 1))

    assert [(row.amount, row.remaining) for row in december.cards.rows] == [(Decimal("30.00"), Decimal("10.00"))]
    assert [(row.amount, row.remaining) for row in january.cards.rows] == [(Decimal("30.00"), Decimal("30.00"))]


async def test_a_payment_names_a_card_by_either_of_its_names(session, checking, card, waiting_bill, add, tx, sheet):
    card.name, card.display_name = "Mastercard Black", "Travel"
    await session.commit()
    paying = await add(Category, name="Card payment", icon="credit-card", color="#000000",
                       treat_as_transfer=True)
    await tx(checking, date(2026, 11, 25), "100.00", description="Travel card payment",
             category_id=paying.id, is_paid=False)

    november = await sheet()

    assert november.outside_ahead == []
    assert november.expected_balance == Decimal("400.00")


async def test_planned_purchases_use_the_credit_once(card, rent, add, tx, sheet):
    """October paid 150 on 100. A 30 subscription on the card is planned for
    December's and January's bills: December takes 30 of the 50, January the
    20 left."""
    await add(CreditCardBill, account_id=card.id, due_date=date(2026, 10, 11),
              total_amount=Decimal("100.00"), currency="BRL", external_id="bill-oct")
    await tx(card, date(2026, 10, 8), "150.00", "credit", description="Payment",
             card_credit_kind="payment", effective_date=date(2026, 11, 11))
    await rent(account_id=card.id, description="Subscription", amount=Decimal("30.00"))

    december, january = await sheet(DECEMBER), await sheet(date(2027, 1, 1))

    assert [(row.amount, row.remaining) for row in december.cards.rows] == [(Decimal("30.00"), Decimal("0.00"))]
    assert [(row.amount, row.remaining) for row in january.cards.rows] == [(Decimal("30.00"), Decimal("10.00"))]


async def test_credit_from_a_bill_long_past_still_reaches_the_next_one(card, add, tx, sheet):
    """July's bill paid 150 on 100; nothing was published until November's
    100, which takes the 50."""
    await add(CreditCardBill, account_id=card.id, due_date=date(2026, 7, 11),
              total_amount=Decimal("100.00"), currency="BRL", external_id="bill-jul")
    await add(CreditCardBill, account_id=card.id, due_date=date(2026, 11, 11),
              total_amount=Decimal("100.00"), currency="BRL", external_id="bill-nov")
    await tx(card, date(2026, 7, 8), "150.00", "credit", description="Payment",
             card_credit_kind="payment", effective_date=date(2026, 8, 11))
    await tx(card, date(2026, 10, 20), "100.00", description="Purchase", effective_date=date(2026, 11, 11))

    november = await sheet()

    assert [(row.amount, row.settled_amount) for row in november.cards.rows] == [
        (Decimal("100.00"), Decimal("50.00")),
    ]


async def test_a_month_with_no_bill_published_spends_the_credit_before_the_next_bill(card, add, tx, sheet):
    """July paid 150 on 100; August's 50 of purchases had no bill published and
    took the 50, so November's 100 has nothing left of it."""
    await add(CreditCardBill, account_id=card.id, due_date=date(2026, 7, 11),
              total_amount=Decimal("100.00"), currency="BRL", external_id="bill-jul")
    await add(CreditCardBill, account_id=card.id, due_date=date(2026, 11, 11),
              total_amount=Decimal("100.00"), currency="BRL", external_id="bill-nov")
    await tx(card, date(2026, 7, 8), "150.00", "credit", description="Payment",
             card_credit_kind="payment", effective_date=date(2026, 8, 11))
    await tx(card, date(2026, 7, 20), "50.00", description="August purchase", effective_date=date(2026, 8, 11))
    await tx(card, date(2026, 10, 20), "100.00", description="Purchase", effective_date=date(2026, 11, 11))

    november = await sheet()

    assert [(row.amount, row.settled_amount) for row in november.cards.rows] == [(Decimal("100.00"), Decimal("0"))]


async def test_credit_is_not_walked_past_the_furthest_balance(card, add, tx, sheet, monkeypatch):
    """A month past the furthest balance does not walk every month up to it to
    find what is left of an old credit: none is counted there."""
    from app.services import month_sheet_service

    await add(CreditCardBill, account_id=card.id, due_date=date(2026, 10, 11),
              total_amount=Decimal("100.00"), currency="BRL", external_id="bill-oct")
    await tx(card, date(2026, 10, 8), "150.00", "credit", description="Payment",
             card_credit_kind="payment", effective_date=date(2026, 11, 11))
    await tx(card, date(2029, 12, 20), "30.00", description="Far purchase", effective_date=date(2030, 1, 11))
    walked = []
    real = month_sheet_service._bill_from_rows

    async def counting(session, card, start, end):
        walked.append(start)
        return await real(session, card, start, end)

    monkeypatch.setattr(month_sheet_service, "_bill_from_rows", counting)

    far = await sheet(date(2030, 1, 1))

    assert [(row.amount, row.remaining) for row in far.cards.rows] == [(Decimal("30.00"), Decimal("30.00"))]
    assert len(walked) < 20


def _set_today(monkeypatch, today: date) -> None:
    for service in ("month_sheet_service", "dashboard_service", "card_bill_status_service"):
        monkeypatch.setattr(f"app.services.{service}.app_today", lambda: today)


async def _pay_card(tx, checking, card, day, amount):
    pair = {"transfer_pair_id": uuid.uuid4()}
    await tx(checking, day, amount, description="Card payment", **pair)
    await tx(card, day, amount, "credit", description="Payment", card_credit_kind="payment", **pair)


@pytest.mark.parametrize("paid, remaining, expected, status", [
    (None, "300.00", "200.00", "waiting"),
    ("100.00", "200.00", "200.00", "partial"),
    ("300.00", "0.00", "200.00", "settled"),
])
async def test_a_bill_without_a_published_one_stays_unpaid_past_its_due_date(
    checking, card, tx, sheet, monkeypatch, paid, remaining, expected, status
):
    """Due on the 11th: the day after, it still owes what its payments did not cover."""
    await tx(card, date(2026, 10, 20), "300.00", effective_date=date(2026, 11, 11))
    if paid:
        await _pay_card(tx, checking, card, date(2026, 11, 9), paid)

    for today in (date(2026, 11, 11), date(2026, 11, 12)):
        _set_today(monkeypatch, today)
        result = await sheet()
        (row,) = result.cards.rows
        assert (row.amount, row.remaining, row.status) == (Decimal("300.00"), Decimal(remaining), status)
        assert result.expected_balance == Decimal(expected)


async def test_an_unpaid_older_bill_takes_the_payment_first(checking, card, tx, sheet):
    await tx(card, date(2026, 9, 20), "100.00", effective_date=date(2026, 10, 11))
    await tx(card, date(2026, 10, 20), "300.00", effective_date=date(2026, 11, 11))
    await _pay_card(tx, checking, card, date(2026, 11, 9), "150.00")

    (row,) = (await sheet()).cards.rows

    assert (row.settled_amount, row.remaining) == (Decimal("50.00"), Decimal("250.00"))


@pytest.mark.parametrize("synced", [False, True])
async def test_a_bill_paid_before_it_closes_is_not_counted_twice(
    add, checking, tx, sheet, monkeypatch, synced
):
    """300 bought on the 5th, paid on the 10th, closing on the 20th."""
    connection = await add(
        BankConnection, provider="test", external_id="c", institution_name="Bank", credentials={}, status="active",
    )
    card = await add(
        Account, name="Card", type="credit_card", balance=Decimal("0"), currency="BRL",
        statement_close_day=20, payment_due_day=28, connection_id=connection.id if synced else None,
    )
    await tx(card, date(2026, 11, 5), "300.00", effective_date=date(2026, 11, 28))
    await _pay_card(tx, checking, card, date(2026, 11, 10), "300.00")

    for today in (date(2026, 11, 12), date(2026, 11, 21), date(2026, 11, 29)):
        _set_today(monkeypatch, today)
        result = await sheet()
        (row,) = result.cards.rows
        assert (row.amount, row.settled_amount, row.remaining, row.status) == (
            Decimal("300.00"), Decimal("300.00"), 0, "settled",
        )
        assert result.expected_balance == Decimal("200.00")


async def test_rows_only_credit_is_used_once_by_the_purchases_planned(checking, card, rent, tx, sheet):
    """150 paid on 100: December's planned 30 takes part of the 50 left, January the rest."""
    await tx(card, date(2026, 10, 20), "100.00", effective_date=date(2026, 11, 11))
    await _pay_card(tx, checking, card, date(2026, 11, 9), "150.00")
    await rent(account_id=card.id, description="Subscription", amount=Decimal("30.00"))

    december, january = await sheet(DECEMBER), await sheet(date(2027, 1, 1))

    assert [(row.amount, row.remaining) for row in december.cards.rows] == [(Decimal("30.00"), 0)]
    assert [(row.amount, row.remaining) for row in january.cards.rows] == [(Decimal("30.00"), Decimal("10.00"))]


@pytest.fixture
def shared_line(add):
    """Two cards on one credit line, with their bills due in the month if given."""
    async def _line(*totals):
        cards = []
        for name, total in zip(("First", "Second"), totals or (None, None)):
            card = await add(
                Account, name=name, type="credit_card", balance=Decimal("0"), currency="BRL",
                statement_close_day=4, payment_due_day=20, shared_balance_group="line",
            )
            if total:
                await add(CreditCardBill, account_id=card.id, due_date=date(2026, 11, 20),
                          total_amount=Decimal(total), currency="BRL", external_id=f"nov-{name}")
            cards.append(card)
        return cards
    return _line


@pytest.mark.parametrize("payer", [0, 1])
async def test_one_payment_settles_every_card_of_a_shared_line(session, checking, shared_line, tx, sheet, payer):
    from app.services.card_bill_status_service import get_shared_line_bills

    cards = await shared_line("200.00", "100.00")
    await _pay_card(tx, checking, cards[payer], date(2026, 11, 10), "300.00")

    result = await sheet()

    assert await get_shared_line_bills(session, cards) == {"line": 0}
    assert sorted((row.amount, row.remaining, row.status) for row in result.cards.rows) == [
        (Decimal("100.00"), 0, "settled"), (Decimal("200.00"), 0, "settled"),
    ]
    assert result.expected_balance == Decimal("200.00")


async def test_a_shared_line_paid_in_part_still_owes_the_rest(checking, shared_line, tx, sheet):
    first, second = await shared_line("200.00", "100.00")
    await _pay_card(tx, checking, first, date(2026, 11, 10), "250.00")

    everything = await sheet()
    only_second = await sheet(account_ids=[checking.id, second.id])

    assert everything.expected_balance == Decimal("200.00")
    # The payment is on a card left out, and pays this one all the same.
    assert [(row.description, row.remaining) for row in only_second.cards.rows] == [("Second", Decimal("50.00"))]


async def test_what_a_shared_line_used_is_not_ahead_of_the_next_bill(checking, shared_line, tx, sheet):
    first, _ = await shared_line("200.00", "100.00")
    await _pay_card(tx, checking, first, date(2026, 11, 10), "300.00")
    await tx(first, date(2026, 11, 11), "80.00", effective_date=date(2026, 12, 20))

    (row,) = (await sheet(DECEMBER)).cards.rows

    assert (row.amount, row.remaining) == (Decimal("80.00"), Decimal("80.00"))


async def test_a_pending_payment_of_a_shared_line_moves_the_forecast_once(checking, shared_line, tx, sheet):
    first, _ = await shared_line("200.00", "100.00")
    pair = {"transfer_pair_id": uuid.uuid4()}
    await tx(checking, date(2026, 11, 18), "300.00", status="pending", **pair)
    await tx(first, date(2026, 11, 18), "300.00", "credit", status="pending", **pair)

    assert (await sheet()).expected_balance == Decimal("200.00")


async def test_a_shared_line_without_published_bills_is_settled_together(checking, shared_line, tx, sheet):
    first, second = await shared_line()
    for month, due in ((9, date(2026, 10, 20)), (10, date(2026, 11, 20))):
        await tx(first, date(2026, month, 20), "50.00", effective_date=due)
        await tx(second, date(2026, month, 20), "30.00", effective_date=due)
    await _pay_card(tx, checking, first, date(2026, 10, 10), "80.00")
    await _pay_card(tx, checking, first, date(2026, 11, 10), "60.00")

    result = await sheet()

    assert sum(row.remaining for row in result.cards.rows) == Decimal("20.00")
    assert result.expected_balance == Decimal("340.00")


async def test_a_closed_card_keeps_its_own_bill(add, checking, shared_line, sheet, session):
    first, second = await shared_line("200.00", "100.00")
    second.is_closed = True
    await session.commit()

    assert {row.description for row in (await sheet()).cards.rows} == {"First", "Second"}


@pytest_asyncio.fixture
async def late_card(add):
    """Closes on the 20th, due on the 28th."""
    return await add(
        Account, name="Card", type="credit_card", balance=Decimal("0"), currency="BRL",
        statement_close_day=20, payment_due_day=28,
    )


def _adds_up(result) -> bool:
    """Opening balance, result and other movements end on the closing balance,
    with every one of those movements named."""
    named = sum(item.amount for item in result.outside_items)
    return (
        result.opening_balance + result.result + result.outside == result.balance
        and named == result.outside
        and all(item.name for item in result.outside_items)
    )


@pytest.mark.parametrize("published", [False, True])
@pytest.mark.parametrize(("paid", "left"), [(None, "300.00"), ("100.00", "200.00")])
async def test_an_unpaid_bill_is_carried_into_the_current_month_only(
    add, checking, late_card, tx, sheet, monkeypatch, published, paid, left
):
    if published:
        await add(CreditCardBill, account_id=late_card.id, external_id="nov", due_date=date(2026, 11, 28),
                  total_amount=Decimal("300.00"), currency="BRL")
    await tx(late_card, date(2026, 11, 5), "300.00", effective_date=date(2026, 11, 28))
    if paid:
        await _pay_card(tx, checking, late_card, date(2026, 11, 25), paid)
    _set_today(monkeypatch, date(2026, 12, 1))

    december, january = await sheet(DECEMBER), await sheet(date(2027, 1, 1))

    assert [(item.name, item.date, item.amount) for item in december.outside_ahead] == [
        ("Card", date(2026, 11, 28), -Decimal(left)),
    ]
    assert december.expected_balance == Decimal("200.00")
    assert january.outside_ahead == []
    assert january.opening_balance == Decimal("200.00")


async def test_a_bill_paid_late_is_listed_in_the_month_it_was_paid(
    checking, late_card, tx, sheet, monkeypatch
):
    await tx(late_card, date(2026, 11, 5), "300.00", effective_date=date(2026, 11, 28))
    await _pay_card(tx, checking, late_card, date(2026, 12, 2), "300.00")
    _set_today(monkeypatch, date(2026, 12, 3))

    november, december = await sheet(), await sheet(DECEMBER)

    assert [(row.amount, row.remaining) for row in november.cards.rows] == [
        (Decimal("300.00"), Decimal("300.00")),
    ]
    assert [(item.name, item.date, item.amount) for item in december.outside_items] == [
        ("Card payment", date(2026, 12, 2), Decimal("-300.00")),
    ]
    assert december.outside_ahead == []
    assert december.expected_balance == Decimal("200.00")
    assert _adds_up(november) and _adds_up(december)


async def test_an_older_debt_of_a_shared_line_is_paid_before_the_months_bills(
    checking, shared_line, tx, sheet
):
    """100 due on each card in October and November; October's 200 paid on the first."""
    cards = await shared_line()
    for card in cards:
        for month, due in ((9, date(2026, 10, 20)), (10, date(2026, 11, 20))):
            await tx(card, date(2026, month, 20), "100.00", effective_date=due)
    await _pay_card(tx, checking, cards[0], date(2026, 10, 10), "200.00")

    result = await sheet()

    assert sum(row.remaining for row in result.cards.rows) == Decimal("200.00")
    assert result.expected_balance == Decimal("100.00")


@pytest.mark.parametrize("synced", [False, True])
async def test_paying_before_the_close_every_month_owes_nothing(add, checking, tx, sheet, monkeypatch, synced):
    """100 bought on the 5th and paid on the 10th of three months, closing on the 20th."""
    connection = await add(
        BankConnection, provider="test", external_id="c", institution_name="Bank", credentials={}, status="active",
    )
    card = await add(
        Account, name="Card", type="credit_card", balance=Decimal("0"), currency="BRL",
        statement_close_day=20, payment_due_day=28, connection_id=connection.id if synced else None,
    )
    for month in (9, 10, 11):
        await tx(card, date(2026, month, 5), "100.00", effective_date=date(2026, month, 28))
        await _pay_card(tx, checking, card, date(2026, month, 10), "100.00")

    for today in (date(2026, 11, 12), date(2026, 11, 21), date(2026, 11, 29)):
        _set_today(monkeypatch, today)
        result = await sheet()
        (row,) = result.cards.rows
        assert (row.amount, row.remaining, row.status) == (Decimal("100.00"), 0, "settled")
        assert result.outside_ahead == []
        assert result.expected_balance == Decimal("200.00")


@pytest.mark.parametrize("published", [False, True])
@pytest.mark.parametrize("paid", ["1000.00", "400.00"])
async def test_a_bill_paid_the_month_before_it_is_due_moves_no_money_then(
    add, checking, tx, sheet, monkeypatch, published, paid
):
    """Due on December 3rd and paid, whole or in part, on November 28th."""
    card = await add(
        Account, name="Card", type="credit_card", balance=Decimal("0"), currency="BRL",
        statement_close_day=26, payment_due_day=3,
    )
    await tx(checking, date(2026, 9, 2), "4500.00", "credit", source="opening_balance")
    if published:
        await add(CreditCardBill, account_id=card.id, external_id="dec", due_date=date(2026, 12, 3),
                  total_amount=Decimal("1000.00"), currency="BRL")
    await tx(card, date(2026, 11, 5), "1000.00", effective_date=date(2026, 12, 3))
    await _pay_card(tx, checking, card, date(2026, 11, 28), paid)
    _set_today(monkeypatch, date(2026, 11, 29))
    ahead = await sheet(DECEMBER)
    assert ahead.opening_balance + ahead.result == ahead.expected_balance == Decimal("4000.00")
    assert ahead.cards.total == Decimal("1000.00") - Decimal(paid)
    _set_today(monkeypatch, date(2026, 12, 2))

    november, december = await sheet(), await sheet(DECEMBER)

    assert [(item.name, item.date, item.amount) for item in november.outside_items] == [
        ("Card payment", date(2026, 11, 28), -Decimal(paid)),
    ]
    (row,) = december.cards.rows
    assert (row.amount, row.settled_amount, row.paid_outside_month) == (
        Decimal("1000.00"), Decimal(paid), Decimal(paid),
    )
    assert december.cards.total == Decimal("1000.00") - Decimal(paid)
    assert (december.result, december.outside, december.outside_items) == (0, 0, [])
    assert december.expected_balance == Decimal("4000.00")
    assert _adds_up(november) and _adds_up(december)


async def test_a_transfer_to_an_investment_account_is_named(add, checking, tx, sheet):
    broker = await add(Account, name="Broker", type="investment", balance=Decimal("0"), currency="BRL")
    savings = await add(Account, name="Savings", type="savings", balance=Decimal("0"), currency="BRL")
    for target, amount, name in ((broker, "200.00", "Invest"), (savings, "50.00", "Save")):
        pair = {"transfer_pair_id": uuid.uuid4(), "description": name}
        await tx(checking, date(2026, 11, 5), amount, **pair)
        await tx(target, date(2026, 11, 5), amount, "credit", **pair)

    result = await sheet()

    # Between two cash accounts nothing leaves the sheet.
    assert [(item.name, item.amount) for item in result.outside_items] == [("Invest", Decimal("-200.00"))]
    assert _adds_up(result)


async def test_a_shared_line_does_not_use_twice_the_credit_a_bill_was_published_net_of(
    checking, shared_line, add, tx, sheet
):
    """150 paid on the first card's 100. Its next 70 of purchases are published
    as 20, net of the 50: none of it is left for the second card."""
    first, second = await shared_line()
    for card, due, total in ((first, date(2026, 10, 20), "100.00"), (first, date(2026, 11, 20), "20.00"),
                             (second, date(2026, 11, 20), "100.00")):
        await add(CreditCardBill, account_id=card.id, external_id=f"{card.name}-{due}", due_date=due,
                  total_amount=Decimal(total), currency="BRL")
    await _pay_card(tx, checking, first, date(2026, 10, 10), "150.00")
    await tx(first, date(2026, 10, 20), "70.00", effective_date=date(2026, 11, 20))

    result = await sheet()

    assert sorted((row.amount, row.remaining) for row in result.cards.rows) == [
        (Decimal("70.00"), Decimal("20.00")), (Decimal("100.00"), Decimal("100.00")),
    ]


async def test_a_payment_of_a_bill_without_a_rate_is_listed_whole(add, checking, tx, sheet):
    card = await add(Account, name="Card", type="credit_card", balance=Decimal("0"), currency="USD")
    await add(CreditCardBill, account_id=card.id, external_id="nov", due_date=date(2026, 11, 11),
              total_amount=Decimal("100.00"), currency="USD")
    pair = {"transfer_pair_id": uuid.uuid4(), "description": "Card payment"}
    await tx(checking, date(2026, 11, 9), "500.00", **pair)
    await tx(card, date(2026, 11, 9), "100.00", "credit", currency="USD", card_credit_kind="payment", **pair)

    result = await sheet()

    assert [(item.name, item.amount) for item in result.outside_items] == [("Card payment", Decimal("-500.00"))]


async def _connection(add) -> uuid.UUID:
    return (await add(
        BankConnection, provider="test", external_id=str(uuid.uuid4()), institution_name="Bank",
        credentials={}, status="active",
    )).id


@pytest.mark.parametrize("paired", [True, False])
@pytest.mark.parametrize("synced", [False, True])
async def test_a_payment_dated_ahead_clears_no_older_debt_yet(
    add, checking, tx, sheet, monkeypatch, synced, paired
):
    """October's 300 is unpaid on the 22nd, and its payment is dated the 25th."""
    card = await add(
        Account, name="Card", type="credit_card", balance=Decimal("0"), currency="BRL",
        statement_close_day=20, payment_due_day=28, connection_id=await _connection(add) if synced else None,
    )
    await tx(card, date(2026, 10, 5), "300.00", effective_date=date(2026, 10, 28))
    await tx(card, date(2026, 11, 5), "100.00", effective_date=date(2026, 11, 28))
    ahead = date(2026, 11, 25)
    pair = {"transfer_pair_id": uuid.uuid4()} if paired else {}
    # Made after the close, it is filed with the next bill.
    await tx(
        card, ahead, "300.00", "credit", description="Payment", card_credit_kind="payment",
        effective_date=date(2026, 12, 28), **pair,
    )
    if paired:
        await tx(checking, ahead, "300.00", description="Card payment", **pair)
    _set_today(monkeypatch, date(2026, 11, 22))

    assert (await sheet()).expected_balance == Decimal("100.00")


@pytest.mark.parametrize("synced", [False, True])
@pytest.mark.parametrize(("debited", "credited", "filed"), [
    # Already out of the checking account; the card dates its side later.
    (date(2026, 11, 20), date(2026, 11, 23), date(2026, 12, 28)),
    # Filed by hand with the bill it pays.
    (date(2026, 11, 25), date(2026, 11, 25), date(2026, 10, 28)),
    # Paid only next month, which opens with the debt already out.
    (date(2026, 12, 2), date(2026, 12, 2), date(2026, 12, 28)),
])
async def test_the_payment_of_an_older_bill_leaves_the_accounts_once(
    add, checking, tx, sheet, monkeypatch, synced, debited, credited, filed
):
    """October's 300 and November's 100, read on November 22."""
    card = await add(
        Account, name="Card", type="credit_card", balance=Decimal("0"), currency="BRL",
        statement_close_day=20, payment_due_day=28, connection_id=await _connection(add) if synced else None,
    )
    await tx(card, date(2026, 10, 5), "300.00", effective_date=date(2026, 10, 28))
    await tx(card, date(2026, 11, 5), "100.00", effective_date=date(2026, 11, 28))
    pair = {"transfer_pair_id": uuid.uuid4()}
    await tx(checking, debited, "300.00", description="Card payment", **pair)
    await tx(
        card, credited, "300.00", "credit", description="Payment", card_credit_kind="payment",
        effective_date=filed, **pair,
    )
    _set_today(monkeypatch, date(2026, 11, 22))

    assert (await sheet()).expected_balance == Decimal("100.00")
    assert (await sheet(DECEMBER)).expected_balance == Decimal("100.00")


async def _november_card(add, name="Card", **fields):
    return await add(
        Account, name=name, type="credit_card", balance=Decimal("0"), currency="BRL",
        statement_close_day=20, payment_due_day=28, **fields,
    )


async def test_a_published_bill_is_paid_the_day_its_debit_posted(add, checking, tx, sheet, monkeypatch):
    """The card dates its side after today."""
    card = await _november_card(add)
    await add(
        CreditCardBill, account_id=card.id, external_id="b", due_date=date(2026, 11, 28),
        total_amount=Decimal("300.00"), currency="BRL",
    )
    pair = {"transfer_pair_id": uuid.uuid4()}
    await tx(checking, date(2026, 11, 21), "300.00", description="Card payment", **pair)
    await tx(
        card, date(2026, 11, 23), "300.00", "credit", description="Payment", card_credit_kind="payment", **pair,
    )
    _set_today(monkeypatch, date(2026, 11, 22))

    assert (await sheet()).expected_balance == Decimal("200.00")


@pytest.mark.parametrize(("day", "due", "november", "december"), [
    (date(2026, 11, 25), date(2026, 12, 28), "600.00", "400.00"),
    (date(2026, 12, 22), date(2027, 1, 28), "400.00", "600.00"),
])
async def test_money_taken_from_a_card_with_a_bill_still_comes_in(
    add, checking, tx, sheet, monkeypatch, day, due, november, december
):
    card = await _november_card(add)
    await tx(card, date(2026, 11, 5), "100.00", effective_date=date(2026, 11, 28))
    pair = {"transfer_pair_id": uuid.uuid4()}
    await tx(card, day, "200.00", description="Withdrawal", effective_date=due, **pair)
    await tx(checking, day, "200.00", "credit", description="From card", **pair)
    _set_today(monkeypatch, date(2026, 11, 22))

    assert (await sheet()).expected_balance == Decimal(november)
    assert (await sheet(DECEMBER)).expected_balance == Decimal(december)


async def test_a_payment_ahead_on_a_line_card_left_out_pays_the_chosen_one(
    add, checking, tx, sheet, monkeypatch
):
    first = await _november_card(add, "First", shared_balance_group="line")
    second = await _november_card(add, "Second", shared_balance_group="line")
    await tx(second, date(2026, 11, 5), "100.00", effective_date=date(2026, 11, 28))
    await _pay_card(tx, checking, first, date(2026, 11, 25), "100.00")
    _set_today(monkeypatch, date(2026, 11, 22))

    assert (await sheet(account_ids=[checking.id, second.id])).expected_balance == Decimal("400.00")


async def test_a_synced_shared_line_paid_before_the_close_owes_nothing(add, checking, tx, sheet, monkeypatch):
    """Two cards buy 100 each on the 5th; 200 is paid on the first on the 10th."""
    connection = await _connection(add)
    cards = [
        await add(Account, name=name, type="credit_card", balance=Decimal("0"), currency="BRL",
                  statement_close_day=20, payment_due_day=28, shared_balance_group="line",
                  connection_id=connection)
        for name in ("First", "Second")
    ]
    for month in (9, 10, 11):
        for card in cards:
            await tx(card, date(2026, month, 5), "100.00", effective_date=date(2026, month, 28))
        await _pay_card(tx, checking, cards[0], date(2026, month, 10), "200.00")

    _set_today(monkeypatch, date(2026, 11, 29))
    november = await sheet()
    _set_today(monkeypatch, date(2026, 12, 2))
    december = await sheet(DECEMBER)

    assert [row.remaining for row in november.cards.rows] == [0, 0]
    assert december.outside_ahead == []


@pytest.mark.parametrize("synced", [False, True])
async def test_unpaid_bills_of_two_months_stay_carried_by_the_newest_due_date(
    add, checking, tx, sheet, monkeypatch, synced
):
    card = await add(
        Account, name="Card", type="credit_card", balance=Decimal("0"), currency="BRL",
        statement_close_day=20, payment_due_day=28,
        connection_id=await _connection(add) if synced else None,
    )
    for month in (10, 11):
        await tx(card, date(2026, month, 5), "100.00", effective_date=date(2026, month, 28))
    _set_today(monkeypatch, date(2027, 1, 2))

    january = await sheet(date(2027, 1, 1))

    assert [(item.date, item.amount) for item in january.outside_ahead] == [
        (date(2026, 11, 28), Decimal("-200.00")),
    ]


@pytest.mark.parametrize("published", [False, True])
async def test_a_bill_unpaid_longer_than_the_account_page_shows_is_not_carried(
    add, checking, tx, sheet, published
):
    """Due in June, seen in November, on a synced card."""
    card = await add(
        Account, name="Card", type="credit_card", balance=Decimal("0"), currency="BRL",
        statement_close_day=20, payment_due_day=28, connection_id=await _connection(add),
    )
    if published:
        await add(CreditCardBill, account_id=card.id, external_id="jun", due_date=date(2026, 6, 28),
                  total_amount=Decimal("100.00"), currency="BRL")
    await tx(card, date(2026, 6, 5), "100.00", effective_date=date(2026, 6, 28))

    assert (await sheet()).outside_ahead == []


@pytest.mark.parametrize("published", [False, True])
async def test_a_closed_card_carries_no_old_debt(add, checking, late_card, tx, sheet, session, published):
    if published:
        await add(CreditCardBill, account_id=late_card.id, external_id="oct", due_date=date(2026, 10, 28),
                  total_amount=Decimal("100.00"), currency="BRL")
    await tx(late_card, date(2026, 10, 5), "100.00", effective_date=date(2026, 10, 28))
    late_card.is_closed = True
    await session.commit()

    assert (await sheet()).outside_ahead == []


async def test_a_bill_published_net_of_part_of_the_credit_still_owes_its_total(
    checking, late_card, add, tx, sheet, monkeypatch
):
    """October paid 200 on 100. November's 80 of purchases are published as 5."""
    for due, total in ((date(2026, 10, 28), "100.00"), (date(2026, 11, 28), "5.00")):
        await add(CreditCardBill, account_id=late_card.id, external_id=str(due), due_date=due,
                  total_amount=Decimal(total), currency="BRL")
    await tx(late_card, date(2026, 10, 5), "100.00", effective_date=date(2026, 10, 28))
    await tx(late_card, date(2026, 10, 25), "80.00", effective_date=date(2026, 11, 28))
    await _pay_card(tx, checking, late_card, date(2026, 10, 26), "200.00")
    _set_today(monkeypatch, date(2026, 11, 22))

    result = await sheet()

    assert [(row.amount, row.remaining) for row in result.cards.rows] == [(Decimal("80.00"), Decimal("5.00"))]
    assert result.expected_balance == Decimal("295.00")


@pytest.mark.parametrize("due", [date(2026, 10, 28), date(2026, 11, 28)])
async def test_a_pending_payment_the_banks_balance_holds_is_not_taken_again(add, late_card, tx, sheet, due):
    """Both sides of the payment are pending, on a bill due in the month or carried into it."""
    bank = await add(Account, name="Bank", type="checking", balance=Decimal("900.00"), currency="BRL",
                     connection_id=await _connection(add))
    await add(CreditCardBill, account_id=late_card.id, external_id="bill", due_date=due,
              total_amount=Decimal("100.00"), currency="BRL")
    pair = {"transfer_pair_id": uuid.uuid4(), "status": "pending", "source": "sync"}
    await tx(bank, date(2026, 11, 10), "100.00", **pair)
    await tx(late_card, date(2026, 11, 10), "100.00", "credit", card_credit_kind="payment", **pair)

    result = await sheet(account_ids=[bank.id, late_card.id])

    assert result.expected_balance == result.balance == Decimal("900.00")
    assert result.opening_balance + result.result + result.outside == result.balance


async def test_a_payment_on_a_card_with_published_bills_covers_the_rows_of_its_line(
    add, checking, tx, sheet, monkeypatch
):
    """100 a month on each of two synced cards, both paid through the one that
    publishes its bills, before the close."""
    connection = await _connection(add)
    billed, rows_only = [
        await add(Account, name=name, type="credit_card", balance=Decimal("0"), currency="BRL",
                  statement_close_day=20, payment_due_day=28, shared_balance_group="line",
                  connection_id=connection)
        for name in ("Billed", "Rows")
    ]
    for month in (8, 9, 10, 11):
        for card in (billed, rows_only):
            await tx(card, date(2026, month, 5), "100.00", effective_date=date(2026, month, 28))
        await add(CreditCardBill, account_id=billed.id, external_id=str(month), due_date=date(2026, month, 28),
                  total_amount=Decimal("100.00"), currency="BRL")
        await _pay_card(tx, checking, billed, date(2026, month, 10), "200.00")

    _set_today(monkeypatch, date(2026, 11, 29))
    november = await sheet()
    _set_today(monkeypatch, date(2026, 12, 2))
    december = await sheet(DECEMBER)

    assert [row.remaining for row in november.cards.rows] == [0, 0]
    assert december.outside_ahead == []


async def test_a_payment_of_the_month_on_a_synced_card_is_the_months(add, checking, tx, sheet, monkeypatch):
    """What was paid before the month is read apart, and does not stand for it."""
    card = await add(Account, name="Card", type="credit_card", balance=Decimal("0"), currency="BRL",
                     statement_close_day=20, payment_due_day=28, connection_id=await _connection(add))
    for month in (9, 10, 11):
        await tx(card, date(2026, month, 5), "100.00", effective_date=date(2026, month, 28))
        await _pay_card(tx, checking, card, date(2026, month, 10), "100.00")
    _set_today(monkeypatch, date(2026, 11, 29))

    result = await sheet()

    (row,) = result.cards.rows
    assert (row.paid_outside_month, result.result) == (0, Decimal("-100.00"))


async def test_a_debt_from_before_the_history_takes_payments_for_a_cycle(add, checking, tx, sheet, monkeypatch):
    """Paid a week after a synced history starts, the 900 is the bill before it."""
    card = await add(Account, name="Card", type="credit_card", balance=Decimal("0"), currency="BRL",
                     statement_close_day=20, payment_due_day=28, connection_id=await _connection(add))
    await tx(card, date(2026, 10, 20), "900.00", source="opening_balance", effective_date=date(2026, 11, 28))
    await tx(card, date(2026, 10, 23), "200.00", effective_date=date(2026, 11, 28))
    await _pay_card(tx, checking, card, date(2026, 10, 27), "900.00")
    await tx(card, date(2026, 11, 5), "100.00", effective_date=date(2026, 11, 28))
    _set_today(monkeypatch, date(2026, 12, 2))

    result = await sheet(DECEMBER)

    assert [item.amount for item in result.outside_ahead] == [Decimal("-300.00")]


@pytest.mark.parametrize("payer", [0, 1])
async def test_what_a_line_paid_goes_to_the_payers_own_bill_first(checking, shared_line, tx, sheet, payer):
    cards = await shared_line()
    for one in cards:
        await tx(one, date(2026, 10, 20), "100.00", effective_date=date(2026, 11, 20))
    await _pay_card(tx, checking, cards[payer], date(2026, 11, 10), "100.00")

    result = await sheet()

    assert {row.account_id: row.remaining for row in result.cards.rows} == {
        cards[payer].id: 0, cards[1 - payer].id: Decimal("100.00"),
    }


@pytest.mark.parametrize(("own", "outside"), [(None, "300.00"), ("100.00", "200.00")])
async def test_a_bill_paid_from_an_account_not_here_moves_nothing(add, checking, card, tx, sheet, own, outside):
    """The card shows it whole as paid; these accounts paid ``own`` of it."""
    await add(CreditCardBill, account_id=card.id, external_id="nov", due_date=date(2026, 11, 11),
              total_amount=Decimal("300.00"), currency="BRL")
    await tx(card, date(2026, 11, 9), outside, "credit", card_credit_kind="payment")
    if own:
        await _pay_card(tx, checking, card, date(2026, 11, 10), own)

    result = await sheet()

    (row,) = result.cards.rows
    left = Decimal(own or 0)
    assert (row.settled_amount, row.paid_outside_month) == (Decimal("300.00"), Decimal(outside))
    assert (result.cards.total, result.result) == (left, -left)
    assert (result.outside, result.outside_items) == (0, [])


async def test_paying_two_bills_ahead_names_the_payment_of_the_next_one(add, checking, tx, sheet, monkeypatch):
    card = await add(Account, name="Card", type="credit_card", balance=Decimal("0"), currency="BRL",
                     statement_close_day=26, payment_due_day=3)
    await tx(card, date(2026, 11, 5), "100.00", effective_date=date(2026, 12, 3))
    await tx(card, date(2026, 12, 5), "40.00", effective_date=date(2027, 1, 3))
    await _pay_card(tx, checking, card, date(2026, 11, 28), "100.00")
    await _pay_card(tx, checking, card, date(2026, 12, 28), "40.00")
    _set_today(monkeypatch, date(2026, 12, 30))

    december = await sheet(DECEMBER)

    (row,) = december.cards.rows
    assert (row.amount, row.paid_outside_month) == (Decimal("100.00"), Decimal("100.00"))
    assert [(item.date, item.amount) for item in december.outside_items] == [
        (date(2026, 12, 28), Decimal("-40.00")),
    ]


async def test_a_bill_with_no_word_on_its_payment_takes_the_months(add, checking, card, tx, sheet):
    """The card publishes bills, but not November's: its payment is this month's."""
    await add(CreditCardBill, account_id=card.id, external_id="sep", due_date=date(2026, 9, 11),
              total_amount=Decimal("10.00"), currency="BRL")
    await tx(card, date(2026, 10, 5), "300.00", effective_date=date(2026, 11, 11))
    await _pay_card(tx, checking, card, date(2026, 11, 10), "300.00")

    result = await sheet()

    (row,) = result.cards.rows
    assert (row.settled_amount, row.paid_outside_month) == (Decimal("300.00"), 0)
    assert (result.result, result.outside_items) == (Decimal("-300.00"), [])


async def test_a_payment_ahead_of_a_carried_bill_counts_once(checking, late_card, tx, sheet):
    await tx(late_card, date(2026, 10, 5), "300.00", effective_date=date(2026, 10, 28))
    pair = {"transfer_pair_id": uuid.uuid4(), "status": "pending"}
    await tx(checking, date(2026, 11, 20), "300.00", **pair)
    await tx(late_card, date(2026, 11, 20), "300.00", "credit", **pair)

    result = await sheet()

    assert [(item.name, item.amount) for item in result.outside_ahead] == [("Card", Decimal("-300.00"))]
    assert result.expected_balance == Decimal("200.00")


@pytest.mark.parametrize(("connected", "card_status", "left"), [
    (True, "pending", "200.00"), (True, "posted", "200.00"), (False, "pending", "300.00"),
])
async def test_a_pending_payment_comes_off_the_bill_once(add, card, tx, sheet, connected, card_status, left):
    bank = await add(Account, name="Bank", type="checking", balance=Decimal("900.00"), currency="BRL",
                     connection_id=await _connection(add) if connected else None)
    await add(CreditCardBill, account_id=card.id, external_id="bill", due_date=date(2026, 11, 11),
              total_amount=Decimal("300.00"), currency="BRL")
    pair = {"transfer_pair_id": uuid.uuid4(), "source": "sync"}
    await tx(bank, date(2026, 11, 10), "100.00", status="pending", **pair)
    await tx(card, date(2026, 11, 10), "100.00", "credit", card_credit_kind="payment", status=card_status, **pair)

    (row,) = (await sheet()).cards.rows

    assert row.remaining == Decimal(left)
    assert row.settled_amount == row.amount - row.remaining
    assert row.status == ("partial" if row.settled_amount else "waiting")


async def test_a_pending_payment_on_a_line_card_left_out_still_counts(add, shared_line, tx, sheet):
    first, second = await shared_line("50.00", "100.00")
    bank = await add(Account, name="Bank", type="checking", balance=Decimal("850.00"), currency="BRL",
                     connection_id=await _connection(add))
    pair = {"transfer_pair_id": uuid.uuid4(), "status": "pending", "source": "sync"}
    await tx(bank, date(2026, 11, 10), "150.00", **pair)
    await tx(first, date(2026, 11, 10), "150.00", "credit", card_credit_kind="payment", **pair)

    assert (await sheet(account_ids=[bank.id, second.id])).expected_balance == Decimal("850.00")


async def test_an_older_bill_paid_through_the_other_card_is_not_carried(add, checking, shared_line, tx, sheet):
    first, second = await shared_line()
    for one in (first, second):
        await add(CreditCardBill, account_id=one.id, external_id=f"oct-{one.name}", due_date=date(2026, 10, 20),
                  total_amount=Decimal("100.00"), currency="BRL")
    await _pay_card(tx, checking, first, date(2026, 10, 10), "200.00")

    result = await sheet()

    assert result.outside_ahead == []
    assert result.expected_balance == Decimal("300.00")


async def test_only_the_newest_published_bill_is_carried(add, checking, late_card, tx, sheet):
    """October's statement already held what September's left unpaid, and it was paid."""
    for due, total in ((date(2026, 9, 28), "100.00"), (date(2026, 10, 28), "250.00")):
        await add(CreditCardBill, account_id=late_card.id, external_id=str(due), due_date=due,
                  total_amount=Decimal(total), currency="BRL")
    await _pay_card(tx, checking, late_card, date(2026, 10, 26), "250.00")

    result = await sheet()

    assert result.outside_ahead == []
    assert result.expected_balance == Decimal("250.00")


async def test_the_older_debt_of_a_card_left_out_is_not_carried(checking, shared_line, tx, sheet):
    first, second = await shared_line()
    await tx(first, date(2026, 9, 20), "100.00", effective_date=date(2026, 10, 20))

    result = await sheet(account_ids=[checking.id, second.id])

    assert result.outside_ahead == []
    assert result.expected_balance == Decimal("500.00")


@pytest.mark.parametrize(("rate", "carried"), [("5", [Decimal("-500.00")]), (None, [])])
async def test_a_carried_foreign_bill_is_converted(add, session, checking, tx, sheet, rate, carried):
    card = await add(Account, name="Card", type="credit_card", balance=Decimal("0"), currency="USD",
                     statement_close_day=20, payment_due_day=28)
    if rate:
        session.add(FxRate(base_currency="USD", quote_currency="BRL", date=TODAY, rate=Decimal(rate), source="test"))
        await session.commit()
    await tx(card, date(2026, 10, 5), "100.00", currency="USD", effective_date=date(2026, 10, 28))

    result = await sheet()

    assert [item.amount for item in result.outside_ahead] == carried
    assert result.expected_balance == Decimal("500.00") + sum(carried)


async def test_an_unpaired_payment_naming_the_card_is_its_bills(add, checking, card, session, tx, sheet):
    transfers = await add(Category, name="Transfers", icon="circle", color="#000000", treat_as_transfer=True)
    card.name = "Nimbus card"
    await session.commit()
    await add(CreditCardBill, account_id=card.id, external_id="nov", due_date=date(2026, 11, 11),
              total_amount=Decimal("300.00"), currency="BRL")
    await tx(card, date(2026, 11, 10), "300.00", "credit", card_credit_kind="payment")
    await tx(checking, date(2026, 11, 10), "300.00", description="Payment Nimbus card", category_id=transfers.id)

    result = await sheet()

    assert result.cards.rows[0].paid_outside_month == 0
    assert (result.result, result.outside_items) == (Decimal("-300.00"), [])


async def test_a_pending_transfer_in_the_banks_balance_is_named(add, tx, sheet):
    bank = await add(Account, name="Bank", type="checking", balance=Decimal("800.00"), currency="BRL",
                     connection_id=await _connection(add))
    invest = await add(Category, name="Investments", icon="circle", color="#000000", treat_as_transfer=True)
    await tx(bank, date(2026, 11, 5), "200.00", status="pending", source="sync", description="Fund",
             category_id=invest.id)

    assert [(i.name, i.amount) for i in (await sheet()).outside_items] == [("Fund", Decimal("-200.00"))]


async def test_a_split_transfer_is_one_item(add, session, test_workspace, checking, tx, sheet):
    row = await tx(checking, date(2026, 11, 5), "100.00", description="Bank transfer")
    for position, (name, amount) in enumerate((("Loan", "60.00"), ("Investments", "40.00"))):
        category = await add(Category, name=name, icon="circle", color="#000000", treat_as_transfer=True)
        session.add(TransactionCategoryLine(
            workspace_id=test_workspace.id, transaction_id=row.id, category_id=category.id,
            amount=Decimal(amount), position=position,
        ))
    row.has_category_lines = True
    await session.commit()

    assert [(i.name, i.amount) for i in (await sheet()).outside_items] == [("Bank transfer", Decimal("-100.00"))]


async def test_what_a_rate_moved_is_the_part_nothing_names(add, session, tx, sheet):
    account = await add(Account, name="Abroad", type="checking", balance=Decimal("0"), currency="USD")
    await tx(account, date(2026, 9, 1), "100.00", "credit", currency="USD", source="opening_balance")
    for day, rate in ((date(2026, 10, 1), "5"), (date(2026, 11, 10), "6")):
        session.add(FxRate(base_currency="USD", quote_currency="BRL", date=day, rate=Decimal(rate), source="test"))
    await session.commit()

    result = await sheet()

    assert [(i.name, i.date, i.amount) for i in result.outside_items] == [(None, None, Decimal("100.00"))]
    assert result.outside == Decimal("100.00")


@pytest.fixture
def link(session, test_workspace):
    async def _link(anchor, counterpart, amount):
        session.add(ReimbursementAllocation(
            workspace_id=test_workspace.id, anchor_id=anchor.id,
            counterpart_id=counterpart.id, amount=Decimal(amount),
        ))
        await session.commit()

    return _link


def _unmoved(result) -> tuple:
    """What a reimbursement link never changes. A month ahead has no balance yet,
    so what it lists ahead is all that is not in its result."""
    ahead = sum(item.amount for item in result.outside_ahead) if result.balance is None else 0
    return (
        result.opening_balance, result.balance, result.expected_balance, result.days,
        result.result + result.outside + ahead,
    )


def _sections(result) -> tuple:
    return result.income.total, result.variable.total


def _named(items) -> list:
    return [(item.name, item.date, item.amount) for item in items]


@pytest.mark.parametrize(("is_income", "linked", "sections"), [
    (None, "1000.00", (0, "1000.00")),
    (True, "1000.00", (0, "1000.00")),
    (False, "1000.00", (0, "1000.00")),
    (True, "400.00", ("600.00", "1000.00")),
    (False, "400.00", (0, "400.00")),
])
async def test_a_reimbursement_is_listed_as_a_movement(add, checking, tx, sheet, link, is_income, linked, sections):
    category = None if is_income is None else (await add(
        Category, name="Back", icon="circle", color="#000000", is_income=is_income,
    )).id
    purchase = await tx(checking, date(2026, 11, 5), "1000.00")
    payback = await tx(checking, date(2026, 11, 6), "1000.00", "credit", description="Ana", category_id=category)
    before = await sheet()

    await link(purchase, payback, linked)
    result = await sheet()

    assert _unmoved(result) == _unmoved(before)
    assert _sections(result) == tuple(Decimal(total) for total in sections)
    assert _named(result.outside_items) == [("Ana", date(2026, 11, 6), Decimal(linked))]


@pytest.mark.parametrize(("on", "month"), [(date(2026, 11, 10), NOVEMBER), (date(2026, 12, 5), DECEMBER)])
async def test_a_reimbursement_still_to_come_is_listed_ahead(checking, tx, sheet, link, on, month):
    purchase = await tx(checking, date(2026, 11, 5), "1000.00")
    payback = await tx(checking, on, "1000.00", "credit", description="Ana", status="pending")
    before = await sheet(month)

    await link(purchase, payback, "400.00")
    result = await sheet(month)

    assert _unmoved(result) == _unmoved(before)
    assert result.income.total == Decimal("600.00")
    assert [row.remaining for row in result.income.rows] == [Decimal("600.00")]
    assert _named(result.outside_ahead) == [("Ana", on, Decimal("400.00"))]


@pytest.mark.parametrize("is_income", [True, False])
async def test_a_reimbursement_left_under_a_cent_keeps_the_cash_it_moves(
    add, session, tx, sheet, link, is_income
):
    """0.01 of a dollar stays unlinked: nothing at the row's stamp, 0.05 at the balance's rate."""
    account = await add(Account, name="Abroad", type="checking", balance=Decimal("0"), currency="USD")
    await tx(account, date(2026, 9, 1), "100.00", "credit", currency="USD", source="opening_balance")
    session.add(FxRate(base_currency="USD", quote_currency="BRL", date=date(2026, 10, 1), rate=Decimal("5"), source="test"))
    category = await add(Category, name="Back", icon="circle", color="#000000", is_income=is_income)
    stamped = {"currency": "USD", "amount_primary": Decimal("0.49")}
    purchase = await tx(account, date(2026, 11, 5), "1.00", **stamped)
    payback = await tx(
        account, date(2026, 11, 10), "1.00", "credit", description="Ana", status="pending",
        category_id=category.id, **stamped,
    )
    before = await sheet()

    await link(purchase, payback, "0.99")
    result = await sheet()

    assert _unmoved(result) == _unmoved(before)
    (row,) = [r for r in (*result.income.rows, *result.variable.rows) if r.transaction_id == payback.id]
    assert (abs(row.amount), abs(row.remaining)) == (0, Decimal("0.05"))


async def test_a_split_reimbursement_moves_its_part_of_each_line(
    add, session, test_workspace, checking, tx, sheet, link
):
    """Half of the payback is income and half money back on spending."""
    purchase = await tx(checking, date(2026, 11, 5), "1000.00")
    payback = await tx(checking, date(2026, 11, 6), "1000.00", "credit", description="Ana")
    for position, is_income in enumerate((True, False)):
        category = await add(Category, name=f"Part {position}", icon="circle", color="#000000", is_income=is_income)
        session.add(TransactionCategoryLine(
            workspace_id=test_workspace.id, transaction_id=payback.id, category_id=category.id,
            amount=Decimal("500.00"), position=position,
        ))
    payback.has_category_lines = True
    await session.commit()
    before = await sheet()

    await link(purchase, payback, "400.00")
    result = await sheet()

    assert _unmoved(result) == _unmoved(before)
    assert _sections(result) == (Decimal("300.00"), Decimal("700.00"))
    assert _named(result.outside_items) == [("Ana", date(2026, 11, 6), Decimal("400.00"))]


async def test_links_beyond_a_shrunk_reimbursement_move_no_more_than_it(checking, tx, sheet, link):
    """A sync cut the payback from 1200 to 1000 after it was linked twice."""
    payback = await tx(checking, date(2026, 11, 6), "1000.00", "credit", description="Ana")
    for _ in range(2):
        await link(await tx(checking, date(2026, 11, 5), "600.00"), payback, "600.00")

    result = await sheet()

    assert result.income.total == 0
    assert _named(result.outside_items) == [("Ana", date(2026, 11, 6), Decimal("1000.00"))]


async def test_a_link_to_an_ignored_purchase_changes_nothing(checking, tx, sheet, link):
    purchase = await tx(checking, date(2026, 11, 5), "1000.00", is_ignored=True)
    payback = await tx(checking, date(2026, 11, 6), "1000.00", "credit")
    await link(purchase, payback, "1000.00")

    assert (await sheet()).income.total == Decimal("1000.00")



JANUARY = date(2027, 1, 1)


async def _cycle_card(add, name="Card", synced=False, **fields):
    """Closes on the 10th, due on the 3rd: a purchase of November 14 is due on January 3."""
    if synced:
        fields["connection_id"] = await _connection(add)
    return await add(
        Account, name=name, type="credit_card", balance=Decimal("0"), currency="BRL",
        statement_close_day=10, payment_due_day=3, **fields,
    )


async def _forecasts(sheet, monkeypatch, *months, today=date(2026, 11, 26)) -> list[Decimal]:
    """Each month's forecast, checking that it opens with the one before."""
    _set_today(monkeypatch, today)
    closing = []
    for month in months:
        result = await sheet(month)
        if closing:
            assert result.opening_balance == closing[-1]
        closing.append(result.expected_balance)
    return closing


@pytest.mark.parametrize("published", [False, True])
@pytest.mark.parametrize("synced", [False, True])
@pytest.mark.parametrize("day", [
    date(2026, 11, 29), date(2026, 12, 3), date(2026, 12, 20), date(2026, 12, 28), date(2027, 1, 5),
])
async def test_a_payment_dated_before_the_month_its_bill_is_due_leaves_once(
    add, checking, tx, sheet, monkeypatch, day, synced, published
):
    card = await _cycle_card(add, synced=synced)
    due = date(2027, 1, 3)
    await tx(card, date(2026, 11, 14), "70.00", effective_date=due)
    if published:
        await add(CreditCardBill, account_id=card.id, external_id="jan", due_date=due,
                  total_amount=Decimal("70.00"), currency="BRL")
    await _pay_card(tx, checking, card, day, "70.00")

    november, december, january, february = await _forecasts(
        sheet, monkeypatch, NOVEMBER, DECEMBER, JANUARY, date(2027, 2, 1)
    )

    assert november == Decimal("430.00" if day < DECEMBER else "500.00")
    assert december == Decimal("430.00" if day < JANUARY else "500.00")
    assert january == february == Decimal("430.00")


@pytest.mark.parametrize("synced", [False, True])
async def test_a_part_paid_ahead_leaves_the_rest_of_the_bill_to_pay(add, checking, tx, sheet, monkeypatch, synced):
    card = await _cycle_card(add, synced=synced)
    await tx(card, date(2026, 11, 14), "70.00", effective_date=date(2027, 1, 3))
    await _pay_card(tx, checking, card, date(2026, 12, 20), "30.00")

    assert await _forecasts(sheet, monkeypatch, DECEMBER, JANUARY) == [Decimal("470.00"), Decimal("430.00")]
    january = await sheet(JANUARY)
    (row,) = january.cards.rows
    assert (row.status, row.remaining, row.paid_outside_month) == ("partial", Decimal("40.00"), Decimal("30.00"))
    assert january.result == Decimal("-40.00")


async def test_what_is_paid_ahead_goes_on_to_the_bills_after(add, checking, tx, sheet, monkeypatch):
    """100 paid in December: 70 for January's bill, the rest for February's 50."""
    card = await _cycle_card(add)
    await tx(card, date(2026, 11, 14), "70.00", effective_date=date(2027, 1, 3))
    await tx(card, date(2026, 12, 14), "50.00", effective_date=date(2027, 2, 3))
    await _pay_card(tx, checking, card, date(2026, 12, 20), "100.00")

    assert await _forecasts(sheet, monkeypatch, DECEMBER, JANUARY, date(2027, 2, 1), date(2027, 3, 1)) == [
        Decimal("400.00"), Decimal("400.00"), Decimal("380.00"), Decimal("380.00"),
    ]


@pytest.mark.parametrize("synced", [False, True])
@pytest.mark.parametrize("payer", [0, 1])
async def test_a_payment_ahead_covers_every_card_of_a_shared_line(
    add, checking, tx, sheet, monkeypatch, synced, payer
):
    cards = [await _cycle_card(add, name, synced, shared_balance_group="line") for name in ("First", "Second")]
    for card, amount in zip(cards, ("40.00", "30.00")):
        await tx(card, date(2026, 11, 14), amount, effective_date=date(2027, 1, 3))
    await _pay_card(tx, checking, cards[payer], date(2026, 12, 20), "70.00")

    assert await _forecasts(sheet, monkeypatch, DECEMBER, JANUARY) == [Decimal("430.00")] * 2


async def test_a_payment_ahead_to_one_card_leaves_the_bill_of_another(add, checking, tx, sheet, monkeypatch):
    paid, other = await _cycle_card(add, "Paid"), await _cycle_card(add, "Other")
    await tx(other, date(2026, 11, 14), "70.00", effective_date=date(2027, 1, 3))
    await _pay_card(tx, checking, paid, date(2026, 12, 20), "50.00")

    assert await _forecasts(sheet, monkeypatch, DECEMBER, JANUARY) == [Decimal("450.00"), Decimal("380.00")]


@pytest.mark.parametrize("day", [date(2026, 11, 29), date(2026, 12, 8)])
async def test_an_old_bill_paid_later_does_not_pay_the_next_one_too(add, checking, tx, sheet, monkeypatch, day):
    card = await _cycle_card(add)
    await tx(card, date(2026, 9, 14), "30.00", effective_date=date(2026, 11, 3))
    await tx(card, date(2026, 10, 14), "10.00", effective_date=date(2026, 12, 3))
    await _pay_card(tx, checking, card, day, "30.00")

    assert await _forecasts(sheet, monkeypatch, NOVEMBER, DECEMBER, JANUARY) == [
        Decimal("470.00"), Decimal("460.00"), Decimal("460.00"),
    ]


@pytest.mark.parametrize("recurring", [False, True])
async def test_a_payment_ahead_known_by_the_cards_name_covers_its_bill(
    add, checking, tx, rent, sheet, monkeypatch, recurring
):
    """A row naming the card, or a recurring payment that is only forecast."""
    card = await _cycle_card(add, "Nimbus")
    paying = await add(Category, name="Card payment", icon="circle", color="#000000", treat_as_transfer=True)
    await tx(card, date(2026, 11, 14), "70.00", effective_date=date(2027, 1, 3))
    on = date(2026, 12, 20)
    if recurring:
        await rent(description="Pagamento fatura Nimbus", amount=Decimal("70.00"), category_id=paying.id,
                   start_date=on, next_occurrence=on, end_date=on)
    else:
        await tx(checking, on, "70.00", description="Pagamento fatura Nimbus", category_id=paying.id)

    assert await _forecasts(sheet, monkeypatch, DECEMBER, JANUARY) == [Decimal("430.00")] * 2


@pytest.mark.parametrize("synced", [False, True])
async def test_a_payment_the_card_already_counts_pays_no_other_bill(add, checking, tx, sheet, monkeypatch, synced):
    """The card shows the payment on November 20 and the account is debited in
    December. It paid January's 70, so February's 50 is still to pay."""
    card = await _cycle_card(add, synced=synced)
    await tx(card, date(2026, 11, 14), "70.00", effective_date=date(2027, 1, 3))
    await tx(card, date(2026, 12, 14), "50.00", effective_date=date(2027, 2, 3))
    pair = {"transfer_pair_id": uuid.uuid4()}
    await tx(card, date(2026, 11, 20), "70.00", "credit", description="Payment", card_credit_kind="payment", **pair)
    await tx(checking, date(2026, 12, 20), "70.00", description="Card payment", **pair)

    assert await _forecasts(sheet, monkeypatch, NOVEMBER, DECEMBER, JANUARY, date(2027, 2, 1)) == [
        Decimal("500.00"), Decimal("430.00"), Decimal("430.00"), Decimal("380.00"),
    ]


async def test_a_payment_the_card_already_counts_leaves_beside_a_bill_of_its_month(
    add, checking, tx, sheet, monkeypatch
):
    """The 70 paid November's bill on the card; December's 50 is another debt."""
    card = await _cycle_card(add)
    await tx(card, date(2026, 9, 14), "70.00", effective_date=date(2026, 11, 3))
    await tx(card, date(2026, 10, 14), "50.00", effective_date=date(2026, 12, 3))
    pair = {"transfer_pair_id": uuid.uuid4()}
    await tx(card, date(2026, 11, 3), "70.00", "credit", description="Payment", card_credit_kind="payment", **pair)
    await tx(checking, date(2026, 12, 1), "70.00", description="Card payment", **pair)

    assert await _forecasts(sheet, monkeypatch, NOVEMBER, DECEMBER) == [Decimal("500.00"), Decimal("380.00")]


async def test_a_payment_in_an_ignored_category_of_the_card_still_pays_its_bill(add, checking, tx, sheet, monkeypatch):
    """The card's bills leave the credit out, so the debit still to leave pays the late 70."""
    card = await _cycle_card(add)
    hidden = await add(Category, name="Hidden", icon="circle", color="#000000", is_ignored=True)
    await tx(card, date(2026, 9, 14), "70.00", effective_date=date(2026, 11, 3))
    pair = {"transfer_pair_id": uuid.uuid4()}
    await tx(card, date(2026, 11, 20), "70.00", "credit", description="Payment", card_credit_kind="payment",
             category_id=hidden.id, **pair)
    await tx(checking, date(2026, 12, 1), "70.00", description="Card payment", **pair)

    assert await _forecasts(sheet, monkeypatch, NOVEMBER, DECEMBER, JANUARY) == [Decimal("430.00")] * 3


async def _late_bill(add, card, *listed):
    """November 3's 70, with the payments the bank lists on it."""
    await add(CreditCardBill, account_id=card.id, external_id="nov", due_date=date(2026, 11, 3),
              total_amount=Decimal("70.00"), currency="BRL", payments=[
                  {"external_id": day, "amount": "70.00", "date": day, "currency": "BRL"} for day in listed])


@pytest.mark.parametrize("ignored", ["row", "category"])
@pytest.mark.parametrize("listed", ["2026-11-20", "2026-11-22"])
async def test_an_ignored_payment_the_bank_lists_is_not_ahead_of_the_next_bill(
    add, checking, tx, sheet, monkeypatch, ignored, listed
):
    """The bank's bill says the 70 were paid: January's 50 are still to pay."""
    card = await _cycle_card(add)
    hidden = await add(Category, name="Hidden", icon="circle", color="#000000", is_ignored=True)
    await _late_bill(add, card, listed)
    await tx(card, date(2026, 11, 14), "50.00", effective_date=date(2027, 1, 3))
    pair = {"transfer_pair_id": uuid.uuid4()}
    await tx(card, date(2026, 11, 20), "70.00", "credit", description="Payment", card_credit_kind="payment",
             **({"is_ignored": True} if ignored == "row" else {"category_id": hidden.id}), **pair)
    await tx(checking, date(2026, 12, 1), "70.00", description="Card payment", **pair)

    assert await _forecasts(sheet, monkeypatch, NOVEMBER, DECEMBER, JANUARY) == [
        Decimal("500.00"), Decimal("430.00"), Decimal("380.00"),
    ]


async def test_a_pending_payment_the_bank_lists_is_not_ahead_of_the_next_bill(add, tx, sheet, monkeypatch):
    bank = await add(Account, name="Bank", type="checking", balance=Decimal("430.00"), currency="BRL",
                     connection_id=await _connection(add))
    card = await _cycle_card(add, synced=True)
    await _late_bill(add, card, "2026-11-25")
    await tx(card, date(2026, 11, 14), "50.00", effective_date=date(2027, 1, 3))
    pair = {"transfer_pair_id": uuid.uuid4(), "status": "pending", "source": "sync"}
    await tx(bank, date(2026, 11, 25), "70.00", **pair)
    await tx(card, date(2026, 11, 25), "70.00", "credit", card_credit_kind="payment", **pair)

    assert await _forecasts(sheet, monkeypatch, NOVEMBER, DECEMBER, JANUARY) == [
        Decimal("430.00"), Decimal("430.00"), Decimal("380.00"),
    ]


async def test_a_listed_payment_stands_for_one_payment_only(add, checking, tx, sheet, monkeypatch):
    """The one the bank lists is already on the card. The other 70, of the same
    week, is ahead of January's bill."""
    card = await _cycle_card(add)
    await _late_bill(add, card, "2026-11-24")
    await tx(card, date(2026, 11, 14), "70.00", effective_date=date(2027, 1, 3))
    await _pay_card(tx, checking, card, date(2026, 11, 24), "70.00")
    await _pay_card(tx, checking, card, date(2026, 11, 28), "70.00")

    assert await _forecasts(sheet, monkeypatch, NOVEMBER, DECEMBER, JANUARY) == [Decimal("360.00")] * 3


async def test_a_listed_payment_is_the_one_of_its_day_even_if_pending(add, tx, sheet, monkeypatch):
    """The bank lists the 24th's, still pending on the card. The 20th's is the one
    ahead of January's bill, once."""
    bank = await add(Account, name="Bank", type="checking", balance=Decimal("360.00"), currency="BRL",
                     connection_id=await _connection(add))
    card = await _cycle_card(add, synced=True)
    await _late_bill(add, card, "2026-11-24")
    await tx(card, date(2026, 11, 14), "140.00", effective_date=date(2027, 1, 3))
    for on, status in ((date(2026, 11, 20), "posted"), (date(2026, 11, 24), "pending")):
        pair = {"transfer_pair_id": uuid.uuid4(), "status": status, "source": "sync"}
        await tx(bank, on, "70.00", **pair)
        await tx(card, on, "70.00", "credit", card_credit_kind="payment", **pair)

    assert await _forecasts(sheet, monkeypatch, NOVEMBER, DECEMBER, JANUARY) == [
        Decimal("360.00"), Decimal("360.00"), Decimal("290.00"),
    ]


@pytest.mark.parametrize("dollars_due", [None, date(2027, 1, 3), date(2027, 2, 3)])
@pytest.mark.parametrize("pending", [False, True])
async def test_dollars_paid_ahead_do_not_pay_a_bill_in_reais(
    add, session, tx, sheet, monkeypatch, dollars_due, pending
):
    """A card with bills in both: 20 dollars, 100 here, are for a dollar bill,
    whenever it falls due. January's 70 reais are still to pay."""
    session.add(FxRate(base_currency="USD", quote_currency="BRL", date=TODAY, rate=Decimal("5"), source="test"))
    await session.commit()
    connection_id = await _connection(add) if pending else None
    bank = await add(Account, name="Bank", type="checking", currency="BRL", connection_id=connection_id,
                     balance=Decimal("400.00") if pending else Decimal("0"))
    if not pending:
        await tx(bank, date(2026, 9, 1), "500.00", "credit", source="opening_balance")
    card = await _cycle_card(add, synced=pending)
    for code, due, total in (
        ("USD", date(2026, 9, 3), "0.00"), ("BRL", date(2027, 1, 3), "70.00"), ("USD", dollars_due, "20.00"),
    ):
        if due:
            await add(CreditCardBill, account_id=card.id, external_id=f"{code}-{due}", due_date=due,
                      total_amount=Decimal(total), currency=code)
    on = date(2026, 11, 25) if pending else date(2026, 12, 20)
    pair = {"transfer_pair_id": uuid.uuid4(), **({"status": "pending", "source": "sync"} if pending else {})}
    await tx(bank, on, "100.00", description="Card payment", **pair)
    await tx(card, on, "20.00", "credit", currency="USD", amount_account=Decimal("100.00"),
             card_credit_kind="payment", **pair)

    assert await _forecasts(sheet, monkeypatch, NOVEMBER, DECEMBER, JANUARY, date(2027, 2, 1)) == [
        Decimal("400.00") if pending else Decimal("500.00"), Decimal("400.00"), Decimal("330.00"), Decimal("330.00"),
    ]


@pytest.mark.parametrize("reais_due, dollars_due, paid, closing", [
    (date(2027, 1, 3), date(2027, 2, 3), "90.00", ["410.00", "410.00", "310.00"]),
    (date(2027, 2, 3), date(2027, 1, 3), "70.00", ["430.00", "330.00", "330.00"]),
])
async def test_reais_paid_ahead_do_not_pay_a_bill_in_dollars(
    add, session, checking, tx, sheet, monkeypatch, reais_due, dollars_due, paid, closing
):
    """Bills of 70 reais and of 20 dollars, 100 here, in different months."""
    session.add(FxRate(base_currency="USD", quote_currency="BRL", date=TODAY, rate=Decimal("5"), source="test"))
    await session.commit()
    card = await _cycle_card(add, synced=True)
    for code, due, total in (("BRL", reais_due, "70.00"), ("USD", dollars_due, "20.00")):
        await add(CreditCardBill, account_id=card.id, external_id=code, due_date=due,
                  total_amount=Decimal(total), currency=code)
    pair = {"transfer_pair_id": uuid.uuid4()}
    await tx(checking, date(2026, 12, 20), paid, description="Card payment", **pair)
    await tx(card, date(2026, 12, 20), paid, "credit", card_credit_kind="payment", **pair)

    assert await _forecasts(sheet, monkeypatch, DECEMBER, JANUARY, date(2027, 2, 1)) == [
        Decimal(month) for month in closing
    ]


@pytest.mark.parametrize("due", [date(2026, 12, 3), date(2027, 1, 3)])
@pytest.mark.parametrize("on", [date(2026, 11, 25), date(2026, 12, 2)])
@pytest.mark.parametrize("charged, reached", [("100.00", "96.00"), ("96.00", "96.00"), ("100.00", "104.00")])
async def test_dollars_pay_a_dollar_bill_whatever_the_card_made_of_them(
    add, session, tx, sheet, monkeypatch, charged, reached, on, due
):
    """A card in reais with a bill of 20 dollars, 100 here. The 20 dollars paid
    settle it, at whatever rate the card converted them, already let go by the
    balance or still ahead."""
    session.add(FxRate(base_currency="USD", quote_currency="BRL", date=TODAY, rate=Decimal("5"), source="test"))
    await session.commit()
    left = Decimal("500.00") - Decimal(charged)
    pending = on < DECEMBER
    bank = await add(Account, name="Bank", type="checking", currency="BRL", connection_id=await _connection(add),
                     balance=left if pending else Decimal("500.00"))
    card = await _cycle_card(add, synced=True)
    await add(CreditCardBill, account_id=card.id, external_id="usd", due_date=due,
              total_amount=Decimal("20.00"), currency="USD")
    pair = {"transfer_pair_id": uuid.uuid4(), "status": "pending" if pending else "posted", "source": "sync"}
    await tx(bank, on, charged, description="Card payment", **pair)
    await tx(card, on, "20.00", "credit", currency="USD", amount_account=Decimal(reached),
             card_credit_kind="payment", **pair)

    assert await _forecasts(sheet, monkeypatch, NOVEMBER, DECEMBER, JANUARY, date(2027, 2, 1)) == [
        left if pending else Decimal("500.00"), left, left, left,
    ]


async def test_a_pending_payment_the_balance_let_go_covers_a_later_bill(add, tx, sheet, monkeypatch):
    bank = await add(Account, name="Bank", type="checking", balance=Decimal("430.00"), currency="BRL",
                     connection_id=await _connection(add))
    card = await _cycle_card(add, synced=True)
    await tx(card, date(2026, 11, 14), "70.00", effective_date=date(2027, 1, 3))
    pair = {"transfer_pair_id": uuid.uuid4(), "status": "pending", "source": "sync"}
    await tx(bank, date(2026, 11, 25), "70.00", **pair)
    await tx(card, date(2026, 11, 25), "70.00", "credit", card_credit_kind="payment", **pair)

    assert await _forecasts(sheet, monkeypatch, NOVEMBER, DECEMBER, JANUARY) == [Decimal("430.00")] * 3


@pytest.mark.parametrize("published", [False, True])
@pytest.mark.parametrize("charged", ["96.00", "100.00", "104.00"])
@pytest.mark.parametrize("day", [date(2026, 11, 29), date(2026, 12, 20), date(2027, 1, 2)])
async def test_a_foreign_bill_paid_ahead_is_settled_by_what_the_card_received(
    add, session, checking, tx, sheet, monkeypatch, day, charged, published
):
    """20 dollars at 5 are 100 here, and the account is charged at the bank's own
    rate. The bill is paid all the same, and February's 10 dollars are not."""
    session.add(FxRate(base_currency="USD", quote_currency="BRL", date=TODAY, rate=Decimal("5"), source="test"))
    await session.commit()
    card = await add(
        Account, name="Dollar card", type="credit_card", balance=Decimal("0"), currency="USD",
        statement_close_day=10, payment_due_day=3,
    )
    for bought, due, amount in (
        (date(2026, 11, 14), date(2027, 1, 3), "20.00"), (date(2026, 12, 14), date(2027, 2, 3), "10.00"),
    ):
        await tx(card, bought, amount, currency="USD", effective_date=due)
        if published:
            await add(CreditCardBill, account_id=card.id, external_id=str(due), due_date=due,
                      total_amount=Decimal(amount), currency="USD")
    pair = {"transfer_pair_id": uuid.uuid4()}
    await tx(checking, day, charged, description="Card payment", **pair)
    await tx(card, day, "20.00", "credit", currency="USD", card_credit_kind="payment", **pair)

    left = Decimal("500.00") - Decimal(charged)
    november, december, january, february = await _forecasts(
        sheet, monkeypatch, NOVEMBER, DECEMBER, JANUARY, date(2027, 2, 1)
    )

    assert november == (left if day < DECEMBER else Decimal("500.00"))
    assert december == (left if day < JANUARY else Decimal("500.00"))
    assert january == left
    assert february == left - Decimal("50.00")


@pytest.mark.parametrize("charged", ["96.00", "104.00"])
async def test_a_pending_foreign_payment_the_balance_let_go_settles_the_whole_bill(
    add, session, tx, sheet, monkeypatch, charged
):
    session.add(FxRate(base_currency="USD", quote_currency="BRL", date=TODAY, rate=Decimal("5"), source="test"))
    left = Decimal("500.00") - Decimal(charged)
    connection_id = await _connection(add)
    bank = await add(Account, name="Bank", type="checking", balance=left, currency="BRL",
                     connection_id=connection_id)
    card = await add(
        Account, name="Dollar card", type="credit_card", balance=Decimal("0"), currency="USD",
        statement_close_day=10, payment_due_day=3, connection_id=connection_id,
    )
    await tx(card, date(2026, 11, 14), "20.00", currency="USD", effective_date=date(2027, 1, 3))
    await tx(card, date(2026, 12, 14), "10.00", currency="USD", effective_date=date(2027, 2, 3))
    pair = {"transfer_pair_id": uuid.uuid4(), "status": "pending", "source": "sync"}
    await tx(bank, date(2026, 11, 25), charged, **pair)
    await tx(card, date(2026, 11, 25), "20.00", "credit", currency="USD", card_credit_kind="payment", **pair)

    assert await _forecasts(sheet, monkeypatch, NOVEMBER, DECEMBER, JANUARY, date(2027, 2, 1)) == [
        left, left, left, left - Decimal("50.00"),
    ]


@pytest.mark.parametrize("rate", ["4.5", "5", "5.5"])
@pytest.mark.parametrize("pending", [False, True])
async def test_a_late_foreign_bill_paid_at_another_rate_leaves_nothing_for_the_next(
    add, session, tx, sheet, monkeypatch, rate, pending
):
    """20 dollars due on November 3 at 5, still to be paid at today's rate."""
    for day, value in ((date(2026, 11, 3), "5"), (date(2026, 11, 25), rate)):
        session.add(FxRate(
            base_currency="USD", quote_currency="BRL", date=day, rate=Decimal(value), source="test",
        ))
    await session.commit()
    charged = 20 * Decimal(rate)
    connection_id = await _connection(add) if pending else None
    bank = await add(Account, name="Bank", type="checking", currency="BRL", connection_id=connection_id,
                     balance=Decimal("500.00") - charged if pending else Decimal("0"))
    if not pending:
        await tx(bank, date(2026, 9, 1), "500.00", "credit", source="opening_balance")
    card = await add(
        Account, name="Dollar card", type="credit_card", balance=Decimal("0"), currency="USD",
        statement_close_day=10, payment_due_day=3, connection_id=connection_id,
    )
    await tx(card, date(2026, 9, 14), "20.00", currency="USD", effective_date=date(2026, 11, 3))
    await tx(card, date(2026, 10, 14), "10.00", currency="USD", effective_date=date(2026, 12, 3))
    on = date(2026, 11, 25) if pending else date(2026, 11, 29)
    pair = {"transfer_pair_id": uuid.uuid4(), **({"status": "pending", "source": "sync"} if pending else {})}
    await tx(bank, on, str(charged), **pair)
    await tx(card, on, "20.00", "credit", currency="USD", card_credit_kind="payment", **pair)

    left = Decimal("500.00") - charged
    assert await _forecasts(sheet, monkeypatch, NOVEMBER, DECEMBER) == [left, left - 10 * Decimal(rate)]
    (row,) = (await sheet()).cards.rows
    assert row.amount == Decimal("100.00")
    if pending:
        assert (row.settled_amount, row.remaining, row.status) == (Decimal("100.00"), Decimal("0"), "settled")


@pytest.fixture
def financial_month(session, test_workspace):
    """Set the workspace's financial month (ADR 0105)."""

    async def _rule(day, *, shift=False):
        test_workspace.financial_month_mode = "fixed_day"
        test_workspace.financial_month_day = day
        test_workspace.financial_month_shift_to_banking_day = shift
        await session.commit()

    return _rule


async def test_the_sheet_covers_the_financial_month(financial_month, checking, tx, rent, sheet):
    await financial_month(21)
    await tx(checking, date(2026, 10, 20), "1.00", description="Before")
    await tx(checking, date(2026, 10, 21), "10.00", description="First day")
    await tx(checking, date(2026, 11, 12), "20.00", description="Today")
    # Due on the 25th, so in the month keyed December although dated November.
    await rent(day_of_month=25, start_date=date(2026, 11, 25), next_occurrence=date(2026, 11, 25))

    october, november, december = await sheet(OCTOBER), await sheet(NOVEMBER), await sheet(DECEMBER)

    assert (november.month, november.start, november.end) == (NOVEMBER, date(2026, 10, 21), date(2026, 11, 20))
    assert [row.description for row in november.variable.rows] == ["First day", "Today"]
    assert november.fixed.rows == []
    assert [(row.description, row.date) for row in december.fixed.rows] == [("Rent", date(2026, 11, 25))]
    assert october.balance == november.opening_balance == Decimal("499.00")
    assert november.outside_items == []
    assert november.expected_balance == december.opening_balance == Decimal("469.00")


async def test_a_bill_due_after_the_span_starts_counts_once(financial_month, add, checking, card, tx, sheet):
    await financial_month(21)
    bill = await add(
        CreditCardBill, account_id=card.id, external_id="oct", due_date=date(2026, 10, 25),
        total_amount=Decimal("90.00"), currency="BRL",
    )
    await tx(card, date(2026, 10, 1), "90.00", bill_id=bill.id, effective_date=date(2026, 10, 25))

    result = await sheet()

    assert [(row.date, row.remaining) for row in result.cards.rows] == [(date(2026, 10, 25), Decimal("90.00"))]
    assert result.outside_ahead == []
    assert result.expected_balance == Decimal("410.00")


async def test_a_pending_row_from_the_spans_first_days_is_in_the_banks_balance(financial_month, add, tx, sheet):
    await financial_month(21)
    connection = await add(
        BankConnection, provider="test", external_id="c", institution_name="Bank", credentials={}, status="active",
    )
    account = await add(
        Account, name="Connected", type="checking", balance=Decimal("460.00"), currency="BRL",
        connection_id=connection.id,
    )
    await tx(account, date(2026, 10, 25), "40.00", status="pending", source="sync")

    result = await sheet(account_ids=[account.id])

    assert [row.remaining for row in result.variable.rows] == [Decimal("0")]
    assert result.expected_balance == Decimal("460.00")


async def test_two_due_dates_in_one_month_are_both_its_bills(financial_month, add, checking, tx, sheet):
    # With 1 November a Sunday the month keyed November runs from 30 October to
    # 30 November, and a card due on the 31st has two due dates in it.
    await financial_month(1, shift=True)
    connection = await add(
        BankConnection, provider="test", external_id="c", institution_name="Bank", credentials={}, status="active",
    )
    card = await add(
        Account, name="Card", type="credit_card", balance=Decimal("0"), currency="BRL",
        statement_close_day=20, payment_due_day=31, connection_id=connection.id,
    )
    await tx(card, date(2026, 10, 10), "100.00", source="sync", effective_date=date(2026, 10, 31))
    await tx(card, date(2026, 11, 10), "50.00", source="sync", effective_date=date(2026, 11, 30))

    result = await sheet()

    assert (result.start, result.end) == (date(2026, 10, 30), date(2026, 11, 30))
    assert [row.amount for row in result.cards.rows] == [Decimal("100.00"), Decimal("50.00")]
    assert result.outside_ahead == []


async def _due_on_the_31st(add):
    return await add(
        Account, name="Card", type="credit_card", balance=Decimal("0"), currency="BRL",
        statement_close_day=20, payment_due_day=31,
    )


def _published(add, card, due, total):
    return add(
        CreditCardBill, account_id=card.id, external_id=due.isoformat(), due_date=due,
        total_amount=Decimal(total), currency="BRL",
    )


async def test_an_unpublished_cycle_joins_the_months_published_bill(financial_month, add, checking, tx, sheet):
    await financial_month(1, shift=True)
    card = await _due_on_the_31st(add)
    await _published(add, card, date(2026, 10, 31), "100.00")
    await tx(card, date(2026, 11, 10), "50.00", effective_date=date(2026, 11, 30))

    result = await sheet()

    assert [(row.date, row.amount) for row in result.cards.rows] == [
        (date(2026, 10, 31), Decimal("100.00")), (date(2026, 11, 30), Decimal("50.00")),
    ]


async def test_a_published_bill_leaves_the_next_months_charges_of_a_card_with_no_cycle_days(
    financial_month, add, checking, tx, sheet
):
    await financial_month(1, shift=True)
    card = await add(Account, name="Card", type="credit_card", balance=Decimal("0"), currency="BRL")
    await _published(add, card, date(2026, 10, 31), "100.00")
    await tx(card, date(2026, 11, 10), "50.00", effective_date=date(2026, 11, 10))

    result = await sheet()

    assert [(row.date, row.amount) for row in result.cards.rows] == [
        (date(2026, 10, 31), Decimal("100.00")), (date(2026, 11, 10), Decimal("50.00")),
    ]


async def test_a_later_statement_in_the_month_carries_the_earlier_one(financial_month, add, checking, sheet):
    await financial_month(1, shift=True)
    card = await _due_on_the_31st(add)
    await _published(add, card, date(2026, 10, 31), "100.00")
    await _published(add, card, date(2026, 11, 30), "150.00")

    result = await sheet()

    assert result.cards.total == Decimal("150.00")
    assert result.expected_balance == Decimal("350.00")


async def test_a_later_statement_carries_an_earlier_cycle_that_was_not_published(
    financial_month, add, checking, tx, sheet
):
    # The month keyed May 2027 runs from 30 April to 31 May.
    await financial_month(1, shift=True)
    card = await _due_on_the_31st(add)
    await tx(card, date(2027, 4, 10), "100.00", effective_date=date(2027, 4, 30))
    await _published(add, card, date(2027, 5, 31), "150.00")

    result = await sheet(date(2027, 5, 1))

    assert (result.start, result.end) == (date(2027, 4, 30), date(2027, 5, 31))
    assert result.cards.total == Decimal("150.00")


async def test_a_past_cycle_added_up_from_rows_is_no_later_statement(
    financial_month, add, checking, tx, sheet, monkeypatch
):
    await financial_month(1, shift=True)
    card = await _due_on_the_31st(add)
    await _published(add, card, date(2026, 10, 31), "100.00")
    await tx(card, date(2026, 11, 10), "50.00", effective_date=date(2026, 11, 30))
    _set_today(monkeypatch, date(2026, 12, 5))

    result = await sheet()

    assert [(row.date, row.amount) for row in result.cards.rows] == [
        (date(2026, 10, 31), Decimal("100.00")), (date(2026, 11, 30), Decimal("50.00")),
    ]


async def test_credit_pays_the_charges_between_the_last_bill_and_the_month(
    financial_month, add, checking, tx, sheet
):
    await financial_month(1, shift=True)
    card = await _due_on_the_31st(add)
    await _published(add, card, date(2026, 10, 31), "100.00")
    await tx(card, date(2026, 10, 25), "200.00", "credit", card_credit_kind="payment",
             description="Payment", effective_date=date(2026, 11, 30))
    # Due 30 November, in the month before the one asked for.
    await tx(card, date(2026, 11, 10), "50.00", effective_date=date(2026, 11, 30))
    await tx(card, date(2026, 12, 10), "80.00", effective_date=date(2026, 12, 31))

    result = await sheet(DECEMBER)

    assert [(row.amount, row.remaining) for row in result.cards.rows] == [(Decimal("80.00"), Decimal("30.00"))]


async def test_two_bills_of_one_financial_month_do_not_spend_the_later_ones_credit(
    session, test_workspace, card, checking, add, tx, sheet
):
    """Months starting on day 21 hold the bills of 28 October and 11 November
    together. November's statement includes October's unpaid 100, so the 50
    paid beyond it is left for December's purchases."""
    test_workspace.financial_month_mode = "fixed_day"
    test_workspace.financial_month_day = 21
    await session.commit()
    await add(CreditCardBill, account_id=card.id, due_date=date(2026, 10, 28),
              total_amount=Decimal("100.00"), currency="BRL", external_id="bill-oct")
    await add(CreditCardBill, account_id=card.id, due_date=date(2026, 11, 11),
              total_amount=Decimal("150.00"), currency="BRL", external_id="bill-nov")
    await tx(card, date(2026, 11, 8), "200.00", "credit", description="Payment",
             card_credit_kind="payment", effective_date=date(2026, 11, 11))
    await tx(card, date(2026, 11, 20), "80.00", description="Purchase", effective_date=date(2026, 12, 11))

    december = await sheet(date(2026, 12, 1))

    assert [(row.amount, row.remaining) for row in december.cards.rows] == [(Decimal("80.00"), Decimal("30.00"))]


async def test_credit_from_a_sibling_card_comes_off_the_statement_that_carries_the_debt(
    session, test_workspace, shared_line, add, checking, tx, sheet
):
    """October's unpaid 100 is in November's statement of 150, and both are in
    the month keyed November. 60 paid on the other card leaves 90."""
    test_workspace.financial_month_mode = "fixed_day"
    test_workspace.financial_month_day = 21
    await session.commit()
    first, second = await shared_line()
    await add(CreditCardBill, account_id=first.id, due_date=date(2026, 10, 28),
              total_amount=Decimal("100.00"), currency="BRL", external_id="bill-oct")
    await add(CreditCardBill, account_id=first.id, due_date=date(2026, 11, 11),
              total_amount=Decimal("150.00"), currency="BRL", external_id="bill-nov")
    await tx(second, date(2026, 11, 8), "60.00", "credit", description="Payment",
             card_credit_kind="payment", effective_date=date(2026, 11, 11))

    november = await sheet(date(2026, 11, 1))

    assert sum(row.remaining for row in november.cards.rows) == Decimal("90.00")


async def test_a_statement_still_ahead_is_not_added_to_the_one_that_carries_it(
    session, test_workspace, add, sheet, monkeypatch
):
    """A card with no cycle days, months moved off weekends: the month keyed May
    2027 takes in the bills of 30 April and 31 May, and the second holds the
    first's 100."""
    test_workspace.financial_month_mode = "fixed_day"
    test_workspace.financial_month_day = 1
    test_workspace.financial_month_shift_to_banking_day = True
    await session.commit()
    card = await add(Account, name="Card", type="credit_card", balance=Decimal("0"), currency="BRL")
    await add(CreditCardBill, account_id=card.id, due_date=date(2027, 4, 30),
              total_amount=Decimal("100.00"), currency="BRL", external_id="bill-apr")
    await add(CreditCardBill, account_id=card.id, due_date=date(2027, 5, 31),
              total_amount=Decimal("150.00"), currency="BRL", external_id="bill-may")
    _set_today(monkeypatch, date(2027, 4, 15))

    may = await sheet(date(2027, 5, 1))

    assert sum(row.amount for row in may.cards.rows) == Decimal("150.00")


async def test_a_statement_published_net_of_a_sibling_payment_is_not_reduced_twice(
    session, test_workspace, shared_line, add, checking, tx, sheet
):
    """November's 90 is what is left of October's 100 after the 60 paid on the
    other card, plus 50 of purchases: all 90 are still owed."""
    test_workspace.financial_month_mode = "fixed_day"
    test_workspace.financial_month_day = 21
    await session.commit()
    first, second = await shared_line()
    await add(CreditCardBill, account_id=first.id, due_date=date(2026, 10, 28),
              total_amount=Decimal("100.00"), currency="BRL", external_id="bill-oct")
    await add(CreditCardBill, account_id=first.id, due_date=date(2026, 11, 11),
              total_amount=Decimal("90.00"), currency="BRL", external_id="bill-nov")
    await tx(first, date(2026, 10, 30), "50.00", description="Purchase", effective_date=date(2026, 11, 11))
    await tx(second, date(2026, 10, 30), "60.00", "credit", description="Payment",
             card_credit_kind="payment", effective_date=date(2026, 11, 11))

    november = await sheet(date(2026, 11, 1))

    assert sum(row.remaining for row in november.cards.rows) == Decimal("90.00")


@pytest.mark.parametrize("abroad", [False, True], ids=["ignored_purchase", "another_currency"])
async def test_a_net_statement_stays_net_whatever_its_purchases_are(
    session, test_workspace, shared_line, add, checking, tx, sheet, abroad
):
    """November's 130 is October's 100 and 50 of purchases, less 20 paid on the
    other card. All 130 are still owed, whether the purchases are ignored in
    reports or the account is in another currency than its statements."""
    test_workspace.financial_month_mode = "fixed_day"
    test_workspace.financial_month_day = 21
    await session.commit()
    first, second = await shared_line()
    if abroad:
        first.currency = second.currency = "USD"
        await session.commit()
        # The other card's own statement, so what was paid beyond it is in BRL.
        await add(CreditCardBill, account_id=second.id, due_date=date(2026, 10, 28),
                  total_amount=Decimal("5.00"), currency="BRL", external_id="bill-oct-2")
    await add(CreditCardBill, account_id=first.id, due_date=date(2026, 10, 28),
              total_amount=Decimal("100.00"), currency="BRL", external_id="bill-oct")
    await add(CreditCardBill, account_id=first.id, due_date=date(2026, 11, 11),
              total_amount=Decimal("130.00"), currency="BRL", external_id="bill-nov")
    extra = {"amount_account": Decimal("10.00")} if abroad else {"is_ignored": True}
    await tx(first, date(2026, 10, 30), "50.00", description="Purchase",
             effective_date=date(2026, 11, 11), **extra)
    await tx(second, date(2026, 10, 30), "25.00" if abroad else "20.00", "credit", description="Payment",
             card_credit_kind="payment", effective_date=date(2026, 11, 11),
             **({"amount_account": Decimal("5.00")} if abroad else {}))

    november = await sheet(date(2026, 11, 1))

    assert sum(row.remaining for row in november.cards.rows) == Decimal("130.00")


@pytest.mark.parametrize("beside_usd", [False, True], ids=["alone", "beside_a_usd_statement"])
async def test_a_gross_statement_in_another_currency_takes_the_sibling_payment(
    session, test_workspace, shared_line, add, checking, tx, sheet, beside_usd
):
    """November's 150 holds October's 100 beside 50 of purchases, in the
    statement's currency, so the 20 paid on the other card is still to come off."""
    test_workspace.financial_month_mode = "fixed_day"
    test_workspace.financial_month_day = 21
    await session.commit()
    first, second = await shared_line()
    first.currency = second.currency = "USD"
    await session.commit()
    await add(CreditCardBill, account_id=second.id, due_date=date(2026, 10, 28),
              total_amount=Decimal("5.00"), currency="BRL", external_id="bill-oct-2")
    await add(CreditCardBill, account_id=first.id, due_date=date(2026, 10, 28),
              total_amount=Decimal("100.00"), currency="BRL", external_id="bill-oct")
    await add(CreditCardBill, account_id=first.id, due_date=date(2026, 11, 11),
              total_amount=Decimal("150.00"), currency="BRL", external_id="bill-nov")
    await tx(first, date(2026, 10, 30), "50.00", description="Purchase",
             effective_date=date(2026, 11, 11), amount_account=Decimal("10.00"))
    await tx(second, date(2026, 10, 30), "25.00", "credit", description="Payment",
             card_credit_kind="payment", effective_date=date(2026, 11, 11),
             amount_account=Decimal("5.00"))
    if beside_usd:
        usd = await add(CreditCardBill, account_id=first.id, due_date=date(2026, 11, 12),
                        total_amount=Decimal("5.00"), currency="USD", external_id="bill-nov-usd")
        await tx(first, date(2026, 10, 30), "5.00", description="Abroad", currency="USD",
                 effective_date=date(2026, 11, 12), bill_id=usd.id)

    november = await sheet(date(2026, 11, 1))

    brl = [row for row in november.cards.rows if row.date != date(2026, 11, 12)]  # the USD one
    assert sum(row.remaining for row in brl) == Decimal("130.00")


async def test_a_purchase_with_no_conversion_is_no_proof_of_a_gross_statement(
    session, test_workspace, shared_line, add, checking, tx, sheet
):
    """What November's USD 10 was billed as is unknown: read as zero, the net
    130 would pass as gross and take the 20 paid on the other card again."""
    test_workspace.financial_month_mode = "fixed_day"
    test_workspace.financial_month_day = 21
    await session.commit()
    first, second = await shared_line()
    await add(CreditCardBill, account_id=first.id, due_date=date(2026, 10, 28),
              total_amount=Decimal("100.00"), currency="BRL", external_id="bill-oct")
    await add(CreditCardBill, account_id=first.id, due_date=date(2026, 11, 11),
              total_amount=Decimal("130.00"), currency="BRL", external_id="bill-nov")
    await tx(first, date(2026, 10, 30), "10.00", description="Abroad", currency="USD",
             effective_date=date(2026, 11, 11), amount_account=None)
    await tx(second, date(2026, 10, 30), "20.00", "credit", description="Payment",
             card_credit_kind="payment", effective_date=date(2026, 11, 11))

    november = await sheet(date(2026, 11, 1))

    assert sum(row.remaining for row in november.cards.rows) == Decimal("130.00")
