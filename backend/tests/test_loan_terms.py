import uuid
from datetime import date
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember
from app.services.loan_schedule import add_months

TERMS = {
    "loan_kind": "personal",
    "loan_original_amount": 10000,
    "loan_interest_rate": 1,
    "loan_rate_period": "monthly",
    "loan_term_months": 12,
    "loan_amortization": "price",
}


def _first_payment(months_ago: int) -> str:
    return add_months(app_today().replace(day=1), -months_ago).replace(day=10).isoformat()


async def _loan(client: AsyncClient, headers: dict, **overrides) -> dict:
    body = {
        "name": "Personal loan",
        "type": "loan",
        "balance": 10000,
        "loan_first_payment_date": _first_payment(0),
        **TERMS,
        **overrides,
    }
    response = await client.post("/api/accounts", headers=headers, json=body)
    assert response.status_code == 201, response.text
    return response.json()


@pytest.mark.asyncio
async def test_a_loan_keeps_its_contract_terms(client: AsyncClient, auth_headers):
    loan = await _loan(client, auth_headers)

    fetched = (await client.get(f"/api/accounts/{loan['id']}", headers=auth_headers)).json()

    assert fetched["loan_kind"] == "personal"
    assert fetched["loan_original_amount"] == 10000
    assert fetched["loan_interest_rate"] == 1
    assert fetched["loan_rate_period"] == "monthly"
    assert fetched["loan_term_months"] == 12
    assert fetched["loan_amortization"] == "price"


@pytest.mark.asyncio
async def test_the_schedule_follows_the_contract(client: AsyncClient, auth_headers):
    loan = await _loan(client, auth_headers)

    schedule = await client.get(f"/api/accounts/{loan['id']}/loan-schedule", headers=auth_headers)

    assert schedule.status_code == 200, schedule.text
    body = schedule.json()
    assert body["configured"] is True
    assert body["monthly_payment"] == 888.49
    assert len(body["installments"]) == 12
    assert body["installments"][-1]["balance"] == 0
    assert body["current_debt"] == 10000
    assert body["paid_off"] is False


@pytest.mark.asyncio
async def test_a_payment_beyond_the_contract_puts_the_loan_ahead(client: AsyncClient, auth_headers):
    loan = await _loan(client, auth_headers, loan_first_payment_date=_first_payment(-1))
    checking = (
        await client.post(
            "/api/accounts",
            headers=auth_headers,
            json={"name": "Checking", "type": "checking", "balance": 5000},
        )
    ).json()
    paid = await client.post(
        "/api/transactions/transfer",
        headers=auth_headers,
        json={
            "from_account_id": checking["id"],
            "to_account_id": loan["id"],
            "amount": 3000,
            "date": app_today().isoformat(),
            "description": "Extra payment",
        },
    )
    assert paid.status_code == 201, paid.text

    body = (await client.get(f"/api/accounts/{loan['id']}/loan-schedule", headers=auth_headers)).json()

    # Nothing is due yet, so the contract still expects the full 10,000.
    assert body["current_debt"] == 7000
    assert body["scheduled_balance"] == 10000
    assert body["ahead_by"] == 3000
    assert body["projected_payoff_date"] < body["payoff_date"]


@pytest.mark.asyncio
async def test_an_incomplete_contract_lists_what_is_missing(client: AsyncClient, auth_headers):
    loan = await _loan(client, auth_headers, loan_term_months=None, loan_interest_rate=None)

    body = (await client.get(f"/api/accounts/{loan['id']}/loan-schedule", headers=auth_headers)).json()

    assert body["configured"] is False
    assert set(body["missing"]) == {"loan_term_months", "loan_interest_rate"}
    assert body["installments"] == []


@pytest.mark.asyncio
async def test_terms_are_only_kept_on_loans(client: AsyncClient, auth_headers):
    checking = await client.post(
        "/api/accounts",
        headers=auth_headers,
        json={"name": "Checking", "type": "checking", "balance": 100, **TERMS},
    )
    loan = await _loan(client, auth_headers)
    retyped = await client.patch(
        f"/api/accounts/{loan['id']}", headers=auth_headers, json={"type": "checking"}
    )

    assert checking.status_code == 201, checking.text
    assert checking.json()["loan_kind"] is None
    assert retyped.status_code == 200, retyped.text
    assert retyped.json()["loan_term_months"] is None
    assert retyped.json()["loan_amortization"] is None
    schedule = await client.get(f"/api/accounts/{checking.json()['id']}/loan-schedule", headers=auth_headers)
    assert schedule.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,value",
    [
        ("loan_interest_rate", 150),
        ("loan_term_months", 0),
        ("loan_term_months", 601),
        ("loan_original_amount", -1),
        ("loan_kind", "boat"),
        ("loan_rate_period", "weekly"),
        ("loan_amortization", "german"),
    ],
)
async def test_invalid_terms_are_rejected(client: AsyncClient, auth_headers, field: str, value):
    response = await client.post(
        "/api/accounts",
        headers=auth_headers,
        json={"name": "Loan", "type": "loan", "balance": 1000, **TERMS, field: value},
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_terms_can_be_edited(client: AsyncClient, auth_headers):
    loan = await _loan(client, auth_headers)

    updated = await client.patch(
        f"/api/accounts/{loan['id']}",
        headers=auth_headers,
        json={"loan_amortization": "sac", "loan_first_payment_date": date(2026, 3, 5).isoformat()},
    )

    assert updated.status_code == 200, updated.text
    assert updated.json()["loan_amortization"] == "sac"
    assert updated.json()["loan_first_payment_date"] == "2026-03-05"
    assert updated.json()["loan_term_months"] == 12


@pytest.mark.asyncio
async def test_the_schedule_of_another_workspace_is_not_found(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
):
    other = Workspace(id=uuid.uuid4(), name="Other household", kind="personal", created_by_user_id=test_user.id)
    session.add(other)
    await session.flush()
    session.add(WorkspaceMember(id=uuid.uuid4(), workspace_id=other.id, user_id=test_user.id, role="owner"))
    await session.commit()
    loan = await _loan(client, {**auth_headers, "X-Workspace-Id": str(other.id)})

    from_default = await client.get(f"/api/accounts/{loan['id']}/loan-schedule", headers=auth_headers)
    from_owner = await client.get(
        f"/api/accounts/{loan['id']}/loan-schedule",
        headers={**auth_headers, "X-Workspace-Id": str(other.id)},
    )

    assert from_default.status_code == 404
    assert from_owner.status_code == 200


@pytest.mark.asyncio
async def test_a_loan_keeps_its_readjustments_oldest_first(client: AsyncClient, auth_headers):
    loan = await _loan(client, auth_headers)

    response = await client.patch(
        f"/api/accounts/{loan['id']}",
        headers=auth_headers,
        json={
            "loan_readjustments": [
                {"date": "2027-06-15", "percent": "4.72"},
                {"date": "2026-06-15", "percent": "-0.5"},
            ]
        },
    )

    assert response.status_code == 200, response.text
    assert response.json()["loan_readjustments"] == [
        {"date": "2026-06-15", "percent": -0.5},
        {"date": "2027-06-15", "percent": 4.72},
    ]


@pytest.mark.asyncio
async def test_the_schedule_follows_the_readjustments(client: AsyncClient, auth_headers):
    first_payment = date.fromisoformat(_first_payment(0))
    loan = await _loan(
        client,
        auth_headers,
        loan_readjustments=[{"date": add_months(first_payment, 6).isoformat(), "percent": 5}],
    )

    body = (await client.get(f"/api/accounts/{loan['id']}/loan-schedule", headers=auth_headers)).json()

    installments = body["installments"]
    assert installments[5]["readjusted_by"] is None
    assert installments[6]["readjusted_by"] == 5
    assert installments[6]["payment"] == 932.91
    assert installments[-1]["balance"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "readjustments",
    [
        [{"date": "2026-06-15", "percent": 1}, {"date": "2026-06-15", "percent": 2}],
        [{"date": "2026-06-15", "percent": -100}],
        [{"date": "2026-06-15", "percent": 101}],
    ],
)
async def test_invalid_readjustments_are_refused(client: AsyncClient, auth_headers, readjustments):
    loan = await _loan(client, auth_headers)

    response = await client.patch(
        f"/api/accounts/{loan['id']}", headers=auth_headers, json={"loan_readjustments": readjustments}
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_readjustments_are_cleared_when_the_account_stops_being_a_loan(client: AsyncClient, auth_headers):
    loan = await _loan(client, auth_headers, balance=0, loan_readjustments=[{"date": "2026-06-15", "percent": 3}])

    response = await client.patch(f"/api/accounts/{loan['id']}", headers=auth_headers, json={"type": "checking"})

    assert response.status_code == 200, response.text
    assert response.json()["loan_readjustments"] is None


@pytest.mark.asyncio
async def test_the_schedule_projects_the_next_payment_on_the_real_balance(client: AsyncClient, auth_headers):
    # Half the contract amount is owed: the loan is far ahead of its contract.
    loan = await _loan(client, auth_headers, balance=5000, loan_first_payment_date=_first_payment(-1))

    body = (await client.get(f"/api/accounts/{loan['id']}/loan-schedule", headers=auth_headers)).json()

    assert body["next_payment"]["interest"] == 100
    assert body["projected_next_payment"]["interest"] == 50
    assert body["projected_next_payment"]["payment"] == 888.49
    assert body["remaining_payments"] == 12
    assert body["projected_remaining_payments"] == 6
    assert len(body["projected_installments"]) == 6
    assert body["projected_installments"][0] == body["projected_next_payment"]
    assert body["projected_installments"][-1]["balance"] == 0


@pytest.mark.asyncio
async def test_creating_a_loan_with_past_balance_date_can_generate_past_principal_payments(
    client: AsyncClient, auth_headers
):
    first_payment = add_months(app_today().replace(day=1), -3).replace(day=1)
    balance_date = add_months(first_payment, -1)

    loan = await _loan(
        client,
        auth_headers,
        balance=10000,
        balance_date=balance_date.isoformat(),
        loan_first_payment_date=first_payment.isoformat(),
        generate_past_payments=True,
    )

    txs = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": loan["id"], "limit": 50},
        )
    ).json()["items"]
    generated = [tx for tx in txs if tx["source"] == "loan_generated"]

    # Four installments fell on the 1st of months -3, -2, -1, and 0 (all <= today).
    assert len(generated) == 4
    assert all(tx["type"] == "credit" for tx in generated)
    assert all(tx["exclude_from_pnl"] is True for tx in generated)
    assert sorted(tx["date"] for tx in generated) == [
        add_months(first_payment, i).isoformat() for i in range(4)
    ]

    schedule = (await client.get(f"/api/accounts/{loan['id']}/loan-schedule", headers=auth_headers)).json()
    expected_debt = round(10000 - sum(float(tx["amount"]) for tx in generated), 2)
    assert schedule["current_debt"] == expected_debt
    # Installment 4's scheduled ending balance matches the walked-down ledger balance.
    assert schedule["current_debt"] == schedule["installments"][3]["balance"]


@pytest.mark.asyncio
async def test_past_payments_are_not_generated_unless_opted_in(client: AsyncClient, auth_headers):
    first_payment = add_months(app_today().replace(day=1), -2).replace(day=1)
    balance_date = add_months(first_payment, -1)

    loan = await _loan(
        client,
        auth_headers,
        balance=10000,
        balance_date=balance_date.isoformat(),
        loan_first_payment_date=first_payment.isoformat(),
    )

    txs = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": loan["id"], "limit": 50},
        )
    ).json()["items"]
    assert [tx for tx in txs if tx["source"] == "loan_generated"] == []

    schedule = (await client.get(f"/api/accounts/{loan['id']}/loan-schedule", headers=auth_headers)).json()
    assert schedule["current_debt"] == 10000


@pytest.mark.asyncio
async def test_generated_past_payments_project_from_entered_balance_and_stop_at_zero(
    client: AsyncClient, auth_headers
):
    first_payment = add_months(app_today().replace(day=1), -5).replace(day=1)
    balance_date = add_months(first_payment, -1)

    loan = await _loan(
        client,
        auth_headers,
        balance=1500,
        balance_date=balance_date.isoformat(),
        loan_first_payment_date=first_payment.isoformat(),
        generate_past_payments=True,
    )

    txs = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": loan["id"], "limit": 50},
        )
    ).json()["items"]
    generated = [tx for tx in txs if tx["source"] == "loan_generated"]

    # 1,500 is paid off in 2 installments even though 6 due dates have passed.
    assert len(generated) == 2
    assert round(sum(float(tx["amount"]) for tx in generated), 2) == 1500.00
    schedule = (await client.get(f"/api/accounts/{loan['id']}/loan-schedule", headers=auth_headers)).json()
    assert schedule["current_debt"] == 0
    assert schedule["paid_off"] is True


@pytest.mark.asyncio
async def test_generate_past_payments_is_ignored_without_complete_terms(client: AsyncClient, auth_headers):
    balance_date = add_months(app_today().replace(day=1), -3)
    loan = await _loan(
        client,
        auth_headers,
        balance=10000,
        balance_date=balance_date.isoformat(),
        loan_interest_rate=None,
        generate_past_payments=True,
    )

    txs = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": loan["id"], "limit": 50},
        )
    ).json()["items"]
    assert [tx for tx in txs if tx["source"] == "loan_generated"] == []


@pytest.mark.asyncio
async def test_past_payments_with_paying_account_record_mortgage_expenses_and_breakdowns(
    client: AsyncClient, auth_headers
):
    first_payment = add_months(app_today().replace(day=1), -2).replace(day=1)
    balance_date = add_months(first_payment, -1)
    checking = (
        await client.post(
            "/api/accounts",
            headers=auth_headers,
            json={
                "name": "Checking",
                "type": "checking",
                "balance": 10000,
                "balance_date": balance_date.isoformat(),
                "currency": "USD",
            },
        )
    ).json()
    mortgage_cat = (
        await client.post(
            "/api/categories",
            headers=auth_headers,
            json={"name": "Mortgage", "icon": "home", "color": "#3b82f6"},
        )
    ).json()

    loan = await _loan(
        client,
        auth_headers,
        name="Home mortgage",
        balance=10000,
        balance_date=balance_date.isoformat(),
        currency="USD",
        loan_first_payment_date=first_payment.isoformat(),
        generate_past_payments=True,
        past_payments_account_id=checking["id"],
        past_payments_category_id=mortgage_cat["id"],
    )

    checking_txs = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": checking["id"], "limit": 50},
        )
    ).json()["items"]
    expenses = sorted(
        [tx for tx in checking_txs if tx["source"] == "loan_generated"],
        key=lambda tx: tx["date"],
    )
    # get_transactions stays as on main: principal repayments remain visible in
    # the unfiltered list, combined filter, loan filter, search, and CSV export.
    all_txs = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"limit": 50},
        )
    ).json()["items"]
    assert len([tx for tx in all_txs if tx["source"] == "mortgage_principal"]) == 3

    search_txs = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"q": "Principal", "limit": 50},
        )
    ).json()["items"]
    assert len([tx for tx in search_txs if tx["source"] == "mortgage_principal"]) == 3

    # Filtering by the loan account keeps principal repayments visible in BOTH
    # the transactions list and CSV export (even without include_opening_balance).
    loan_list = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": loan["id"], "limit": 50},
        )
    ).json()["items"]
    assert len([tx for tx in loan_list if tx["source"] == "mortgage_principal"]) == 3

    loan_csv = await client.get(
        "/api/transactions/export",
        headers=auth_headers,
        params={"account_id": loan["id"]},
    )
    assert loan_csv.status_code == 200
    assert "Principal repayment:" in loan_csv.text

    all_csv = await client.get(
        "/api/transactions/export",
        headers=auth_headers,
    )
    assert all_csv.status_code == 200
    assert all_csv.text.count("Principal repayment:") == 3

    both_list = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params=[("account_ids", loan["id"]), ("account_ids", checking["id"]), ("limit", "50")],
        )
    ).json()["items"]
    assert len([tx for tx in both_list if tx["source"] == "mortgage_principal"]) == 3

    # The loan account's ledger view (include_opening_balance=true) still keeps
    # the principal repayments so the debt balance walks down accurately.
    loan_txs = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": loan["id"], "include_opening_balance": True, "limit": 50},
        )
    ).json()["items"]
    principals = [tx for tx in loan_txs if tx["source"] == "mortgage_principal"]

    # Three installments fell on the 1st of months -2, -1, and 0.
    assert len(expenses) == 3
    assert all(tx["type"] == "debit" for tx in expenses)
    assert all(tx["exclude_from_pnl"] is False for tx in expenses)
    assert all(tx["category_id"] == mortgage_cat["id"] for tx in expenses)
    assert all(float(tx["amount"]) == 888.49 for tx in expenses)

    assert len(principals) == 3
    assert all(tx["type"] == "credit" for tx in principals)
    assert all(tx["exclude_from_pnl"] is True for tx in principals)

    # First expense carries the linked mortgage breakdown (principal + interest).
    breakdown = (
        await client.get(f"/api/mortgage-payments/{expenses[0]['id']}", headers=auth_headers)
    ).json()
    assert breakdown["principal_total"] == 788.49
    assert breakdown["interest_total"] == 100.00
    assert breakdown["allocations"][0]["loan_account_id"] == loan["id"]

    # Loan debt walked down by the three principal payments; checking dropped by 3 * 888.49.
    schedule = (await client.get(f"/api/accounts/{loan['id']}/loan-schedule", headers=auth_headers)).json()
    assert schedule["current_debt"] == schedule["installments"][2]["balance"]
    fetched_checking = (
        await client.get(f"/api/accounts/{checking['id']}", headers=auth_headers)
    ).json()
    assert fetched_checking["current_balance"] == round(10000 - 3 * 888.49, 2)

    # Loan account summary stays as it was: the expense lives on the paying account.
    today = app_today()
    loan_summary = (
        await client.get(
            f"/api/accounts/{loan['id']}/summary",
            headers=auth_headers,
            params={"from": today.replace(day=1).isoformat(), "to": today.isoformat()},
        )
    ).json()
    assert loan_summary["monthly_expenses"] == 0.0
    assert loan_summary["monthly_income"] == 0.0


@pytest.mark.asyncio
async def test_past_payment_targets_are_validated(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    from app.models.account import Account
    from app.models.bank_connection import BankConnection

    other_loan = await _loan(client, auth_headers, name="Other loan")
    credit_card = (
        await client.post(
            "/api/accounts",
            headers=auth_headers,
            json={"name": "Visa", "type": "credit_card", "balance": 0, "currency": "USD"},
        )
    ).json()
    conn = BankConnection(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        provider="simplefin",
        external_id="ext-1",
        institution_name="Bank",
        credentials={"token": "fake"},
        status="active",
    )
    connected_checking = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        connection_id=conn.id,
        name="Synced checking",
        type="checking",
        balance=5000,
        currency="USD",
    )
    session.add_all([conn, connected_checking])
    await session.commit()

    eur_checking = (
        await client.post(
            "/api/accounts",
            headers=auth_headers,
            json={"name": "Euro checking", "type": "checking", "balance": 5000, "currency": "EUR"},
        )
    ).json()
    ignored_cat = (
        await client.post(
            "/api/categories",
            headers=auth_headers,
            json={"name": "Ignored", "icon": "eye-off", "color": "#64748b", "is_ignored": True},
        )
    ).json()
    balance_date = add_months(app_today().replace(day=1), -2).isoformat()
    base = {
        "name": "Mortgage",
        "type": "loan",
        "balance": 10000,
        "balance_date": balance_date,
        "currency": "USD",
        "loan_first_payment_date": _first_payment(1),
        "generate_past_payments": True,
        **TERMS,
    }

    loan_as_payer = await client.post(
        "/api/accounts",
        headers=auth_headers,
        json={**base, "past_payments_account_id": other_loan["id"]},
    )
    card_as_payer = await client.post(
        "/api/accounts",
        headers=auth_headers,
        json={**base, "past_payments_account_id": credit_card["id"]},
    )
    connected_as_payer = await client.post(
        "/api/accounts",
        headers=auth_headers,
        json={**base, "past_payments_account_id": str(connected_checking.id)},
    )
    wrong_currency = await client.post(
        "/api/accounts",
        headers=auth_headers,
        json={**base, "past_payments_account_id": eur_checking["id"]},
    )
    unknown_payer = await client.post(
        "/api/accounts",
        headers=auth_headers,
        json={**base, "past_payments_account_id": str(uuid.uuid4())},
    )
    ignored_category = await client.post(
        "/api/accounts",
        headers=auth_headers,
        json={**base, "past_payments_category_id": ignored_cat["id"]},
    )

    assert loan_as_payer.status_code == 400
    assert card_as_payer.status_code == 400
    assert connected_as_payer.status_code == 400
    assert wrong_currency.status_code == 400
    assert unknown_payer.status_code == 400
    assert ignored_category.status_code == 400

    both_payer_modes = await client.post(
        "/api/accounts",
        headers=auth_headers,
        json={
            **base,
            "create_past_payments_account": True,
            "past_payments_account_id": str(uuid.uuid4()),
        },
    )
    assert both_payer_modes.status_code == 400


@pytest.mark.asyncio
async def test_creating_a_loan_can_auto_create_checking_account_for_past_mortgage_expenses(
    client: AsyncClient, auth_headers
):
    first_payment = add_months(app_today().replace(day=1), -2).replace(day=1)
    balance_date = add_months(first_payment, -1)
    mortgage_cat = (
        await client.post(
            "/api/categories",
            headers=auth_headers,
            json={"name": "Mortgage", "icon": "home", "color": "#3b82f6"},
        )
    ).json()

    loan = await _loan(
        client,
        auth_headers,
        name="Home mortgage",
        balance=10000,
        balance_date=balance_date.isoformat(),
        currency="USD",
        loan_first_payment_date=first_payment.isoformat(),
        generate_past_payments=True,
        create_past_payments_account=True,
        past_payments_account_name="Mortgage Payments",
        past_payments_category_id=mortgage_cat["id"],
    )

    all_accounts = (await client.get("/api/accounts", headers=auth_headers)).json()
    payer = next(acc for acc in all_accounts if acc["name"] == "Mortgage Payments")
    assert payer["type"] == "checking"
    assert payer["currency"] == "USD"
    # Opening balance equals total generated payments so the account ends at 0
    # and today's net worth does not drop by past payments.
    assert payer["current_balance"] == 0.0
    assert payer["balance_date"] == balance_date.isoformat()

    payer_txs = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": payer["id"], "limit": 50},
        )
    ).json()["items"]
    assert len(payer_txs) == 3
    assert all(tx["type"] == "debit" for tx in payer_txs)
    assert all(tx["is_paid"] is True for tx in payer_txs)
    assert all(tx["exclude_from_pnl"] is False for tx in payer_txs)
    assert all(tx["category_id"] == mortgage_cat["id"] for tx in payer_txs)
    assert all(float(tx["amount"]) == 888.49 for tx in payer_txs)

    # Reports pick up the generated interest + principal mortgage expenses on the payer.
    today = app_today()
    payer_summary = (
        await client.get(
            f"/api/accounts/{payer['id']}/summary",
            headers=auth_headers,
            params={"from": today.replace(day=1).isoformat(), "to": today.isoformat()},
        )
    ).json()
    assert payer_summary["monthly_expenses"] == 888.49

    loan_summary = (
        await client.get(
            f"/api/accounts/{loan['id']}/summary",
            headers=auth_headers,
            params={"from": today.replace(day=1).isoformat(), "to": today.isoformat()},
        )
    ).json()
    assert loan_summary["monthly_expenses"] == 0.0

    schedule = (await client.get(f"/api/accounts/{loan['id']}/loan-schedule", headers=auth_headers)).json()
    assert schedule["current_debt"] == schedule["installments"][2]["balance"]


@pytest.mark.asyncio
async def test_generated_mortgage_expenses_default_to_housing_category_when_omitted(
    client: AsyncClient, auth_headers
):
    first_payment = add_months(app_today().replace(day=1), -1).replace(day=1)
    balance_date = add_months(first_payment, -1)
    housing_cat = (
        await client.post(
            "/api/categories",
            headers=auth_headers,
            json={"name": "Housing", "icon": "house", "color": "#8B5CF6"},
        )
    ).json()

    await _loan(
        client,
        auth_headers,
        name="Condo loan",
        balance=10000,
        balance_date=balance_date.isoformat(),
        currency="USD",
        loan_first_payment_date=first_payment.isoformat(),
        generate_past_payments=True,
        create_past_payments_account=True,
        past_payments_account_name="Condo Payments",
    )

    all_accounts = (await client.get("/api/accounts", headers=auth_headers)).json()
    payer = next(acc for acc in all_accounts if acc["name"] == "Condo Payments")
    payer_txs = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": payer["id"], "limit": 50},
        )
    ).json()["items"]
    assert len(payer_txs) == 2
    assert all(tx["category_id"] == housing_cat["id"] for tx in payer_txs)

    # Explicit null keeps expenses uncategorized instead of forcing Housing.
    await _loan(
        client,
        auth_headers,
        name="Uncategorized loan",
        balance=10000,
        balance_date=balance_date.isoformat(),
        currency="USD",
        loan_first_payment_date=first_payment.isoformat(),
        generate_past_payments=True,
        create_past_payments_account=True,
        past_payments_account_name="Uncategorized Payments",
        past_payments_category_id=None,
        confirm_duplicate_loan=True,
    )
    all_accounts = (await client.get("/api/accounts", headers=auth_headers)).json()
    uncat_payer = next(acc for acc in all_accounts if acc["name"] == "Uncategorized Payments")
    uncat_txs = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": uncat_payer["id"], "limit": 50},
        )
    ).json()["items"]
    assert len(uncat_txs) == 2
    assert all(tx["category_id"] is None for tx in uncat_txs)


def _freeze_today(monkeypatch: pytest.MonkeyPatch, fixed_today: date) -> None:
    for target in (
        "app.core.app_clock.app_today",
        "app.api.accounts.app_today",
        "app.services.account_service.app_today",
        "app.services.transaction_service.app_today",
    ):
        monkeypatch.setattr(target, lambda: fixed_today)


@pytest.mark.asyncio
async def test_indexed_loan_past_payments_post_readjustments_and_match_scheduled_balance(
    client: AsyncClient, auth_headers, monkeypatch: pytest.MonkeyPatch
):
    # Freeze clock to a mid-month date so installment 4 (due on the 1st) is
    # strictly in the past for `summarize` regardless of when tests run.
    _freeze_today(monkeypatch, date(2026, 4, 25))
    first_payment = date(2026, 1, 1)
    balance_date = date(2025, 12, 1)
    inflation_date = date(2026, 2, 1)  # before installment 2
    deflation_date = date(2026, 3, 1)  # before installment 3
    in_force_date = date(2026, 4, 15)  # after installment 4 (due Apr 1), before installment 5

    loan = await _loan(
        client,
        auth_headers,
        name="Indexed mortgage",
        balance=10000,
        balance_date=balance_date.isoformat(),
        currency="USD",
        loan_first_payment_date=first_payment.isoformat(),
        loan_readjustments=[
            {"date": inflation_date.isoformat(), "percent": 10},
            {"date": deflation_date.isoformat(), "percent": -5},
            {"date": in_force_date.isoformat(), "percent": 2},
        ],
        generate_past_payments=True,
        create_past_payments_account=True,
    )

    schedule = (
        await client.get(f"/api/accounts/{loan['id']}/loan-schedule", headers=auth_headers)
    ).json()
    # With inflation, deflation, and an in-force mid-month readjustment all posted,
    # the loan's ledger debt matches the contract's scheduled balance to the cent.
    assert schedule["current_debt"] == schedule["scheduled_balance"]
    assert schedule["ahead_by"] == 0

    # Generated readjustments stay out of P&L so inflation increases are not
    # double-counted in reports alongside the full installment expenses.
    loan_txs = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": loan["id"], "limit": 50},
        )
    ).json()["items"]
    readjustments = [tx for tx in loan_txs if tx["source"] == "loan_generated"]
    assert len(readjustments) == 3
    assert all(tx["is_paid"] is True for tx in readjustments)
    assert all(tx["exclude_from_pnl"] is True for tx in readjustments)
    principals = [tx for tx in loan_txs if tx["source"] == "mortgage_principal"]
    assert len(principals) == 4
    assert all(tx["is_paid"] is True for tx in principals)


@pytest.mark.asyncio
async def test_existing_paying_account_skips_payments_on_or_before_its_opening_balance_date(
    client: AsyncClient, auth_headers
):
    first_payment = add_months(app_today().replace(day=1), -2).replace(day=1)
    loan_balance_date = add_months(first_payment, -1)
    # Checking opened on installment 2's due date: installments 1 and 2 are
    # already reflected in its opening balance, so only installment 3 posts to it.
    checking_opening_date = add_months(first_payment, 1)
    checking = (
        await client.post(
            "/api/accounts",
            headers=auth_headers,
            json={
                "name": "Checking",
                "type": "checking",
                "balance": 5000,
                "balance_date": checking_opening_date.isoformat(),
                "currency": "USD",
            },
        )
    ).json()

    loan = await _loan(
        client,
        auth_headers,
        name="Home mortgage",
        balance=10000,
        balance_date=loan_balance_date.isoformat(),
        currency="USD",
        loan_first_payment_date=first_payment.isoformat(),
        generate_past_payments=True,
        past_payments_account_id=checking["id"],
    )

    checking_txs = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": checking["id"], "limit": 50},
        )
    ).json()["items"]
    assert len(checking_txs) == 1
    assert checking_txs[0]["date"] == add_months(first_payment, 2).isoformat()
    fetched_checking = (
        await client.get(f"/api/accounts/{checking['id']}", headers=auth_headers)
    ).json()
    assert fetched_checking["current_balance"] == round(5000 - 888.49, 2)

    # All 3 principal reductions still walked down the loan's debt.
    schedule = (
        await client.get(f"/api/accounts/{loan['id']}/loan-schedule", headers=auth_headers)
    ).json()
    assert schedule["current_debt"] == schedule["installments"][2]["balance"]


@pytest.mark.asyncio
async def test_generated_loan_payment_text_uses_user_language(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
):
    test_user.preferences = {**(test_user.preferences or {}), "language": "fr"}
    await session.commit()

    first_payment = add_months(app_today().replace(day=1), -1).replace(day=1)
    balance_date = add_months(first_payment, -1)
    loan = await _loan(
        client,
        auth_headers,
        name="Prêt immobilier",
        balance=10000,
        balance_date=balance_date.isoformat(),
        currency="EUR",
        loan_first_payment_date=first_payment.isoformat(),
        loan_readjustments=[{"date": first_payment.isoformat(), "percent": 5}],
        generate_past_payments=True,
        create_past_payments_account=True,
    )

    all_accounts = (await client.get("/api/accounts", headers=auth_headers)).json()
    payer = next(acc for acc in all_accounts if acc["type"] == "checking")
    assert payer["name"] == "Prêt immobilier — Paiements"

    payer_txs = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": payer["id"], "limit": 50},
        )
    ).json()["items"]
    assert any(tx["description"] == "Prêt immobilier — Échéance #1" for tx in payer_txs)

    loan_txs = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": loan["id"], "limit": 50},
        )
    ).json()["items"]
    assert any(
        tx["description"] == "Réajustement du prêt (échéance #1)" for tx in loan_txs
    )


@pytest.mark.asyncio
async def test_multiple_readjustments_between_installments_post_on_their_own_dates(
    client: AsyncClient, auth_headers, monkeypatch: pytest.MonkeyPatch
):
    _freeze_today(monkeypatch, date(2026, 3, 25))
    first_payment = date(2026, 1, 10)
    balance_date = date(2026, 1, 1)
    adj1_date = date(2026, 1, 15)
    adj2_date = date(2026, 1, 20)
    # Also test two in-force readjustments before the next upcoming installment (Apr 10).
    in_force_1 = date(2026, 3, 15)
    in_force_2 = date(2026, 3, 20)
    readjustments = [
        {"date": adj1_date.isoformat(), "percent": 10},
        {"date": adj2_date.isoformat(), "percent": -10},
        {"date": in_force_1.isoformat(), "percent": 10},
        {"date": in_force_2.isoformat(), "percent": -10},
    ]

    loan = await _loan(
        client,
        auth_headers,
        name="Multi-indexed SAC",
        balance=1200,
        balance_date=balance_date.isoformat(),
        currency="USD",
        loan_original_amount=1200,
        loan_interest_rate=0,
        loan_rate_period="monthly",
        loan_term_months=12,
        loan_amortization="sac",
        loan_first_payment_date=first_payment.isoformat(),
        loan_readjustments=readjustments,
        generate_past_payments=True,
        create_past_payments_account=True,
    )

    # Check the running balance on Jan 16 (day after +10%, before -10%):
    # 1,200 - 100 (installment 1 on day 10) + 110 (+10% on day 15) = 1,210 debt (-1210).
    day_16 = first_payment.replace(day=16)
    running = (
        await client.get(
            f"/api/accounts/{loan['id']}/running-balance",
            headers=auth_headers,
            params={"from": balance_date.isoformat(), "to": adj2_date.isoformat()},
        )
    ).json()
    by_day = {point["date"]: point["balance"] for point in running}
    assert by_day[day_16.isoformat()] == -1210.0
    assert by_day[adj2_date.isoformat()] == -1089.0

    # Final ledger debt matches the contract's scheduled balance to the cent.
    schedule = (
        await client.get(f"/api/accounts/{loan['id']}/loan-schedule", headers=auth_headers)
    ).json()
    assert schedule["current_debt"] == schedule["scheduled_balance"]
    assert schedule["ahead_by"] == 0


@pytest.mark.asyncio
async def test_calendar_keeps_forecast_principal_visible_when_payer_account_is_closed(
    client: AsyncClient, auth_headers
):
    today = app_today()
    future_date = add_months(today.replace(day=1), 1).replace(day=15)
    checking = (
        await client.post(
            "/api/accounts",
            headers=auth_headers,
            json={
                "name": "Closed Payer",
                "type": "checking",
                "balance": 5000,
                "balance_date": today.isoformat(),
                "currency": "USD",
            },
        )
    ).json()
    loan = await _loan(
        client,
        auth_headers,
        name="Open Loan",
        balance=10000,
        balance_date=today.isoformat(),
        currency="USD",
    )
    payment = (
        await client.post(
            "/api/transactions",
            headers=auth_headers,
            json={
                "account_id": checking["id"],
                "description": "Future mortgage payment",
                "amount": 1000,
                "currency": "USD",
                "date": future_date.isoformat(),
                "type": "debit",
                "status": "posted",
            },
        )
    ).json()
    allocated = await client.put(
        f"/api/mortgage-payments/{payment['id']}",
        headers=auth_headers,
        json={
            "allocations": [
                {
                    "loan_account_id": loan["id"],
                    "principal_amount": 700,
                    "interest_amount": 300,
                }
            ]
        },
    )
    assert allocated.status_code == 200, allocated.text

    # While payer is open, combined calendar shows the payment and hides the duplicate principal leg.
    month_param = future_date.replace(day=1).isoformat()
    open_cal = await client.get(
        "/api/transactions/calendar",
        headers=auth_headers,
        params={"month": month_param},
    )
    assert open_cal.status_code == 200, open_cal.text
    open_items = [item for day in open_cal.json()["days"] for item in day["items"]]
    assert any(item["description"] == "Future mortgage payment" for item in open_items)
    assert not any(item["description"].startswith("Principal repayment:") for item in open_items)

    # Close the payer account: forecast queries drop closed accounts, so the
    # loan's principal repayment must remain visible in BOTH unfiltered and
    # filtered calendar views.
    closed = await client.post(f"/api/accounts/{checking['id']}/close", headers=auth_headers)
    assert closed.status_code == 200, closed.text

    for params in (
        {"month": month_param},
        [("month", month_param), ("account_ids", loan["id"]), ("account_ids", checking["id"])],
    ):
        cal = await client.get(
            "/api/transactions/calendar",
            headers=auth_headers,
            params=params,
        )
        assert cal.status_code == 200, cal.text
        items = [item for day in cal.json()["days"] for item in day["items"]]
        assert not any(item["description"] == "Future mortgage payment" for item in items)
        assert any(item["description"].startswith("Principal repayment:") for item in items)


@pytest.mark.asyncio
async def test_readjustment_debit_is_excluded_from_pnl_while_debt_reaches_zero(
    client: AsyncClient, auth_headers, monkeypatch: pytest.MonkeyPatch
):
    _freeze_today(monkeypatch, date(2026, 12, 27))
    monkeypatch.setattr(
        "app.services.transaction_calendar_service.app_today",
        lambda: date(2026, 12, 27),
    )

    loan = await _loan(
        client,
        auth_headers,
        name="Indexed SAC",
        balance=250,
        balance_date="2026-01-01",
        currency="USD",
        loan_original_amount=1200,
        loan_interest_rate=0,
        loan_rate_period="monthly",
        loan_term_months=12,
        loan_amortization="sac",
        loan_first_payment_date="2026-01-10",
        loan_readjustments=[{"date": "2026-02-01", "percent": 10}],
        generate_past_payments=True,
        create_past_payments_account=True,
    )

    # Loan debt reaches exact zero (250 - 100 + 15 - 110 - 55 = 0).
    schedule = (
        await client.get(f"/api/accounts/{loan['id']}/loan-schedule", headers=auth_headers)
    ).json()
    assert schedule["current_debt"] == 0.0
    assert schedule["paid_off"] is True

    # Loan summary reports 0 expenses (the +15 readjustment debit is excluded from P&L).
    loan_summary = (
        await client.get(
            f"/api/accounts/{loan['id']}/summary",
            headers=auth_headers,
            params={"from": "2026-01-01", "to": "2026-12-27"},
        )
    ).json()
    assert loan_summary["monthly_expenses"] == 0.0

    # Payer summary reports exactly 265 (100 + 110 + 55), not 280.
    all_accounts = (await client.get("/api/accounts", headers=auth_headers)).json()
    payer = next(acc for acc in all_accounts if acc["type"] == "checking")
    payer_summary = (
        await client.get(
            f"/api/accounts/{payer['id']}/summary",
            headers=auth_headers,
            params={"from": "2026-01-01", "to": "2026-12-27"},
        )
    ).json()
    assert payer_summary["monthly_expenses"] == 265.0
    assert payer["current_balance"] == 0.0

    # February calendar expenses equal only the 110 installment, not 110 + 15 = 125.
    feb_cal = await client.get(
        "/api/transactions/calendar",
        headers=auth_headers,
        params={"month": "2026-02-01"},
    )
    assert feb_cal.status_code == 200, feb_cal.text
    feb_expenses = sum(
        day["expense"] for day in feb_cal.json()["days"] if day["in_month"]
    )
    assert feb_expenses == 110.0


@pytest.mark.asyncio
async def test_default_housing_skips_hidden_and_income_categories_and_long_payer_name_fits(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    from app.models.category import Category

    first_payment = add_months(app_today().replace(day=1), -1).replace(day=1)
    balance_date = add_months(first_payment, -1)
    session.add_all(
        [
            Category(
                id=uuid.uuid4(),
                user_id=test_user.id,
                workspace_id=test_workspace.id,
                name="Housing",
                icon="house",
                color="#8B5CF6",
                is_system=True,
                is_hidden=True,
                source_key="housing",
            ),
            Category(
                id=uuid.uuid4(),
                user_id=test_user.id,
                workspace_id=test_workspace.id,
                name="Moradia",
                icon="house",
                color="#8B5CF6",
                is_income=True,
            ),
        ]
    )
    await session.commit()

    long_name = "L" * 255
    await _loan(
        client,
        auth_headers,
        name=long_name,
        balance=10000,
        balance_date=balance_date.isoformat(),
        currency="USD",
        loan_first_payment_date=first_payment.isoformat(),
        generate_past_payments=True,
        create_past_payments_account=True,
    )

    all_accounts = (await client.get("/api/accounts", headers=auth_headers)).json()
    payer = next(acc for acc in all_accounts if acc["type"] == "checking")
    assert len(payer["name"]) == 255
    assert " — " in payer["name"]
    payer_txs = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": payer["id"], "limit": 50},
        )
    ).json()["items"]
    assert len(payer_txs) == 2
    assert all(tx["category_id"] is None for tx in payer_txs)


@pytest.mark.asyncio
async def test_calendar_hides_mortgage_principal_globally_but_shows_it_when_filtered_to_loan(
    client: AsyncClient, auth_headers
):
    first_payment = app_today().replace(day=1)
    balance_date = add_months(first_payment, -1)
    loan = await _loan(
        client,
        auth_headers,
        name="Calendar loan",
        balance=10000,
        balance_date=balance_date.isoformat(),
        currency="USD",
        loan_first_payment_date=first_payment.isoformat(),
        generate_past_payments=True,
        create_past_payments_account=True,
    )
    month_param = first_payment.isoformat()

    global_cal = (
        await client.get(
            "/api/transactions/calendar",
            headers=auth_headers,
            params={"month": month_param},
        )
    )
    assert global_cal.status_code == 200, global_cal.text
    global_items = [item for day in global_cal.json()["days"] for item in day["items"]]
    assert any(item["description"].startswith("Calendar loan — ") for item in global_items)
    assert not any(item["description"].startswith("Principal repayment:") for item in global_items)

    loan_cal = (
        await client.get(
            "/api/transactions/calendar",
            headers=auth_headers,
            params={"month": month_param, "account_ids": loan["id"]},
        )
    )
    assert loan_cal.status_code == 200, loan_cal.text
    loan_items = [item for day in loan_cal.json()["days"] for item in day["items"]]
    assert any(item["description"].startswith("Principal repayment:") for item in loan_items)

    # Combined subset containing both the payer and the loan also hides the duplicate principal leg.
    all_accounts = (await client.get("/api/accounts", headers=auth_headers)).json()
    payer = next(acc for acc in all_accounts if acc["type"] == "checking")
    combined_cal = await client.get(
        "/api/transactions/calendar",
        headers=auth_headers,
        params=[("month", month_param), ("account_ids", loan["id"]), ("account_ids", payer["id"])],
    )
    assert combined_cal.status_code == 200, combined_cal.text
    combined_items = [item for day in combined_cal.json()["days"] for item in day["items"]]
    assert any(item["description"].startswith("Calendar loan — ") for item in combined_items)
    assert not any(item["description"].startswith("Principal repayment:") for item in combined_items)


@pytest.mark.asyncio
async def test_delete_loan_with_undo_generated_payments_leaves_other_payer_transactions_untouched(
    client: AsyncClient, auth_headers, monkeypatch: pytest.MonkeyPatch
):
    _freeze_today(monkeypatch, date(2026, 3, 25))
    balance_date = date(2025, 12, 15)
    first_payment = date(2026, 1, 10)

    checking = (
        await client.post(
            "/api/accounts",
            headers=auth_headers,
            json={
                "name": "Main Checking",
                "type": "checking",
                "balance": 5000,
                "balance_date": balance_date.isoformat(),
                "currency": "USD",
            },
        )
    ).json()
    unrelated = (
        await client.post(
            "/api/transactions",
            headers=auth_headers,
            json={
                "account_id": checking["id"],
                "description": "Groceries",
                "amount": 125.50,
                "currency": "USD",
                "date": "2026-02-05",
                "type": "debit",
            },
        )
    ).json()

    loan = await _loan(
        client,
        auth_headers,
        name="Mistaken Mortgage",
        balance=10000,
        balance_date=balance_date.isoformat(),
        currency="USD",
        loan_first_payment_date=first_payment.isoformat(),
        generate_past_payments=True,
        past_payments_account_id=checking["id"],
    )

    # Account read exposes the exact count and confirms undo can complete.
    fetched = (await client.get(f"/api/accounts/{loan['id']}", headers=auth_headers)).json()
    assert fetched["generated_past_payments_count"] == 3
    assert fetched["can_undo_generated_past_payments"] is True
    listed = (await client.get("/api/accounts", headers=auth_headers)).json()
    listed_loan = next(a for a in listed if a["id"] == loan["id"])
    assert listed_loan["generated_past_payments_count"] == 3
    assert listed_loan["can_undo_generated_past_payments"] is True

    # With undo_generated_payments=true, the loan and its 3 generated payments are removed.
    deleted = await client.delete(
        f"/api/accounts/{loan['id']}",
        headers=auth_headers,
        params={"undo_generated_payments": "true"},
    )
    assert deleted.status_code == 204, deleted.text

    # The loan is gone.
    gone = await client.get(f"/api/accounts/{loan['id']}", headers=auth_headers)
    assert gone.status_code == 404

    # The unrelated groceries transaction remains intact and the checking balance is restored.
    checking_txs = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": checking["id"], "limit": 50},
        )
    ).json()["items"]
    assert [tx["id"] for tx in checking_txs] == [unrelated["id"]]
    checking_after = (await client.get(f"/api/accounts/{checking['id']}", headers=auth_headers)).json()
    assert checking_after["current_balance"] == pytest.approx(5000 - 125.50)


@pytest.mark.asyncio
async def test_delete_loan_without_undo_detaches_generated_allocations_and_keeps_payer_payments(
    client: AsyncClient, auth_headers, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
):
    import uuid

    from sqlalchemy import select

    from app.models.mortgage_payment_allocation import MortgagePaymentAllocation

    _freeze_today(monkeypatch, date(2026, 3, 25))
    balance_date = date(2025, 12, 15)
    first_payment = date(2026, 1, 10)

    checking = (
        await client.post(
            "/api/accounts",
            headers=auth_headers,
            json={
                "name": "Main Checking",
                "type": "checking",
                "balance": 5000,
                "balance_date": balance_date.isoformat(),
                "currency": "USD",
            },
        )
    ).json()
    loan = await _loan(
        client,
        auth_headers,
        name="Keep Payments Mortgage",
        balance=10000,
        balance_date=balance_date.isoformat(),
        currency="USD",
        loan_first_payment_date=first_payment.isoformat(),
        generate_past_payments=True,
        past_payments_account_id=checking["id"],
    )
    balance_before = (
        await client.get(f"/api/accounts/{checking['id']}", headers=auth_headers)
    ).json()["current_balance"]

    # Switching undo off (undo_generated_payments=false) detaches the generated
    # allocations, deletes the loan, and keeps all 3 payer transactions intact.
    deleted = await client.delete(
        f"/api/accounts/{loan['id']}",
        headers=auth_headers,
        params={"undo_generated_payments": "false"},
    )
    assert deleted.status_code == 204, deleted.text

    gone = await client.get(f"/api/accounts/{loan['id']}", headers=auth_headers)
    assert gone.status_code == 404

    remaining_allocs = (
        await session.scalars(
            select(MortgagePaymentAllocation).where(
                MortgagePaymentAllocation.loan_account_id == uuid.UUID(loan["id"])
            )
        )
    ).all()
    assert remaining_allocs == []

    checking_txs = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": checking["id"], "limit": 50},
        )
    ).json()["items"]
    assert len(checking_txs) == 3
    checking_after = (await client.get(f"/api/accounts/{checking['id']}", headers=auth_headers)).json()
    assert checking_after["current_balance"] == pytest.approx(balance_before)


def test_undo_payment_lock_query_uses_for_update_in_deterministic_order():
    import uuid

    from sqlalchemy.dialects import postgresql

    from app.services.account_service import _lock_payment_transactions_query

    stmt = _lock_payment_transactions_query(uuid.uuid4(), [uuid.uuid4(), uuid.uuid4()])
    sql = str(stmt.compile(dialect=postgresql.dialect()))
    assert "ORDER BY transactions.id" in sql
    assert sql.endswith("FOR UPDATE")


@pytest.mark.asyncio
async def test_delete_loan_with_undo_keeps_generated_payment_shared_with_another_loan(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_workspace,
    monkeypatch: pytest.MonkeyPatch,
):
    from decimal import Decimal
    import uuid

    from app.models.mortgage_payment_allocation import MortgagePaymentAllocation

    _freeze_today(monkeypatch, date(2026, 3, 25))
    balance_date = date(2025, 12, 15)
    first_payment = date(2026, 1, 10)

    checking = (
        await client.post(
            "/api/accounts",
            headers=auth_headers,
            json={
                "name": "Main Checking",
                "type": "checking",
                "balance": 5000,
                "balance_date": balance_date.isoformat(),
                "currency": "USD",
            },
        )
    ).json()
    loan_a = await _loan(
        client,
        auth_headers,
        name="Loan A",
        balance=10000,
        balance_date=balance_date.isoformat(),
        currency="USD",
        loan_first_payment_date=first_payment.isoformat(),
        generate_past_payments=True,
        past_payments_account_id=checking["id"],
    )
    loan_b = await _loan(
        client,
        auth_headers,
        name="Loan B",
        balance=5000,
        balance_date=balance_date.isoformat(),
        currency="USD",
    )

    checking_txs = sorted(
        (
            await client.get(
                "/api/transactions",
                headers=auth_headers,
                params={"account_id": checking["id"], "limit": 50},
            )
        ).json()["items"],
        key=lambda tx: tx["date"],
    )
    shared_tx = checking_txs[0]
    # Attach a second loan's allocation to shared_tx while Loan A's generated
    # allocation stays is_generated=True, verifying that undo keeps shared_tx
    # and Loan B's breakdown intact.
    session.add(
        MortgagePaymentAllocation(
            workspace_id=test_workspace.id,
            payment_transaction_id=uuid.UUID(shared_tx["id"]),
            loan_account_id=uuid.UUID(loan_b["id"]),
            principal_amount=Decimal("250.00"),
            interest_amount=Decimal("50.00"),
            loan_transaction_id=None,
            is_generated=False,
        )
    )
    await session.commit()

    # Deleting Loan A with undo=true removes the 2 solo generated payments,
    # detaches Loan A from shared_tx, and preserves shared_tx + Loan B's breakdown.
    deleted = await client.delete(
        f"/api/accounts/{loan_a['id']}",
        headers=auth_headers,
        params={"undo_generated_payments": "true"},
    )
    assert deleted.status_code == 204, deleted.text

    remaining_txs = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": checking["id"], "limit": 50},
        )
    ).json()["items"]
    assert [tx["id"] for tx in remaining_txs] == [shared_tx["id"]]

    bd = (
        await client.get(f"/api/mortgage-payments/{shared_tx['id']}", headers=auth_headers)
    ).json()
    assert len(bd["allocations"]) == 1
    assert bd["allocations"][0]["loan_account_id"] == loan_b["id"]
    assert bd["principal_total"] == 250.0


@pytest.mark.asyncio
async def test_delete_loan_with_undo_refuses_when_manual_breakdown_also_exists(
    client: AsyncClient, auth_headers, monkeypatch: pytest.MonkeyPatch
):
    _freeze_today(monkeypatch, date(2026, 3, 25))
    balance_date = date(2025, 12, 15)
    first_payment = date(2026, 1, 10)

    checking = (
        await client.post(
            "/api/accounts",
            headers=auth_headers,
            json={
                "name": "Main Checking",
                "type": "checking",
                "balance": 5000,
                "balance_date": balance_date.isoformat(),
                "currency": "USD",
            },
        )
    ).json()
    loan = await _loan(
        client,
        auth_headers,
        name="Mixed Mortgage",
        balance=10000,
        balance_date=balance_date.isoformat(),
        currency="USD",
        loan_first_payment_date=first_payment.isoformat(),
        generate_past_payments=True,
        past_payments_account_id=checking["id"],
    )
    # Add a separate hand-entered payment with a manual breakdown pointing to the same loan.
    manual_tx = (
        await client.post(
            "/api/transactions",
            headers=auth_headers,
            json={
                "account_id": checking["id"],
                "description": "Extra manual payment",
                "amount": 500.00,
                "currency": "USD",
                "date": "2026-03-20",
                "type": "debit",
            },
        )
    ).json()
    alloc_resp = await client.put(
        f"/api/mortgage-payments/{manual_tx['id']}",
        headers=auth_headers,
        json={
            "allocations": [
                {
                    "loan_account_id": loan["id"],
                    "principal_amount": "400.00",
                    "interest_amount": "100.00",
                }
            ]
        },
    )
    assert alloc_resp.status_code == 200, alloc_resp.text

    # Both undo=true and undo=false must refuse when a non-generated breakdown exists.
    refused_without_undo = await client.delete(
        f"/api/accounts/{loan['id']}",
        headers=auth_headers,
        params={"undo_generated_payments": "false"},
    )
    assert refused_without_undo.status_code == 400

    refused = await client.delete(
        f"/api/accounts/{loan['id']}",
        headers=auth_headers,
        params={"undo_generated_payments": "true"},
    )
    assert refused.status_code == 400

    # Loan keeps the accurate generated count, reports undo unavailable, and all 4 payments still exist.
    still_there = await client.get(f"/api/accounts/{loan['id']}", headers=auth_headers)
    assert still_there.status_code == 200
    assert still_there.json()["generated_past_payments_count"] == 3
    assert still_there.json()["can_undo_generated_past_payments"] is False
    checking_txs = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": checking["id"], "limit": 50},
        )
    ).json()["items"]
    assert len(checking_txs) == 4


@pytest.mark.asyncio
async def test_delete_loan_cleans_up_orphaned_mortgage_allocations(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_workspace,
):
    from decimal import Decimal
    import uuid

    from sqlalchemy import select

    from app.models.mortgage_payment_allocation import MortgagePaymentAllocation

    loan = await _loan(
        client,
        auth_headers,
        name="Orphaned Breakdown Loan",
        balance=10000,
        balance_date=app_today().isoformat(),
        currency="USD",
    )

    # Simulate a stale breakdown whose payment transaction no longer exists.
    orphan = MortgagePaymentAllocation(
        workspace_id=test_workspace.id,
        payment_transaction_id=uuid.uuid4(),
        loan_account_id=uuid.UUID(loan["id"]),
        principal_amount=Decimal("200.00"),
        interest_amount=Decimal("50.00"),
        loan_transaction_id=None,
    )
    session.add(orphan)
    await session.commit()

    # The loan can still be deleted even without undo_generated_payments, and
    # the stale allocation row is removed cleanly.
    deleted = await client.delete(f"/api/accounts/{loan['id']}", headers=auth_headers)
    assert deleted.status_code == 204, deleted.text

    remaining = (
        await session.scalars(
            select(MortgagePaymentAllocation).where(
                MortgagePaymentAllocation.loan_account_id == uuid.UUID(loan["id"])
            )
        )
    ).all()
    assert remaining == []


@pytest.mark.asyncio
async def test_preview_and_skip_matching_existing_payments_on_paying_account(
    client: AsyncClient, auth_headers, monkeypatch: pytest.MonkeyPatch
):
    _freeze_today(monkeypatch, date(2026, 3, 25))
    balance_date = date(2025, 12, 15)
    first_payment = date(2026, 1, 10)

    # Zero-interest SAC loan of 1,200 over 12 months => 100.00/mo on Jan 10, Feb 10, Mar 10.
    checking = (
        await client.post(
            "/api/accounts",
            headers=auth_headers,
            json={
                "name": "Existing Checking",
                "type": "checking",
                "balance": 5000,
                "balance_date": balance_date.isoformat(),
                "currency": "USD",
            },
        )
    ).json()
    # Two of the three installments are already recorded on the checking account.
    tx1 = (
        await client.post(
            "/api/transactions",
            headers=auth_headers,
            json={
                "account_id": checking["id"],
                "description": "Bank Mortgage Jan",
                "amount": 100.00,
                "currency": "USD",
                "date": "2026-01-10",
                "type": "debit",
            },
        )
    ).json()
    tx2 = (
        await client.post(
            "/api/transactions",
            headers=auth_headers,
            json={
                "account_id": checking["id"],
                "description": "Bank Mortgage Feb",
                "amount": 100.00,
                "currency": "USD",
                "date": "2026-02-10",
                "type": "debit",
            },
        )
    ).json()
    # A paired transfer on Mar 10 of 100.00 IS counted as already recorded
    # (and skipped without linking) so it is never duplicated on the payer.
    savings = (
        await client.post(
            "/api/accounts",
            headers=auth_headers,
            json={
                "name": "Savings",
                "type": "savings",
                "balance": 1000,
                "balance_date": balance_date.isoformat(),
                "currency": "USD",
            },
        )
    ).json()
    transfer_resp = await client.post(
        "/api/transactions/transfer",
        headers=auth_headers,
        json={
            "from_account_id": checking["id"],
            "to_account_id": savings["id"],
            "amount": 100.00,
            "date": "2026-03-10",
            "description": "Transfer to savings",
        },
    )
    assert transfer_resp.status_code in (200, 201), transfer_resp.text

    balance_before = (
        await client.get(f"/api/accounts/{checking['id']}", headers=auth_headers)
    ).json()["current_balance"]
    assert balance_before == 4700.0

    preview = await client.post(
        "/api/accounts/loan-past-payments-preview",
        headers=auth_headers,
        json={
            "balance": "1200.00",
            "balance_date": balance_date.isoformat(),
            "loan_original_amount": "1200.00",
            "loan_interest_rate": "0",
            "loan_rate_period": "monthly",
            "loan_term_months": 12,
            "loan_first_payment_date": first_payment.isoformat(),
            "loan_amortization": "sac",
            "past_payments_account_id": checking["id"],
        },
    )
    assert preview.status_code == 200, preview.text
    pdata = preview.json()
    assert pdata["total_count"] == 3
    assert pdata["expense_count"] == 3
    assert pdata["expense_total"] == 300.0
    assert pdata["matched_count"] == 3
    assert pdata["matched_total"] == 300.0
    assert [m["number"] for m in pdata["matched_payments"]] == [1, 2, 3]
    assert [m["candidates"][0]["transaction_id"] for m in pdata["matched_payments"][:2]] == [
        tx1["id"],
        tx2["id"],
    ]

    # Saving WITHOUT passing skip_existing_past_payments defaults to skipping
    # all matched payments: checking is untouched, Jan & Feb link via generated
    # MortgagePaymentAllocation, and Mar (paired transfer) gets a standalone
    # principal credit on the loan.
    loan = await _loan(
        client,
        auth_headers,
        name="No-Dup Loan",
        balance=1200,
        balance_date=balance_date.isoformat(),
        currency="USD",
        loan_original_amount=1200,
        loan_interest_rate=0,
        loan_rate_period="monthly",
        loan_term_months=12,
        loan_amortization="sac",
        loan_first_payment_date=first_payment.isoformat(),
        generate_past_payments=True,
        past_payments_account_id=checking["id"],
    )
    checking_after = (
        await client.get(f"/api/accounts/{checking['id']}", headers=auth_headers)
    ).json()
    assert checking_after["current_balance"] == 4700.0

    checking_txs = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": checking["id"], "limit": 50},
        )
    ).json()["items"]
    assert len(checking_txs) == 3  # tx1, tx2, transfer — zero duplicates
    assert len([tx for tx in checking_txs if tx["source"] == "loan_generated"]) == 0

    # Existing linkable payments now carry linked generated mortgage breakdowns.
    for existing_id in (tx1["id"], tx2["id"]):
        bd = (await client.get(f"/api/mortgage-payments/{existing_id}", headers=auth_headers)).json()
        assert bd["principal_total"] == 100.0
        assert bd["interest_total"] == 0.0
        assert bd["allocations"][0]["loan_account_id"] == loan["id"]

    # Loan debt drops by all 3 installments (1,200 - 300 = 900).
    loan_after = (
        await client.get(f"/api/accounts/{loan['id']}", headers=auth_headers)
    ).json()
    assert loan_after["current_balance"] == -900.0
    assert loan_after["generated_past_payments_count"] == 0
    assert loan_after["can_undo_generated_past_payments"] is False

    # Re-saving the breakdown on tx1 replaces the existing allocation without
    # double-counting principal on the loan, and turns it into a hand-entered
    # breakdown that blocks deleting the loan.
    resave = await client.put(
        f"/api/mortgage-payments/{tx1['id']}",
        headers=auth_headers,
        json={
            "allocations": [
                {
                    "loan_account_id": loan["id"],
                    "principal_amount": "100.00",
                    "interest_amount": "0.00",
                }
            ]
        },
    )
    assert resave.status_code == 200, resave.text
    loan_after_resave = (
        await client.get(f"/api/accounts/{loan['id']}", headers=auth_headers)
    ).json()
    assert loan_after_resave["current_balance"] == -900.0
    blocked_delete = await client.delete(
        f"/api/accounts/{loan['id']}",
        headers=auth_headers,
        params={"undo_generated_payments": "true"},
    )
    assert blocked_delete.status_code == 400


@pytest.mark.asyncio
async def test_delete_loan_with_skipped_existing_payments_removes_generated_breakdowns_and_keeps_user_payments(
    client: AsyncClient, auth_headers, monkeypatch: pytest.MonkeyPatch
):
    _freeze_today(monkeypatch, date(2026, 3, 25))
    balance_date = date(2025, 12, 15)
    first_payment = date(2026, 1, 10)

    checking = (
        await client.post(
            "/api/accounts",
            headers=auth_headers,
            json={
                "name": "Checking Mixed Delete",
                "type": "checking",
                "balance": 5000,
                "balance_date": balance_date.isoformat(),
                "currency": "USD",
            },
        )
    ).json()
    user_jan = (
        await client.post(
            "/api/transactions",
            headers=auth_headers,
            json={
                "account_id": checking["id"],
                "description": "User Jan Payment",
                "amount": 100.00,
                "currency": "USD",
                "date": "2026-01-10",
                "type": "debit",
            },
        )
    ).json()
    user_feb = (
        await client.post(
            "/api/transactions",
            headers=auth_headers,
            json={
                "account_id": checking["id"],
                "description": "User Feb Payment",
                "amount": 100.00,
                "currency": "USD",
                "date": "2026-02-10",
                "type": "debit",
            },
        )
    ).json()

    # Case 1: Mixed loan (2 skipped/linked user payments + 1 generated payment) deleted with undo=true.
    loan_undo_on = await _loan(
        client,
        auth_headers,
        name="Mixed Undo On",
        balance=1200,
        balance_date=balance_date.isoformat(),
        currency="USD",
        loan_original_amount=1200,
        loan_interest_rate=0,
        loan_rate_period="monthly",
        loan_term_months=12,
        loan_amortization="sac",
        loan_first_payment_date=first_payment.isoformat(),
        generate_past_payments=True,
        past_payments_account_id=checking["id"],
    )
    info = (await client.get(f"/api/accounts/{loan_undo_on['id']}", headers=auth_headers)).json()
    assert info["generated_past_payments_count"] == 1
    assert info["can_undo_generated_past_payments"] is True

    deleted_on = await client.delete(
        f"/api/accounts/{loan_undo_on['id']}",
        headers=auth_headers,
        params={"undo_generated_payments": "true"},
    )
    assert deleted_on.status_code == 204, deleted_on.text

    # Only the 1 generated Mar 10 payment was deleted; the 2 user payments remain with no breakdowns.
    txs_after_on = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": checking["id"], "limit": 50},
        )
    ).json()["items"]
    assert {tx["id"] for tx in txs_after_on} == {user_jan["id"], user_feb["id"]}
    for uid in (user_jan["id"], user_feb["id"]):
        bd = (await client.get(f"/api/mortgage-payments/{uid}", headers=auth_headers)).json()
        assert bd["allocations"] == []

    # Case 2: Mixed loan deleted with undo=false removes every generated breakdown and keeps ALL payments.
    loan_undo_off = await _loan(
        client,
        auth_headers,
        name="Mixed Undo Off",
        balance=1200,
        balance_date=balance_date.isoformat(),
        currency="USD",
        loan_original_amount=1200,
        loan_interest_rate=0,
        loan_rate_period="monthly",
        loan_term_months=12,
        loan_amortization="sac",
        loan_first_payment_date=first_payment.isoformat(),
        generate_past_payments=True,
        past_payments_account_id=checking["id"],
    )
    deleted_off = await client.delete(
        f"/api/accounts/{loan_undo_off['id']}",
        headers=auth_headers,
        params={"undo_generated_payments": "false"},
    )
    assert deleted_off.status_code == 204, deleted_off.text

    txs_after_off = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": checking["id"], "limit": 50},
        )
    ).json()["items"]
    assert len(txs_after_off) == 3  # user_jan, user_feb, and kept Mar 10 generated payment
    for tx in txs_after_off:
        bd = (await client.get(f"/api/mortgage-payments/{tx['id']}", headers=auth_headers)).json()
        assert bd["allocations"] == []

    # Case 3: Loan where ALL 3 installments matched existing user payments (0 new loan_generated rows)
    # can also be deleted cleanly, keeping every payment intact.
    loan_all_skipped = await _loan(
        client,
        auth_headers,
        name="All Skipped Loan",
        balance=1200,
        balance_date=balance_date.isoformat(),
        currency="USD",
        loan_original_amount=1200,
        loan_interest_rate=0,
        loan_rate_period="monthly",
        loan_term_months=12,
        loan_amortization="sac",
        loan_first_payment_date=first_payment.isoformat(),
        generate_past_payments=True,
        past_payments_account_id=checking["id"],
    )
    info_skipped = (
        await client.get(f"/api/accounts/{loan_all_skipped['id']}", headers=auth_headers)
    ).json()
    assert info_skipped["generated_past_payments_count"] == 0
    assert info_skipped["can_undo_generated_past_payments"] is False

    deleted_skipped = await client.delete(
        f"/api/accounts/{loan_all_skipped['id']}",
        headers=auth_headers,
    )
    assert deleted_skipped.status_code == 204, deleted_skipped.text
    txs_final = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": checking["id"], "limit": 50},
        )
    ).json()["items"]
    assert len(txs_final) == 3


@pytest.mark.asyncio
async def test_preview_and_default_skip_matches_non_linkable_and_fuzzy_existing_payments(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user,
    test_workspace,
    monkeypatch: pytest.MonkeyPatch,
):
    from decimal import Decimal
    import uuid

    from app.models.category import Category

    _freeze_today(monkeypatch, date(2026, 6, 25))
    balance_date = date(2025, 12, 15)
    first_payment = date(2026, 1, 10)

    # Zero-interest SAC loan of 1,200 over 12 months => 100.00/mo on Jan..Jun 10 (6 installments).
    checking = (
        await client.post(
            "/api/accounts",
            headers=auth_headers,
            json={
                "name": "Checking All Types",
                "type": "checking",
                "balance": 5000,
                "balance_date": balance_date.isoformat(),
                "currency": "USD",
            },
        )
    ).json()
    savings = (
        await client.post(
            "/api/accounts",
            headers=auth_headers,
            json={
                "name": "Savings Target",
                "type": "savings",
                "balance": 1000,
                "balance_date": balance_date.isoformat(),
                "currency": "USD",
            },
        )
    ).json()
    other_loan = await _loan(
        client,
        auth_headers,
        name="Other Loan",
        balance=5000,
        balance_date=balance_date.isoformat(),
        currency="USD",
    )

    cat_a = (
        await client.post(
            "/api/categories",
            headers=auth_headers,
            json={"name": "Split Principal", "icon": "home", "color": "#111111"},
        )
    ).json()
    cat_b = (
        await client.post(
            "/api/categories",
            headers=auth_headers,
            json={"name": "Split Interest", "icon": "home", "color": "#222222"},
        )
    ).json()
    ignored_cat = Category(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Ignored Transfer Cat",
        icon="ban",
        color="#999999",
        is_ignored=True,
    )
    session.add(ignored_cat)
    await session.commit()

    # 1. Jan 10: split by category (has_category_lines=True)
    split_tx_resp = await client.post(
        "/api/transactions",
        headers=auth_headers,
        json={
            "account_id": checking["id"],
            "description": "Jan Split Mortgage",
            "amount": 100.00,
            "currency": "USD",
            "date": "2026-01-10",
            "type": "debit",
            "category_lines": {
                "share_type": "exact",
                "lines": [
                    {"category_id": cat_a["id"], "amount": 60},
                    {"category_id": cat_b["id"], "amount": 40},
                ],
            },
        },
    )
    assert split_tx_resp.status_code in (200, 201), split_tx_resp.text
    assert split_tx_resp.json()["has_category_lines"] is True

    # 2. Feb 10: paired transfer
    transfer_resp = await client.post(
        "/api/transactions/transfer",
        headers=auth_headers,
        json={
            "from_account_id": checking["id"],
            "to_account_id": savings["id"],
            "amount": 100.00,
            "date": "2026-02-10",
            "description": "Feb Transfer Payment",
        },
    )
    assert transfer_resp.status_code in (200, 201), transfer_resp.text

    # 3. Mar 10: pending transaction
    pending_resp = await client.post(
        "/api/transactions",
        headers=auth_headers,
        json={
            "account_id": checking["id"],
            "description": "Mar Pending Mortgage",
            "amount": 100.00,
            "currency": "USD",
            "date": "2026-03-10",
            "type": "debit",
            "status": "pending",
        },
    )
    assert pending_resp.status_code in (200, 201), pending_resp.text

    # 4. Apr 10: ignored category
    ignored_cat_resp = await client.post(
        "/api/transactions",
        headers=auth_headers,
        json={
            "account_id": checking["id"],
            "description": "Apr Ignored Cat Mortgage",
            "amount": 100.00,
            "currency": "USD",
            "date": "2026-04-10",
            "type": "debit",
            "category_id": str(ignored_cat.id),
        },
    )
    assert ignored_cat_resp.status_code in (200, 201), ignored_cat_resp.text

    # 5. May 10: already allocated to another loan
    other_alloc_tx = (
        await client.post(
            "/api/transactions",
            headers=auth_headers,
            json={
                "account_id": checking["id"],
                "description": "May Other Loan Payment",
                "amount": 100.00,
                "currency": "USD",
                "date": "2026-05-10",
                "type": "debit",
            },
        )
    ).json()
    other_alloc_resp = await client.put(
        f"/api/mortgage-payments/{other_alloc_tx['id']}",
        headers=auth_headers,
        json={
            "allocations": [
                {
                    "loan_account_id": other_loan["id"],
                    "principal_amount": "80.00",
                    "interest_amount": "20.00",
                }
            ]
        },
    )
    assert other_alloc_resp.status_code == 200, other_alloc_resp.text

    # 6. Jun 10: normal posted payment, 2 days late & 2 cents higher (Jun 12, 100.02)
    fuzzy_tx = (
        await client.post(
            "/api/transactions",
            headers=auth_headers,
            json={
                "account_id": checking["id"],
                "description": "Jun Fuzzy Posted Mortgage",
                "amount": 100.02,
                "currency": "USD",
                "date": "2026-06-12",
                "type": "debit",
            },
        )
    ).json()

    balance_before = (
        await client.get(f"/api/accounts/{checking['id']}", headers=auth_headers)
    ).json()["current_balance"]

    preview = await client.post(
        "/api/accounts/loan-past-payments-preview",
        headers=auth_headers,
        json={
            "balance": "1200.00",
            "balance_date": balance_date.isoformat(),
            "loan_original_amount": "1200.00",
            "loan_interest_rate": "0",
            "loan_rate_period": "monthly",
            "loan_term_months": 12,
            "loan_first_payment_date": first_payment.isoformat(),
            "loan_amortization": "sac",
            "past_payments_account_id": checking["id"],
        },
    )
    assert preview.status_code == 200, preview.text
    pdata = preview.json()
    assert pdata["expense_count"] == 6
    # Jan (split), Feb (transfer), Mar (pending), Apr (ignored category), and Jun (fuzzy)
    # match; May (already linked to other_loan) must NOT match.
    assert pdata["matched_count"] == 5
    assert [m["number"] for m in pdata["matched_payments"]] == [1, 2, 3, 4, 6]

    # Creating the loan WITHOUT skip_existing_past_payments defaults to skipping
    # the 5 matched payments and posting only the unmatched May installment.
    loan = await _loan(
        client,
        auth_headers,
        name="Default Skip All Types",
        balance=1200,
        balance_date=balance_date.isoformat(),
        currency="USD",
        loan_original_amount=1200,
        loan_interest_rate=0,
        loan_rate_period="monthly",
        loan_term_months=12,
        loan_amortization="sac",
        loan_first_payment_date=first_payment.isoformat(),
        generate_past_payments=True,
        past_payments_account_id=checking["id"],
    )
    balance_after = (
        await client.get(f"/api/accounts/{checking['id']}", headers=auth_headers)
    ).json()["current_balance"]
    assert balance_after == balance_before - 100.0

    checking_txs = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": checking["id"], "limit": 50},
        )
    ).json()["items"]
    assert len(checking_txs) == 7
    generated_txs = [tx for tx in checking_txs if tx["source"] == "loan_generated"]
    assert len(generated_txs) == 1
    assert generated_txs[0]["date"] == "2026-05-10"

    # Jun fuzzy payment (100.02 on a 0%-interest 100.00 installment) is linked
    # with principal=100.00, interest=0.00, and fees=0.02 (summing to 100.02).
    fuzzy_bd = (
        await client.get(f"/api/mortgage-payments/{fuzzy_tx['id']}", headers=auth_headers)
    ).json()
    assert fuzzy_bd["principal_total"] == 100.0
    assert fuzzy_bd["interest_total"] == 0.0
    assert fuzzy_bd["fees_total"] == 0.02
    assert fuzzy_bd["allocations"][0]["loan_account_id"] == loan["id"]

    # Loan debt drops by all 6 installments (1,200 - 600 = 600).
    loan_after = (await client.get(f"/api/accounts/{loan['id']}", headers=auth_headers)).json()
    assert loan_after["current_balance"] == -600.0

    # Deleting the loan with undo removes May's generated debit, removes the generated
    # breakdown on fuzzy_tx, and restores checking back to balance_before.
    deleted = await client.delete(
        f"/api/accounts/{loan['id']}",
        headers=auth_headers,
        params={"undo_generated_payments": "true"},
    )
    assert deleted.status_code == 204, deleted.text
    assert (
        await client.get(f"/api/accounts/{checking['id']}", headers=auth_headers)
    ).json()["current_balance"] == balance_before

    # Fuzzy payment 2 days early and 2 cents under on an interest-bearing loan also matches & links.
    # 10,000 over 12m at 0.5%/mo Price => ~860.66/mo (principal ~810.66, interest ~50.00).
    checking_fuzzy = (
        await client.post(
            "/api/accounts",
            headers=auth_headers,
            json={
                "name": "Checking Fuzzy Under",
                "type": "checking",
                "balance": 5000,
                "balance_date": balance_date.isoformat(),
                "currency": "USD",
            },
        )
    ).json()
    first_preview = (
        await client.post(
            "/api/accounts/loan-past-payments-preview",
            headers=auth_headers,
            json={
                "balance": "10000.00",
                "balance_date": balance_date.isoformat(),
                "loan_original_amount": "10000.00",
                "loan_interest_rate": "0.5",
                "loan_rate_period": "monthly",
                "loan_term_months": 12,
                "loan_first_payment_date": first_payment.isoformat(),
                "loan_amortization": "price",
                "past_payments_account_id": checking_fuzzy["id"],
            },
        )
    ).json()
    scheduled_one = (Decimal(str(first_preview["expense_total"])) / Decimal(first_preview["expense_count"])).quantize(
        Decimal("0.01")
    )
    early_under_tx = (
        await client.post(
            "/api/transactions",
            headers=auth_headers,
            json={
                "account_id": checking_fuzzy["id"],
                "description": "Early by 2 days, 2 cents under",
                "amount": float(scheduled_one - Decimal("0.02")),
                "currency": "USD",
                "date": "2026-01-08",
                "type": "debit",
            },
        )
    ).json()
    preview_fuzzy = (
        await client.post(
            "/api/accounts/loan-past-payments-preview",
            headers=auth_headers,
            json={
                "balance": "10000.00",
                "balance_date": balance_date.isoformat(),
                "loan_original_amount": "10000.00",
                "loan_interest_rate": "0.5",
                "loan_rate_period": "monthly",
                "loan_term_months": 12,
                "loan_first_payment_date": first_payment.isoformat(),
                "loan_amortization": "price",
                "past_payments_account_id": checking_fuzzy["id"],
            },
        )
    ).json()
    assert preview_fuzzy["matched_count"] == 1
    assert preview_fuzzy["matched_payments"][0]["candidates"][0]["transaction_id"] == early_under_tx["id"]

    # Explicit skip_existing_past_payments=False still posts all installments when opted in.
    loan_include = await _loan(
        client,
        auth_headers,
        name="Explicit Include Loan",
        balance=10000,
        balance_date=balance_date.isoformat(),
        currency="USD",
        loan_original_amount=10000,
        loan_interest_rate=0.5,
        loan_rate_period="monthly",
        loan_term_months=12,
        loan_amortization="price",
        loan_first_payment_date=first_payment.isoformat(),
        generate_past_payments=True,
        past_payments_account_id=checking_fuzzy["id"],
        skip_existing_past_payments=False,
    )
    fuzzy_checking_txs = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": checking_fuzzy["id"], "limit": 50},
        )
    ).json()["items"]
    assert len([tx for tx in fuzzy_checking_txs if tx["source"] == "loan_generated"]) == 6
    assert uuid.UUID(loan_include["id"]) is not None


@pytest.mark.asyncio
async def test_moving_opening_snapshot_reconciles_generated_loan_rows_and_keeps_manual_rows(
    client: AsyncClient, auth_headers, monkeypatch: pytest.MonkeyPatch
):
    _freeze_today(monkeypatch, date(2026, 3, 25))

    # Case 1: Principal-only loan (paying account "None") + a real manual credit.
    loan = await _loan(
        client,
        auth_headers,
        name="Snapshot SAC",
        balance=1200,
        balance_date="2026-01-01",
        currency="USD",
        loan_original_amount=1200,
        loan_interest_rate=0,
        loan_rate_period="monthly",
        loan_term_months=12,
        loan_amortization="sac",
        loan_first_payment_date="2026-01-10",
        generate_past_payments=True,
    )
    manual_credit = (
        await client.post(
            "/api/transactions",
            headers=auth_headers,
            json={
                "account_id": loan["id"],
                "description": "Extra manual payment",
                "amount": 50.00,
                "currency": "USD",
                "date": "2026-01-15",
                "type": "credit",
            },
        )
    ).json()

    # Move the opening snapshot forward to Feb 28 with debt 1,000.
    # The Jan 10 and Feb 10 generated credits are removed, the Mar 10 generated
    # credit (> Feb 28) and the real manual credit remain.
    updated = await client.patch(
        f"/api/accounts/{loan['id']}",
        headers=auth_headers,
        json={"balance": 1000, "balance_date": "2026-02-28"},
    )
    assert updated.status_code == 200, updated.text

    loan_txs = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": loan["id"], "limit": 50},
        )
    ).json()["items"]
    generated_dates = sorted(tx["date"] for tx in loan_txs if tx["source"] == "loan_generated")
    assert generated_dates == ["2026-03-10"]
    assert any(tx["id"] == manual_credit["id"] for tx in loan_txs)

    # Opening debit 1,000 - Mar 10 generated 100 - manual 50 = 850 debt (-850).
    fetched = (await client.get(f"/api/accounts/{loan['id']}", headers=auth_headers)).json()
    assert fetched["current_balance"] == -850.0

    # Moving the opening snapshot back earlier to Dec 15, 2025 with the original
    # balance 1,200 restores Jan 10 and Feb 10 generated principal-only credits.
    restored = await client.patch(
        f"/api/accounts/{loan['id']}",
        headers=auth_headers,
        json={"balance": 1200, "balance_date": "2025-12-15"},
    )
    assert restored.status_code == 200, restored.text
    restored_txs = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": loan["id"], "limit": 50},
        )
    ).json()["items"]
    assert sorted(tx["date"] for tx in restored_txs if tx["source"] == "loan_generated") == [
        "2026-01-10",
        "2026-02-10",
        "2026-03-10",
    ]
    assert (
        await client.get(f"/api/accounts/{loan['id']}", headers=auth_headers)
    ).json()["current_balance"] == -850.0  # 1,200 - 300 generated - 50 manual

    # Case 2: Indexed loan with paying account — readjustments on or before the
    # new snapshot date are removed while later readjustments and payer-account
    # generated debits stay intact.
    checking = (
        await client.post(
            "/api/accounts",
            headers=auth_headers,
            json={
                "name": "Payer",
                "type": "checking",
                "balance": 5000,
                "balance_date": "2026-01-01",
                "currency": "USD",
            },
        )
    ).json()
    indexed_loan = await _loan(
        client,
        auth_headers,
        name="Indexed Snapshot",
        balance=1200,
        balance_date="2026-01-01",
        currency="USD",
        loan_original_amount=1200,
        loan_interest_rate=0,
        loan_rate_period="monthly",
        loan_term_months=12,
        loan_amortization="sac",
        loan_first_payment_date="2026-01-10",
        loan_readjustments=[
            {"date": "2026-01-15", "percent": 10},
            {"date": "2026-03-15", "percent": 5},
        ],
        generate_past_payments=True,
        past_payments_account_id=checking["id"],
    )
    move_resp = await client.patch(
        f"/api/accounts/{indexed_loan['id']}",
        headers=auth_headers,
        json={"balance": 1000, "balance_date": "2026-02-28"},
    )
    assert move_resp.status_code == 200, move_resp.text

    indexed_txs = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": indexed_loan["id"], "limit": 50},
        )
    ).json()["items"]
    adj_dates = sorted(tx["date"] for tx in indexed_txs if tx["source"] == "loan_generated")
    assert adj_dates == ["2026-03-15"]
    # Principal allocation entries on or before Feb 28 were also reconciled away.
    principal_dates = [tx["date"] for tx in indexed_txs if tx["source"] == "mortgage_principal"]
    assert principal_dates == ["2026-03-10"]
    # Paying account generated rows are untouched.
    checking_txs = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": checking["id"], "limit": 50},
        )
    ).json()["items"]
    assert len([tx for tx in checking_txs if tx["source"] == "loan_generated"]) == 3


@pytest.mark.asyncio
async def test_installment_paid_with_insurance_matches_with_real_amount_and_links_with_fees(
    client: AsyncClient, auth_headers, monkeypatch: pytest.MonkeyPatch
):
    _freeze_today(monkeypatch, date(2026, 2, 25))
    balance_date = date(2025, 12, 15)
    first_payment = date(2026, 1, 10)

    # 239,298 over 360m at 6%/yr nominal Price => exact scheduled P&I of 1,434.71/mo.
    checking = (
        await client.post(
            "/api/accounts",
            headers=auth_headers,
            json={
                "name": "Insurance Checking",
                "type": "checking",
                "balance": 10000,
                "balance_date": balance_date.isoformat(),
                "currency": "USD",
            },
        )
    ).json()
    insurance_tx = (
        await client.post(
            "/api/transactions",
            headers=auth_headers,
            json={
                "account_id": checking["id"],
                "description": "Mortgage + Insurance Jan",
                "amount": 1500.00,
                "currency": "USD",
                "date": "2026-01-12",
                "type": "debit",
            },
        )
    ).json()

    preview = await client.post(
        "/api/accounts/loan-past-payments-preview",
        headers=auth_headers,
        json={
            "balance": "239298.00",
            "balance_date": balance_date.isoformat(),
            "loan_original_amount": "239298.00",
            "loan_interest_rate": "6",
            "loan_rate_period": "yearly_nominal",
            "loan_term_months": 360,
            "loan_first_payment_date": first_payment.isoformat(),
            "loan_amortization": "price",
            "past_payments_account_id": checking["id"],
        },
    )
    assert preview.status_code == 200, preview.text
    pdata = preview.json()
    assert pdata["expense_count"] == 2
    assert pdata["expense_total"] == pytest.approx(2869.42)
    assert pdata["matched_count"] == 1
    # Preview reports the matched transaction's real amount (1,500.00), while
    # unmatched_expense_total keeps the exact scheduled total of the remaining
    # Feb installment (1,434.71).
    assert pdata["matched_total"] == pytest.approx(1500.00)
    assert pdata["unmatched_expense_total"] == pytest.approx(1434.71)
    assert pdata["matched_payments"][0]["candidates"][0]["transaction_id"] == insurance_tx["id"]
    assert pdata["matched_payments"][0]["candidates"][0]["amount"] == pytest.approx(1500.00)

    # Creating the loan skips the Jan installment by default (no double charge)
    # and posts only the unmatched Feb installment on checking.
    loan = await _loan(
        client,
        auth_headers,
        name="Bundled Insurance Loan",
        balance=239298,
        balance_date=balance_date.isoformat(),
        currency="USD",
        loan_original_amount=239298,
        loan_interest_rate=6,
        loan_rate_period="yearly_nominal",
        loan_term_months=360,
        loan_amortization="price",
        loan_first_payment_date=first_payment.isoformat(),
        generate_past_payments=True,
        past_payments_account_id=checking["id"],
    )

    checking_after = (
        await client.get(f"/api/accounts/{checking['id']}", headers=auth_headers)
    ).json()
    assert checking_after["current_balance"] == pytest.approx(10000.00 - 1500.00 - 1434.71)

    checking_txs = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": checking["id"], "limit": 50},
        )
    ).json()["items"]
    generated = [tx for tx in checking_txs if tx["source"] == "loan_generated"]
    assert len(generated) == 1
    assert generated[0]["date"] == "2026-02-10"
    assert generated[0]["amount"] == "1434.71"

    # The 1,500.00 payment is linked with the extra 65.29 recorded in fees_amount
    # so bundled insurance is never misclassified as mortgage interest.
    bd = (
        await client.get(f"/api/mortgage-payments/{insurance_tx['id']}", headers=auth_headers)
    ).json()
    assert len(bd["allocations"]) == 1
    assert bd["allocations"][0]["loan_account_id"] == loan["id"]
    assert bd["principal_total"] == pytest.approx(238.22)
    assert bd["interest_total"] == pytest.approx(1196.49)
    assert bd["fees_total"] == pytest.approx(65.29)

    # The loan ledger reflects BOTH installments' scheduled principal via mortgage_principal.
    loan_txs = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": loan["id"], "limit": 50},
        )
    ).json()["items"]
    assert sorted(tx["date"] for tx in loan_txs if tx["source"] == "mortgage_principal") == [
        "2026-01-12",
        "2026-02-10",
    ]

    # Deleting with undo removes Feb's generated debit and preserves Jan's 1,500.00 debit.
    deleted = await client.delete(
        f"/api/accounts/{loan['id']}",
        headers=auth_headers,
        params={"undo_generated_payments": "true"},
    )
    assert deleted.status_code == 204, deleted.text
    final_txs = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": checking["id"], "limit": 50},
        )
    ).json()["items"]
    assert [tx["id"] for tx in final_txs] == [insurance_tx["id"]]


@pytest.mark.asyncio
async def test_clearly_unrelated_larger_payment_is_not_matched(
    client: AsyncClient, auth_headers, monkeypatch: pytest.MonkeyPatch
):
    _freeze_today(monkeypatch, date(2026, 1, 25))
    balance_date = date(2025, 12, 15)
    first_payment = date(2026, 1, 10)

    # Scheduled installment is 1,434.71; an unrelated 2,500.00 debit (+74%) on
    # the exact due date must NOT match.
    checking = (
        await client.post(
            "/api/accounts",
            headers=auth_headers,
            json={
                "name": "Unrelated Checking",
                "type": "checking",
                "balance": 10000,
                "balance_date": balance_date.isoformat(),
                "currency": "USD",
            },
        )
    ).json()
    unrelated_tx = (
        await client.post(
            "/api/transactions",
            headers=auth_headers,
            json={
                "account_id": checking["id"],
                "description": "Unrelated Large Bill",
                "amount": 2500.00,
                "currency": "USD",
                "date": "2026-01-10",
                "type": "debit",
            },
        )
    ).json()

    preview = await client.post(
        "/api/accounts/loan-past-payments-preview",
        headers=auth_headers,
        json={
            "balance": "239298.00",
            "balance_date": balance_date.isoformat(),
            "loan_original_amount": "239298.00",
            "loan_interest_rate": "6",
            "loan_rate_period": "yearly_nominal",
            "loan_term_months": 360,
            "loan_first_payment_date": first_payment.isoformat(),
            "loan_amortization": "price",
            "past_payments_account_id": checking["id"],
        },
    )
    assert preview.status_code == 200, preview.text
    pdata = preview.json()
    assert pdata["expense_count"] == 1
    assert pdata["matched_count"] == 0
    assert pdata["matched_payments"] == []
    assert pdata["unmatched_expense_total"] == pytest.approx(1434.71)

    await _loan(
        client,
        auth_headers,
        name="Unrelated Large Debit Loan",
        balance=239298,
        balance_date=balance_date.isoformat(),
        currency="USD",
        loan_original_amount=239298,
        loan_interest_rate=6,
        loan_rate_period="yearly_nominal",
        loan_term_months=360,
        loan_amortization="price",
        loan_first_payment_date=first_payment.isoformat(),
        generate_past_payments=True,
        past_payments_account_id=checking["id"],
    )
    checking_txs = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": checking["id"], "limit": 50},
        )
    ).json()["items"]
    assert len(checking_txs) == 2
    generated = [tx for tx in checking_txs if tx["source"] == "loan_generated"]
    assert len(generated) == 1
    assert generated[0]["amount"] == "1434.71"
    assert unrelated_tx["id"] in {tx["id"] for tx in checking_txs}


@pytest.mark.asyncio
async def test_balance_past_money_column_returns_validation_error(
    client: AsyncClient, auth_headers, monkeypatch: pytest.MonkeyPatch
):
    _freeze_today(monkeypatch, date(2026, 3, 25))
    balance_date = date(2025, 12, 15)
    first_payment = date(2026, 1, 10)

    # 1e14 exceeds Numeric(15, 2) (max 9,999,999,999,999.99) and must be
    # rejected with 422 rather than reaching the database or schedule math.
    create_resp = await client.post(
        "/api/accounts",
        headers=auth_headers,
        json={
            "name": "Huge Loan",
            "type": "loan",
            "balance": 1e14,
            "balance_date": balance_date.isoformat(),
            "currency": "USD",
            "loan_original_amount": 10000,
            "loan_interest_rate": 6,
            "loan_rate_period": "yearly_nominal",
            "loan_term_months": 12,
            "loan_amortization": "price",
            "loan_first_payment_date": first_payment.isoformat(),
            "generate_past_payments": True,
        },
    )
    assert create_resp.status_code == 422, create_resp.text

    preview_resp = await client.post(
        "/api/accounts/loan-past-payments-preview",
        headers=auth_headers,
        json={
            "balance": 1e14,
            "balance_date": balance_date.isoformat(),
            "loan_original_amount": 10000,
            "loan_interest_rate": 6,
            "loan_rate_period": "yearly_nominal",
            "loan_term_months": 12,
            "loan_first_payment_date": first_payment.isoformat(),
            "loan_amortization": "price",
        },
    )
    assert preview_resp.status_code == 422, preview_resp.text

    orig_too_big = await client.post(
        "/api/accounts/loan-past-payments-preview",
        headers=auth_headers,
        json={
            "balance": 10000,
            "balance_date": balance_date.isoformat(),
            "loan_original_amount": 1e14,
            "loan_interest_rate": 6,
            "loan_rate_period": "yearly_nominal",
            "loan_term_months": 12,
            "loan_first_payment_date": first_payment.isoformat(),
            "loan_amortization": "price",
        },
    )
    assert orig_too_big.status_code == 422, orig_too_big.text

    loan = await _loan(
        client,
        auth_headers,
        name="Normal Loan",
        balance=10000,
        balance_date=balance_date.isoformat(),
        currency="USD",
    )
    patch_resp = await client.patch(
        f"/api/accounts/{loan['id']}",
        headers=auth_headers,
        json={"balance": 1e14},
    )
    assert patch_resp.status_code == 422, patch_resp.text

    loan_balance_resp = await client.post(
        f"/api/accounts/{loan['id']}/loan-balance",
        headers=auth_headers,
        json={
            "balance": 1e14,
            "date": "2026-03-25",
            "description": "Statement",
        },
    )
    assert loan_balance_resp.status_code == 422, loan_balance_resp.text

    # Maximum valid Numeric(15, 2) balance still works cleanly in preview
    # without overflowing the overpayment match ceiling.
    checking = (
        await client.post(
            "/api/accounts",
            headers=auth_headers,
            json={
                "name": "Max Preview Checking",
                "type": "checking",
                "balance": 1000,
                "balance_date": balance_date.isoformat(),
                "currency": "USD",
            },
        )
    ).json()
    max_preview = await client.post(
        "/api/accounts/loan-past-payments-preview",
        headers=auth_headers,
        json={
            "balance": "9999999999999.99",
            "balance_date": balance_date.isoformat(),
            "loan_original_amount": "9999999999999.99",
            "loan_interest_rate": "0",
            "loan_rate_period": "monthly",
            "loan_term_months": 1,
            "loan_first_payment_date": first_payment.isoformat(),
            "loan_amortization": "sac",
            "past_payments_account_id": checking["id"],
        },
    )
    assert max_preview.status_code == 200, max_preview.text

    # Sub-cent precision like 100.125 remains accepted (matching main), while
    # values above MAX_MONEY_AMOUNT (even by a fraction of a cent) are refused.
    sub_cent_account = await client.post(
        "/api/accounts",
        headers=auth_headers,
        json={
            "name": "Sub-cent Checking",
            "type": "checking",
            "balance": "100.125",
            "currency": "USD",
        },
    )
    assert sub_cent_account.status_code == 201, sub_cent_account.text
    sub_cent_patch = await client.patch(
        f"/api/accounts/{sub_cent_account.json()['id']}",
        headers=auth_headers,
        json={"balance": "200.125"},
    )
    assert sub_cent_patch.status_code == 200, sub_cent_patch.text
    sub_cent_loan_balance = await client.post(
        f"/api/accounts/{loan['id']}/loan-balance",
        headers=auth_headers,
        json={
            "balance": "100.125",
            "date": "2026-03-25",
            "description": "Sub-cent statement",
        },
    )
    assert sub_cent_loan_balance.status_code == 200, sub_cent_loan_balance.text
    sub_cent_preview = await client.post(
        "/api/accounts/loan-past-payments-preview",
        headers=auth_headers,
        json={
            "balance": "100.125",
            "balance_date": balance_date.isoformat(),
            "loan_original_amount": "1000.125",
            "loan_interest_rate": "0",
            "loan_rate_period": "monthly",
            "loan_term_months": 12,
            "loan_first_payment_date": first_payment.isoformat(),
            "loan_amortization": "sac",
        },
    )
    assert sub_cent_preview.status_code == 200, sub_cent_preview.text

    just_over_max = await client.post(
        "/api/accounts",
        headers=auth_headers,
        json={
            "name": "Overflow Account",
            "type": "checking",
            "balance": "9999999999999.995",
            "currency": "USD",
        },
    )
    assert just_over_max.status_code == 422, just_over_max.text


@pytest.mark.asyncio
async def test_two_loans_of_different_amounts_on_same_paying_account_do_not_skip_each_other(
    client: AsyncClient, auth_headers, monkeypatch: pytest.MonkeyPatch
):
    _freeze_today(monkeypatch, date(2026, 3, 25))
    balance_date = date(2025, 12, 15)
    first_payment = date(2026, 1, 10)

    checking = (
        await client.post(
            "/api/accounts",
            headers=auth_headers,
            json={
                "name": "Shared Payer Checking",
                "type": "checking",
                "balance": 50000,
                "balance_date": balance_date.isoformat(),
                "currency": "USD",
            },
        )
    ).json()

    # Loan 1: 100,000 over 100m at 0% SAC => 1,000.00/mo on Jan 10, Feb 10, Mar 10.
    loan_1 = await _loan(
        client,
        auth_headers,
        name="Loan 100k",
        balance=100000,
        balance_date=balance_date.isoformat(),
        currency="USD",
        loan_original_amount=100000,
        loan_interest_rate=0,
        loan_rate_period="monthly",
        loan_term_months=100,
        loan_amortization="sac",
        loan_first_payment_date=first_payment.isoformat(),
        generate_past_payments=True,
        past_payments_account_id=checking["id"],
    )

    # Loan 2: 90,000 over 100m at 0% SAC => 900.00/mo on the same due dates.
    # Even though 1,000.00 is within +20% of 900.00, Loan 1's generated/linked
    # debits must NEVER match Loan 2's installments.
    preview_2 = await client.post(
        "/api/accounts/loan-past-payments-preview",
        headers=auth_headers,
        json={
            "balance": "90000.00",
            "balance_date": balance_date.isoformat(),
            "loan_original_amount": "90000.00",
            "loan_interest_rate": "0",
            "loan_rate_period": "monthly",
            "loan_term_months": 100,
            "loan_first_payment_date": first_payment.isoformat(),
            "loan_amortization": "sac",
            "past_payments_account_id": checking["id"],
        },
    )
    assert preview_2.status_code == 200, preview_2.text
    p2 = preview_2.json()
    assert p2["expense_count"] == 3
    assert p2["matched_count"] == 0
    assert p2["matched_payments"] == []
    assert p2["unmatched_expense_total"] == pytest.approx(2700.00)

    loan_2 = await _loan(
        client,
        auth_headers,
        name="Loan 90k",
        balance=90000,
        balance_date=balance_date.isoformat(),
        currency="USD",
        loan_original_amount=90000,
        loan_interest_rate=0,
        loan_rate_period="monthly",
        loan_term_months=100,
        loan_amortization="sac",
        loan_first_payment_date=first_payment.isoformat(),
        generate_past_payments=True,
        past_payments_account_id=checking["id"],
    )

    checking_txs = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": checking["id"], "limit": 50},
        )
    ).json()["items"]
    generated = [tx for tx in checking_txs if tx["source"] == "loan_generated"]
    assert len(generated) == 6
    assert sorted(tx["amount"] for tx in generated) == [
        "1000.00",
        "1000.00",
        "1000.00",
        "900.00",
        "900.00",
        "900.00",
    ]

    checking_after = (
        await client.get(f"/api/accounts/{checking['id']}", headers=auth_headers)
    ).json()
    assert checking_after["current_balance"] == pytest.approx(50000.00 - 3000.00 - 2700.00)

    loan_1_after = (await client.get(f"/api/accounts/{loan_1['id']}", headers=auth_headers)).json()
    loan_2_after = (await client.get(f"/api/accounts/{loan_2['id']}", headers=auth_headers)).json()
    assert loan_1_after["current_balance"] == pytest.approx(-97000.00)
    assert loan_2_after["current_balance"] == pytest.approx(-87300.00)


@pytest.mark.asyncio
async def test_loan_with_exact_same_terms_flags_duplicate_and_requires_confirmation(
    client: AsyncClient, auth_headers, monkeypatch: pytest.MonkeyPatch
):
    _freeze_today(monkeypatch, date(2026, 3, 25))
    balance_date = date(2025, 12, 15)
    first_payment = date(2026, 1, 10)

    original = await _loan(
        client,
        auth_headers,
        name="Original Mortgage",
        balance=100000,
        balance_date=balance_date.isoformat(),
        currency="USD",
        loan_original_amount=100000,
        loan_interest_rate=6,
        loan_rate_period="yearly_nominal",
        loan_term_months=360,
        loan_amortization="price",
        loan_first_payment_date=first_payment.isoformat(),
    )

    # Preview flags an exact-terms duplicate and names the existing loan.
    preview_dup = await client.post(
        "/api/accounts/loan-past-payments-preview",
        headers=auth_headers,
        json={
            "balance": "100000.00",
            "balance_date": balance_date.isoformat(),
            "currency": "USD",
            "loan_original_amount": "100000.00",
            "loan_interest_rate": "6",
            "loan_rate_period": "yearly_nominal",
            "loan_term_months": 360,
            "loan_first_payment_date": first_payment.isoformat(),
            "loan_amortization": "price",
        },
    )
    assert preview_dup.status_code == 200, preview_dup.text
    assert preview_dup.json()["duplicate_loan_detected"] is True
    assert preview_dup.json()["duplicate_loan_name"] == "Original Mortgage"

    # Creating a loan with the exact same terms without confirmation is refused with 409.
    unconfirmed = await client.post(
        "/api/accounts",
        headers=auth_headers,
        json={
            "name": "Duplicate Mortgage",
            "type": "loan",
            "balance": 100000,
            "balance_date": balance_date.isoformat(),
            "currency": "USD",
            "loan_original_amount": 100000,
            "loan_interest_rate": 6,
            "loan_rate_period": "yearly_nominal",
            "loan_term_months": 360,
            "loan_amortization": "price",
            "loan_first_payment_date": first_payment.isoformat(),
        },
    )
    assert unconfirmed.status_code == 409, unconfirmed.text
    detail = unconfirmed.json()["detail"]
    assert detail["code"] == "duplicate_loan_terms"
    assert detail["existing_account_id"] == original["id"]
    assert detail["existing_account_name"] == "Original Mortgage"

    # Explicit confirmation allows creating the duplicate loan.
    confirmed = await client.post(
        "/api/accounts",
        headers=auth_headers,
        json={
            "name": "Duplicate Mortgage",
            "type": "loan",
            "balance": 100000,
            "balance_date": balance_date.isoformat(),
            "currency": "USD",
            "loan_original_amount": 100000,
            "loan_interest_rate": 6,
            "loan_rate_period": "yearly_nominal",
            "loan_term_months": 360,
            "loan_amortization": "price",
            "loan_first_payment_date": first_payment.isoformat(),
            "confirm_duplicate_loan": True,
        },
    )
    assert confirmed.status_code == 201, confirmed.text

    # A loan with different terms is NOT flagged and needs no confirmation.
    preview_diff = await client.post(
        "/api/accounts/loan-past-payments-preview",
        headers=auth_headers,
        json={
            "balance": "90000.00",
            "balance_date": balance_date.isoformat(),
            "currency": "USD",
            "loan_original_amount": "90000.00",
            "loan_interest_rate": "6",
            "loan_rate_period": "yearly_nominal",
            "loan_term_months": 360,
            "loan_first_payment_date": first_payment.isoformat(),
            "loan_amortization": "price",
        },
    )
    assert preview_diff.status_code == 200, preview_diff.text
    assert preview_diff.json()["duplicate_loan_detected"] is False
    assert preview_diff.json()["duplicate_loan_name"] is None


@pytest.mark.asyncio
async def test_editing_retyping_and_reopening_duplicate_loan_requires_confirmation(
    client: AsyncClient, auth_headers, monkeypatch: pytest.MonkeyPatch
):
    _freeze_today(monkeypatch, date(2026, 3, 25))
    balance_date = date(2025, 12, 15)
    first_payment = date(2026, 1, 10)

    loan_a = await _loan(
        client,
        auth_headers,
        name="Loan A",
        balance=100000,
        balance_date=balance_date.isoformat(),
        currency="USD",
        loan_original_amount=100000,
        loan_interest_rate=6,
        loan_rate_period="yearly_nominal",
        loan_term_months=360,
        loan_amortization="price",
        loan_first_payment_date=first_payment.isoformat(),
    )
    loan_b = await _loan(
        client,
        auth_headers,
        name="Loan B",
        balance=90000,
        balance_date=balance_date.isoformat(),
        currency="USD",
        loan_original_amount=90000,
        loan_interest_rate=6,
        loan_rate_period="yearly_nominal",
        loan_term_months=360,
        loan_amortization="price",
        loan_first_payment_date=first_payment.isoformat(),
    )

    # 1. Editing Loan B's terms to match Loan A returns 409 without confirmation.
    edit_blocked = await client.patch(
        f"/api/accounts/{loan_b['id']}",
        headers=auth_headers,
        json={"loan_original_amount": 100000},
    )
    assert edit_blocked.status_code == 409, edit_blocked.text
    assert edit_blocked.json()["detail"]["code"] == "duplicate_loan_terms"
    assert edit_blocked.json()["detail"]["existing_account_id"] == loan_a["id"]
    assert edit_blocked.json()["detail"]["name"] == "Loan A"

    # Confirming the edit succeeds.
    edit_confirmed = await client.patch(
        f"/api/accounts/{loan_b['id']}",
        headers=auth_headers,
        json={"loan_original_amount": 100000, "confirm_duplicate_loan": True},
    )
    assert edit_confirmed.status_code == 200, edit_confirmed.text

    # Renaming an already-confirmed duplicate loan (without changing terms) succeeds without re-confirming.
    rename_resp = await client.patch(
        f"/api/accounts/{loan_b['id']}",
        headers=auth_headers,
        json={
            "name": "Loan B Renamed",
            "loan_original_amount": 100000,
            "loan_interest_rate": 6,
            "loan_rate_period": "yearly_nominal",
            "loan_term_months": 360,
            "loan_amortization": "price",
            "loan_first_payment_date": first_payment.isoformat(),
        },
    )
    assert rename_resp.status_code == 200, rename_resp.text

    # 2. Retyping an empty checking account into a loan with Loan A's terms returns 409 unless confirmed.
    empty_checking = (
        await client.post(
            "/api/accounts",
            headers=auth_headers,
            json={"name": "Empty Checking", "type": "checking", "balance": 0, "currency": "USD"},
        )
    ).json()
    retype_blocked = await client.patch(
        f"/api/accounts/{empty_checking['id']}",
        headers=auth_headers,
        json={
            "type": "loan",
            "loan_original_amount": 100000,
            "loan_interest_rate": 6,
            "loan_rate_period": "yearly_nominal",
            "loan_term_months": 360,
            "loan_amortization": "price",
            "loan_first_payment_date": first_payment.isoformat(),
        },
    )
    assert retype_blocked.status_code == 409, retype_blocked.text
    retype_confirmed = await client.patch(
        f"/api/accounts/{empty_checking['id']}",
        headers=auth_headers,
        json={
            "type": "loan",
            "loan_original_amount": 100000,
            "loan_interest_rate": 6,
            "loan_rate_period": "yearly_nominal",
            "loan_term_months": 360,
            "loan_amortization": "price",
            "loan_first_payment_date": first_payment.isoformat(),
            "confirm_duplicate_loan": True,
        },
    )
    assert retype_confirmed.status_code == 200, retype_confirmed.text

    # 3. Reopening a closed loan when another active loan shares its terms returns 409 unless confirmed.
    loan_c = await _loan(
        client,
        auth_headers,
        name="Loan C",
        balance=50000,
        balance_date=balance_date.isoformat(),
        currency="USD",
        loan_original_amount=50000,
        loan_interest_rate=5,
        loan_rate_period="yearly_nominal",
        loan_term_months=120,
        loan_amortization="sac",
        loan_first_payment_date=first_payment.isoformat(),
    )
    closed_c = await client.post(f"/api/accounts/{loan_c['id']}/close", headers=auth_headers)
    assert closed_c.status_code == 200, closed_c.text

    loan_d = await _loan(
        client,
        auth_headers,
        name="Loan D",
        balance=50000,
        balance_date=balance_date.isoformat(),
        currency="USD",
        loan_original_amount=50000,
        loan_interest_rate=5,
        loan_rate_period="yearly_nominal",
        loan_term_months=120,
        loan_amortization="sac",
        loan_first_payment_date=first_payment.isoformat(),
    )
    reopen_blocked = await client.post(
        f"/api/accounts/{loan_c['id']}/reopen", headers=auth_headers
    )
    assert reopen_blocked.status_code == 409, reopen_blocked.text
    assert reopen_blocked.json()["detail"]["code"] == "duplicate_loan_terms"
    assert reopen_blocked.json()["detail"]["existing_account_id"] == loan_d["id"]
    assert reopen_blocked.json()["detail"]["existing_account_name"] == "Loan D"

    reopen_confirmed = await client.post(
        f"/api/accounts/{loan_c['id']}/reopen",
        headers=auth_headers,
        params={"confirm_duplicate_loan": "true"},
    )
    assert reopen_confirmed.status_code == 200, reopen_confirmed.text
    assert reopen_confirmed.json()["is_closed"] is False


@pytest.mark.asyncio
async def test_editing_loan_can_opt_in_to_regenerate_past_payments_on_existing_and_dedicated_checking(
    client: AsyncClient, auth_headers, monkeypatch: pytest.MonkeyPatch
):
    _freeze_today(monkeypatch, date(2026, 3, 25))
    balance_date = date(2025, 12, 15)
    first_payment = date(2026, 1, 10)

    cat = (
        await client.post(
            "/api/categories",
            headers=auth_headers,
            json={"name": "Mortgage Bills", "icon": "home", "color": "#22c55e"},
        )
    ).json()

    # Case 1: Existing checking account with a user transaction.
    checking = (
        await client.post(
            "/api/accounts",
            headers=auth_headers,
            json={
                "name": "Existing Edit Checking",
                "type": "checking",
                "balance": 5000,
                "balance_date": balance_date.isoformat(),
                "currency": "USD",
            },
        )
    ).json()
    groceries = (
        await client.post(
            "/api/transactions",
            headers=auth_headers,
            json={
                "account_id": checking["id"],
                "description": "Groceries",
                "amount": 50.00,
                "currency": "USD",
                "date": "2026-01-20",
                "type": "debit",
            },
        )
    ).json()

    loan = await _loan(
        client,
        auth_headers,
        name="Editable SAC Loan",
        balance=1200,
        balance_date=balance_date.isoformat(),
        currency="USD",
        loan_original_amount=1200,
        loan_interest_rate=0,
        loan_rate_period="monthly",
        loan_term_months=12,
        loan_amortization="sac",
        loan_first_payment_date=first_payment.isoformat(),
        generate_past_payments=True,
        past_payments_account_id=checking["id"],
        past_payments_category_id=cat["id"],
    )

    # Editing WITHOUT regenerate_past_payments leaves checking payments untouched.
    edit_no_regen = await client.patch(
        f"/api/accounts/{loan['id']}",
        headers=auth_headers,
        json={"loan_original_amount": 2400, "balance": 2400, "balance_date": balance_date.isoformat()},
    )
    assert edit_no_regen.status_code == 200, edit_no_regen.text
    txs_unchanged = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": checking["id"], "limit": 50},
        )
    ).json()["items"]
    assert sorted(tx["amount"] for tx in txs_unchanged if tx["source"] == "loan_generated") == [
        "100.00",
        "100.00",
        "100.00",
    ]

    # Editing WITH regenerate_past_payments=True replaces only the loan's generated
    # debits with the new 200.00/mo schedule, preserves category, and leaves Groceries untouched.
    edit_regen = await client.patch(
        f"/api/accounts/{loan['id']}",
        headers=auth_headers,
        json={
            "loan_original_amount": 2400,
            "balance": 2400,
            "balance_date": balance_date.isoformat(),
            "regenerate_past_payments": True,
        },
    )
    assert edit_regen.status_code == 200, edit_regen.text

    txs_after = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": checking["id"], "limit": 50},
        )
    ).json()["items"]
    gen_after = [tx for tx in txs_after if tx["source"] == "loan_generated"]
    assert len(gen_after) == 3
    assert all(tx["amount"] == "200.00" for tx in gen_after)
    assert all(tx["category_id"] == cat["id"] for tx in gen_after)
    assert groceries["id"] in {tx["id"] for tx in txs_after}

    checking_after = (
        await client.get(f"/api/accounts/{checking['id']}", headers=auth_headers)
    ).json()
    assert checking_after["current_balance"] == pytest.approx(5000.00 - 50.00 - 600.00)
    loan_after = (await client.get(f"/api/accounts/{loan['id']}", headers=auth_headers)).json()
    assert loan_after["current_balance"] == pytest.approx(-1800.00)

    # Adding a hand-entered breakdown blocks regeneration with 400.
    manual_alloc = await client.put(
        f"/api/mortgage-payments/{groceries['id']}",
        headers=auth_headers,
        json={
            "allocations": [
                {
                    "loan_account_id": loan["id"],
                    "principal_amount": "50.00",
                    "interest_amount": "0.00",
                }
            ]
        },
    )
    assert manual_alloc.status_code == 200, manual_alloc.text
    blocked = await client.patch(
        f"/api/accounts/{loan['id']}",
        headers=auth_headers,
        json={"loan_original_amount": 3600, "regenerate_past_payments": True},
    )
    assert blocked.status_code == 400

    # Case 2: Auto-created dedicated paying account keeps its opening balance synced to 0 net worth.
    dedicated_loan = await _loan(
        client,
        auth_headers,
        name="Dedicated Editable Loan",
        balance=1200,
        balance_date=balance_date.isoformat(),
        currency="USD",
        loan_original_amount=1200,
        loan_interest_rate=0,
        loan_rate_period="monthly",
        loan_term_months=12,
        loan_amortization="sac",
        loan_first_payment_date=first_payment.isoformat(),
        generate_past_payments=True,
        create_past_payments_account=True,
        past_payments_account_name="Dedicated Payer",
    )
    all_accounts = (await client.get("/api/accounts", headers=auth_headers)).json()
    dedicated_payer = next(acc for acc in all_accounts if acc["name"] == "Dedicated Payer")
    assert dedicated_payer["current_balance"] == pytest.approx(0.0)

    regen_dedicated = await client.patch(
        f"/api/accounts/{dedicated_loan['id']}",
        headers=auth_headers,
        json={
            "loan_original_amount": 1800,
            "balance": 1800,
            "balance_date": balance_date.isoformat(),
            "regenerate_past_payments": True,
        },
    )
    assert regen_dedicated.status_code == 200, regen_dedicated.text

    dedicated_txs = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": dedicated_payer["id"], "limit": 50},
        )
    ).json()["items"]
    dedicated_gen = [tx for tx in dedicated_txs if tx["source"] == "loan_generated"]
    assert len(dedicated_gen) == 3
    assert all(tx["amount"] == "150.00" for tx in dedicated_gen)

    dedicated_after = (
        await client.get(f"/api/accounts/{dedicated_payer['id']}", headers=auth_headers)
    ).json()
    assert dedicated_after["current_balance"] == pytest.approx(0.0)
    dedicated_loan_after = (
        await client.get(f"/api/accounts/{dedicated_loan['id']}", headers=auth_headers)
    ).json()
    assert dedicated_loan_after["current_balance"] == pytest.approx(-1350.00)


@pytest.mark.asyncio
async def test_coverage_halt_preserves_positive_and_negative_in_force_readjustments(
    client: AsyncClient, auth_headers, monkeypatch: pytest.MonkeyPatch
):
    _freeze_today(monkeypatch, date(2026, 3, 15))
    balance_date = date(2026, 1, 1)
    first_payment = date(2026, 1, 10)

    # Contract: 10,000 over 12m @ 1%/mo Price (~888.49/mo).
    # Entered debt 100,000 accrues 1,000/mo interest > 888.49 => coverage halt on installment #1.
    # Positive readjustments (+10% on Jan 5, +5% on Feb 5) are in force by Mar 15;
    # Apr 5 (+3%) is still in the future and must not be posted.
    pos_loan = await _loan(
        client,
        auth_headers,
        name="Coverage Halt Positive",
        balance=100000,
        balance_date=balance_date.isoformat(),
        currency="USD",
        loan_original_amount=10000,
        loan_interest_rate=1,
        loan_rate_period="monthly",
        loan_term_months=12,
        loan_amortization="price",
        loan_first_payment_date=first_payment.isoformat(),
        loan_readjustments=[
            {"date": "2026-01-05", "percent": 10},
            {"date": "2026-02-05", "percent": 5},
            {"date": "2026-04-05", "percent": 3},
        ],
        generate_past_payments=True,
    )
    pos_txs = sorted(
        (
            await client.get(
                "/api/transactions",
                headers=auth_headers,
                params={"account_id": pos_loan["id"], "limit": 50},
            )
        ).json()["items"],
        key=lambda tx: tx["date"],
    )
    pos_gen = [tx for tx in pos_txs if tx["source"] == "loan_generated"]
    assert [(tx["date"], tx["type"], tx["amount"], tx["exclude_from_pnl"]) for tx in pos_gen] == [
        ("2026-01-05", "debit", "10000.00", True),
        ("2026-02-05", "debit", "5500.00", True),
    ]
    pos_after = (await client.get(f"/api/accounts/{pos_loan['id']}", headers=auth_headers)).json()
    assert pos_after["current_balance"] == pytest.approx(-115500.00)

    # Negative readjustment (-10% on Jan 5) under the same coverage halt must also
    # be posted so ledger debt drops from 100,000 to 90,000 instead of staying too high.
    neg_loan = await _loan(
        client,
        auth_headers,
        name="Coverage Halt Negative",
        balance=100000,
        balance_date=balance_date.isoformat(),
        currency="USD",
        loan_original_amount=10000,
        loan_interest_rate=1,
        loan_rate_period="monthly",
        loan_term_months=12,
        loan_amortization="price",
        loan_first_payment_date=first_payment.isoformat(),
        loan_readjustments=[
            {"date": "2026-01-05", "percent": -10},
        ],
        generate_past_payments=True,
    )
    neg_txs = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": neg_loan["id"], "limit": 50},
        )
    ).json()["items"]
    neg_gen = [tx for tx in neg_txs if tx["source"] == "loan_generated"]
    assert [(tx["date"], tx["type"], tx["amount"], tx["exclude_from_pnl"]) for tx in neg_gen] == [
        ("2026-01-05", "credit", "10000.00", True),
    ]
    neg_after = (await client.get(f"/api/accounts/{neg_loan['id']}", headers=auth_headers)).json()
    assert neg_after["current_balance"] == pytest.approx(-90000.00)


@pytest.mark.asyncio
async def test_regenerating_after_rate_change_keeps_previously_linked_manual_payments_paid(
    client: AsyncClient, auth_headers, monkeypatch: pytest.MonkeyPatch
):
    _freeze_today(monkeypatch, date(2026, 3, 25))
    balance_date = date(2025, 2, 15)
    first_payment = date(2025, 3, 10)

    checking = (
        await client.post(
            "/api/accounts",
            headers=auth_headers,
            json={
                "name": "Mixed Payments Checking",
                "type": "checking",
                "balance": 50000,
                "balance_date": balance_date.isoformat(),
                "currency": "USD",
            },
        )
    ).json()

    # 100,000 over 240m at 8% yearly_effective Price => 819.15/mo.
    # Enter the first 6 installments by hand before creating the loan.
    manual_dates = [
        "2025-03-10",
        "2025-04-10",
        "2025-05-10",
        "2025-06-10",
        "2025-07-10",
        "2025-08-10",
    ]
    manual_ids: list[str] = []
    for pay_date in manual_dates:
        tx = (
            await client.post(
                "/api/transactions",
                headers=auth_headers,
                json={
                    "account_id": checking["id"],
                    "description": f"Manual mortgage {pay_date}",
                    "amount": "819.15",
                    "currency": "USD",
                    "date": pay_date,
                    "type": "debit",
                },
            )
        ).json()
        manual_ids.append(tx["id"])

    # 13 installments fall in (2025-02-15, 2026-03-25]: 6 linked + 7 generated.
    loan = await _loan(
        client,
        auth_headers,
        name="Rate Change Loan",
        balance=100000,
        balance_date=balance_date.isoformat(),
        currency="USD",
        loan_original_amount=100000,
        loan_interest_rate=8,
        loan_rate_period="yearly_effective",
        loan_term_months=240,
        loan_amortization="price",
        loan_first_payment_date=first_payment.isoformat(),
        generate_past_payments=True,
        past_payments_account_id=checking["id"],
    )

    txs_initial = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": checking["id"], "limit": 50},
        )
    ).json()["items"]
    assert len(txs_initial) == 13
    gen_initial = [tx for tx in txs_initial if tx["source"] == "loan_generated"]
    assert len(gen_initial) == 7
    assert all(tx["amount"] == "819.15" for tx in gen_initial)

    # Change rate to 8.5% (848.04/mo) and regenerate: the 6 hand-entered months
    # stay paid without duplicate debits; only the other 7 months are generated.
    regen_up = await client.patch(
        f"/api/accounts/{loan['id']}",
        headers=auth_headers,
        json={"loan_interest_rate": 8.5, "regenerate_past_payments": True},
    )
    assert regen_up.status_code == 200, regen_up.text

    txs_after_up = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": checking["id"], "limit": 50},
        )
    ).json()["items"]
    assert len(txs_after_up) == 13
    assert len({tx["date"] for tx in txs_after_up}) == 13

    manual_after_up = [tx for tx in txs_after_up if tx["id"] in manual_ids]
    gen_after_up = [tx for tx in txs_after_up if tx["source"] == "loan_generated"]
    assert len(manual_after_up) == 6
    assert all(tx["amount"] == "819.15" for tx in manual_after_up)
    assert len(gen_after_up) == 7
    assert all(tx["amount"] == "848.04" for tx in gen_after_up)
    assert sorted(tx["date"] for tx in gen_after_up) == [
        "2025-09-10",
        "2025-10-10",
        "2025-11-10",
        "2025-12-10",
        "2026-01-10",
        "2026-02-10",
        "2026-03-10",
    ]

    # Each preserved manual payment is re-linked with a valid breakdown summing to 819.15.
    for mid in manual_ids:
        alloc_resp = await client.get(
            f"/api/mortgage-payments/{mid}", headers=auth_headers
        )
        assert alloc_resp.status_code == 200, alloc_resp.text
        alloc_data = alloc_resp.json()
        assert len(alloc_data["allocations"]) == 1
        assert alloc_data["allocations"][0]["loan_account_id"] == loan["id"]
        assert alloc_data["principal_total"] + alloc_data["interest_total"] == pytest.approx(
            819.15
        )
        assert alloc_data["principal_total"] > 0

    checking_after_up = (
        await client.get(f"/api/accounts/{checking['id']}", headers=auth_headers)
    ).json()
    assert checking_after_up["current_balance"] == pytest.approx(
        50000.00 - 6 * 819.15 - 7 * 848.04
    )

    # Regenerating again with a much lower rate (4%, ~602.07/mo, >20% below 819.15)
    # still preserves the 6 linked manual payments and replaces only the 7 generated ones.
    regen_down = await client.patch(
        f"/api/accounts/{loan['id']}",
        headers=auth_headers,
        json={"loan_interest_rate": 4.0, "regenerate_past_payments": True},
    )
    assert regen_down.status_code == 200, regen_down.text

    txs_after_down = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": checking["id"], "limit": 50},
        )
    ).json()["items"]
    assert len(txs_after_down) == 13
    gen_after_down = [tx for tx in txs_after_down if tx["source"] == "loan_generated"]
    assert len(gen_after_down) == 7
    assert {tx["id"] for tx in txs_after_down if tx["source"] != "loan_generated"} == set(
        manual_ids
    )

    # Deleting the loan with undo_generated_payments=true removes only the 7
    # generated payments and leaves all 6 manual payments intact without breakdowns.
    delete_resp = await client.delete(
        f"/api/accounts/{loan['id']}",
        headers=auth_headers,
        params={"undo_generated_payments": "true"},
    )
    assert delete_resp.status_code == 204, delete_resp.text

    txs_after_delete = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": checking["id"], "limit": 50},
        )
    ).json()["items"]
    assert {tx["id"] for tx in txs_after_delete} == set(manual_ids)
    checking_after_delete = (
        await client.get(f"/api/accounts/{checking['id']}", headers=auth_headers)
    ).json()
    assert checking_after_delete["current_balance"] == pytest.approx(50000.00 - 6 * 819.15)


@pytest.mark.asyncio
async def test_regenerating_keeps_previously_linked_bundled_manual_payments_paid(
    client: AsyncClient, auth_headers, monkeypatch: pytest.MonkeyPatch
):
    _freeze_today(monkeypatch, date(2026, 3, 25))
    balance_date = date(2025, 2, 15)
    first_payment = date(2025, 3, 10)

    checking = (
        await client.post(
            "/api/accounts",
            headers=auth_headers,
            json={
                "name": "Bundled Payments Checking",
                "type": "checking",
                "balance": 50000,
                "balance_date": balance_date.isoformat(),
                "currency": "USD",
            },
        )
    ).json()

    # 100,000 over 240m at 8% yearly_nominal Price => 836.44/mo.
    # Enter 6 monthly payments of 850.00 by hand (bundled with insurance/fees,
    # so they are matched and skipped without linking rather than allocated).
    manual_dates = [
        "2025-03-10",
        "2025-04-10",
        "2025-05-10",
        "2025-06-10",
        "2025-07-10",
        "2025-08-10",
    ]
    manual_ids: list[str] = []
    for pay_date in manual_dates:
        tx = (
            await client.post(
                "/api/transactions",
                headers=auth_headers,
                json={
                    "account_id": checking["id"],
                    "description": f"Mortgage + insurance {pay_date}",
                    "amount": "850.00",
                    "currency": "USD",
                    "date": pay_date,
                    "type": "debit",
                },
            )
        ).json()
        manual_ids.append(tx["id"])

    # 13 installments in (2025-02-15, 2026-03-25]: 6 skipped + 7 generated.
    loan = await _loan(
        client,
        auth_headers,
        name="Bundled Rate Change Loan",
        balance=100000,
        balance_date=balance_date.isoformat(),
        currency="USD",
        loan_original_amount=100000,
        loan_interest_rate=8,
        loan_rate_period="yearly_nominal",
        loan_term_months=240,
        loan_amortization="price",
        loan_first_payment_date=first_payment.isoformat(),
        generate_past_payments=True,
        past_payments_account_id=checking["id"],
    )

    txs_initial = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": checking["id"], "limit": 50},
        )
    ).json()["items"]
    assert len(txs_initial) == 13
    gen_initial = [tx for tx in txs_initial if tx["source"] == "loan_generated"]
    assert len(gen_initial) == 7
    assert all(tx["amount"] == "836.44" for tx in gen_initial)
    for mid in manual_ids:
        alloc_data = (
            await client.get(f"/api/mortgage-payments/{mid}", headers=auth_headers)
        ).json()
        assert len(alloc_data["allocations"]) == 1
        assert alloc_data["allocations"][0]["loan_account_id"] == loan["id"]
        assert alloc_data["fees_total"] == pytest.approx(13.56)
        assert (
            alloc_data["principal_total"]
            + alloc_data["interest_total"]
            + alloc_data["fees_total"]
        ) == pytest.approx(850.00)

    # Change rate to 8.5% (867.82/mo) and regenerate: the 6 hand-entered 850.00
    # months stay linked without duplicate debits; only the other 7 are generated.
    regen_85 = await client.patch(
        f"/api/accounts/{loan['id']}",
        headers=auth_headers,
        json={"loan_interest_rate": 8.5, "regenerate_past_payments": True},
    )
    assert regen_85.status_code == 200, regen_85.text

    txs_85 = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": checking["id"], "limit": 50},
        )
    ).json()["items"]
    assert len(txs_85) == 13
    assert len({tx["date"] for tx in txs_85}) == 13
    gen_85 = [tx for tx in txs_85 if tx["source"] == "loan_generated"]
    assert len(gen_85) == 7
    assert all(tx["amount"] == "867.82" for tx in gen_85)
    assert {tx["id"] for tx in txs_85 if tx["source"] != "loan_generated"} == set(manual_ids)
    # Bundled payments remain linked with valid breakdowns summing to 850.00.
    for mid in manual_ids:
        alloc_data = (
            await client.get(f"/api/mortgage-payments/{mid}", headers=auth_headers)
        ).json()
        assert len(alloc_data["allocations"]) == 1
        assert alloc_data["allocations"][0]["loan_account_id"] == loan["id"]
        assert (
            alloc_data["principal_total"]
            + alloc_data["interest_total"]
            + alloc_data["fees_total"]
        ) == pytest.approx(850.00)

    checking_85 = (
        await client.get(f"/api/accounts/{checking['id']}", headers=auth_headers)
    ).json()
    assert checking_85["current_balance"] == pytest.approx(
        50000.00 - 6 * 850.00 - 7 * 867.82
    )
    schedule_85 = (
        await client.get(f"/api/accounts/{loan['id']}/loan-schedule", headers=auth_headers)
    ).json()
    assert schedule_85["current_debt"] == schedule_85["installments"][12]["balance"]

    # Regenerate again with a steep rate jump (15%, 1316.79/mo) and a shorter
    # term (120m at 8%, 1213.28/mo): those 6 months still stay paid with zero duplicates.
    regen_15 = await client.patch(
        f"/api/accounts/{loan['id']}",
        headers=auth_headers,
        json={"loan_interest_rate": 15, "regenerate_past_payments": True},
    )
    assert regen_15.status_code == 200, regen_15.text
    txs_15 = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": checking["id"], "limit": 50},
        )
    ).json()["items"]
    assert len(txs_15) == 13
    gen_15 = [tx for tx in txs_15 if tx["source"] == "loan_generated"]
    assert len(gen_15) == 7
    assert all(tx["amount"] == "1316.79" for tx in gen_15)

    regen_120m = await client.patch(
        f"/api/accounts/{loan['id']}",
        headers=auth_headers,
        json={"loan_interest_rate": 8, "loan_term_months": 120, "regenerate_past_payments": True},
    )
    assert regen_120m.status_code == 200, regen_120m.text
    txs_120m = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": checking["id"], "limit": 50},
        )
    ).json()["items"]
    assert len(txs_120m) == 13
    gen_120m = [tx for tx in txs_120m if tx["source"] == "loan_generated"]
    assert len(gen_120m) == 7
    assert all(tx["amount"] == "1213.28" for tx in gen_120m)
    checking_120m = (
        await client.get(f"/api/accounts/{checking['id']}", headers=auth_headers)
    ).json()
    assert checking_120m["current_balance"] == pytest.approx(
        50000.00 - 6 * 850.00 - 7 * 1213.28
    )

    # Deleting the loan with undo_generated_payments=true removes only the 7
    # generated payments and leaves the 6 manual 850.00 payments untouched.
    delete_resp = await client.delete(
        f"/api/accounts/{loan['id']}",
        headers=auth_headers,
        params={"undo_generated_payments": "true"},
    )
    assert delete_resp.status_code == 204, delete_resp.text
    txs_after_delete = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": checking["id"], "limit": 50},
        )
    ).json()["items"]
    assert {tx["id"] for tx in txs_after_delete} == set(manual_ids)
    checking_after_delete = (
        await client.get(f"/api/accounts/{checking['id']}", headers=auth_headers)
    ).json()
    assert checking_after_delete["current_balance"] == pytest.approx(50000.00 - 6 * 850.00)


@pytest.mark.asyncio
async def test_per_installment_suggest_and_link_on_create_and_edit_preview(
    client: AsyncClient, auth_headers, monkeypatch: pytest.MonkeyPatch
):
    _freeze_today(monkeypatch, date(2026, 4, 25))
    balance_date = date(2025, 12, 15)
    first_payment = date(2026, 1, 10)

    checking = (
        await client.post(
            "/api/accounts",
            headers=auth_headers,
            json={
                "name": "Suggest Link Checking",
                "type": "checking",
                "balance": 20000,
                "balance_date": balance_date.isoformat(),
                "currency": "USD",
            },
        )
    ).json()

    # 100,000 over 240m @ 8% yearly_nominal Price => 836.44/mo (Jan, Feb, Mar, Apr).
    # Jan has TWO candidate debits near Jan 10 (user can pick the bundled 850.00 one!).
    jan_wrong = (
        await client.post(
            "/api/transactions",
            headers=auth_headers,
            json={
                "account_id": checking["id"],
                "description": "Unrelated bill Jan",
                "amount": "836.44",
                "currency": "USD",
                "date": "2026-01-10",
                "type": "debit",
            },
        )
    ).json()
    jan_real = (
        await client.post(
            "/api/transactions",
            headers=auth_headers,
            json={
                "account_id": checking["id"],
                "description": "Real mortgage + insurance Jan",
                "amount": "850.00",
                "currency": "USD",
                "date": "2026-01-11",
                "type": "debit",
            },
        )
    ).json()
    # Feb has a candidate debit that the user will explicitly choose "generate" instead.
    feb_unrelated = (
        await client.post(
            "/api/transactions",
            headers=auth_headers,
            json={
                "account_id": checking["id"],
                "description": "Contractor Feb",
                "amount": "840.00",
                "currency": "USD",
                "date": "2026-02-10",
                "type": "debit",
            },
        )
    ).json()
    # Mar has a pending payment (non-linkable -> recommended_action == "skip").
    mar_pending = (
        await client.post(
            "/api/transactions",
            headers=auth_headers,
            json={
                "account_id": checking["id"],
                "description": "Pending mortgage Mar",
                "amount": "836.44",
                "currency": "USD",
                "date": "2026-03-10",
                "type": "debit",
                "status": "pending",
            },
        )
    ).json()

    preview = await client.post(
        "/api/accounts/loan-past-payments-preview",
        headers=auth_headers,
        json={
            "balance": "100000.00",
            "balance_date": balance_date.isoformat(),
            "currency": "USD",
            "loan_original_amount": "100000.00",
            "loan_interest_rate": "8",
            "loan_rate_period": "yearly_nominal",
            "loan_term_months": 240,
            "loan_first_payment_date": first_payment.isoformat(),
            "loan_amortization": "price",
            "past_payments_account_id": checking["id"],
        },
    )
    assert preview.status_code == 200, preview.text
    pdata = preview.json()
    by_num = {row["number"]: row for row in pdata["matched_payments"]}
    assert set(by_num) == {1, 2, 3}
    # Installment #1 exposes BOTH candidates so the user can pick jan_real instead of jan_wrong.
    assert {c["transaction_id"] for c in by_num[1]["candidates"]} == {
        jan_wrong["id"],
        jan_real["id"],
    }
    assert by_num[1]["recommended_action"] == "link"
    assert by_num[1]["scheduled_amount"] == pytest.approx(836.44)
    assert by_num[2]["recommended_action"] == "link"
    assert by_num[3]["recommended_action"] == "skip"
    assert by_num[3]["candidates"][0]["can_link"] is False

    # Reject linking a pending transaction explicitly.
    bad_link = await client.post(
        "/api/accounts",
        headers=auth_headers,
        json={
            "name": "Bad Link Loan",
            "type": "loan",
            "balance": 100000,
            "balance_date": balance_date.isoformat(),
            "currency": "USD",
            "loan_original_amount": 100000,
            "loan_interest_rate": 8,
            "loan_rate_period": "yearly_nominal",
            "loan_term_months": 240,
            "loan_amortization": "price",
            "loan_first_payment_date": first_payment.isoformat(),
            "generate_past_payments": True,
            "past_payments_account_id": checking["id"],
            "past_payments_resolutions": [
                {"number": 3, "action": "link", "transaction_id": mar_pending["id"]},
            ],
        },
    )
    assert bad_link.status_code == 400

    # Create the loan with explicit per-installment resolutions:
    # - #1: link to jan_real (850.00 -> 13.56 fees)
    # - #2: generate new 836.44 (leaving feb_unrelated untouched)
    # - #3: skip with mar_pending recorded
    # - #4: unmatched -> generated 836.44
    loan = await _loan(
        client,
        auth_headers,
        name="Explicit Resolutions Loan",
        balance=100000,
        balance_date=balance_date.isoformat(),
        currency="USD",
        loan_original_amount=100000,
        loan_interest_rate=8,
        loan_rate_period="yearly_nominal",
        loan_term_months=240,
        loan_amortization="price",
        loan_first_payment_date=first_payment.isoformat(),
        generate_past_payments=True,
        past_payments_account_id=checking["id"],
        past_payments_resolutions=[
            {"number": 1, "action": "link", "transaction_id": jan_real["id"]},
            {"number": 2, "action": "generate"},
            {"number": 3, "action": "skip", "transaction_id": mar_pending["id"]},
        ],
    )

    # jan_real is linked with fees=13.56; jan_wrong and feb_unrelated are untouched.
    jan_real_bd = (
        await client.get(f"/api/mortgage-payments/{jan_real['id']}", headers=auth_headers)
    ).json()
    assert len(jan_real_bd["allocations"]) == 1
    assert jan_real_bd["principal_total"] == pytest.approx(169.77)
    assert jan_real_bd["interest_total"] == pytest.approx(666.67)
    assert jan_real_bd["fees_total"] == pytest.approx(13.56)

    assert (
        await client.get(f"/api/mortgage-payments/{jan_wrong['id']}", headers=auth_headers)
    ).json()["allocations"] == []
    assert (
        await client.get(f"/api/mortgage-payments/{feb_unrelated['id']}", headers=auth_headers)
    ).json()["allocations"] == []

    checking_txs = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": checking["id"], "limit": 50},
        )
    ).json()["items"]
    gen_dates = sorted(tx["date"] for tx in checking_txs if tx["source"] == "loan_generated")
    assert gen_dates == ["2026-02-10", "2026-04-10"]

    # Edit preview with account_id and a new rate (8.5%, 867.82/mo) flags BOTH
    # jan_real (currently_linked=True, can_link=True) and mar_pending (currently_linked=True, can_link=False)!
    edit_preview = await client.post(
        "/api/accounts/loan-past-payments-preview",
        headers=auth_headers,
        json={
            "account_id": loan["id"],
            "balance": "100000.00",
            "balance_date": balance_date.isoformat(),
            "currency": "USD",
            "loan_original_amount": "100000.00",
            "loan_interest_rate": "8.5",
            "loan_rate_period": "yearly_nominal",
            "loan_term_months": 240,
            "loan_first_payment_date": first_payment.isoformat(),
            "loan_amortization": "price",
        },
    )
    assert edit_preview.status_code == 200, edit_preview.text
    ep_by_num = {row["number"]: row for row in edit_preview.json()["matched_payments"]}
    assert ep_by_num[1]["candidates"][0]["transaction_id"] == jan_real["id"]
    assert ep_by_num[1]["candidates"][0]["currently_linked"] is True
    assert ep_by_num[1]["recommended_action"] == "link"
    assert ep_by_num[3]["candidates"][0]["transaction_id"] == mar_pending["id"]
    assert ep_by_num[3]["candidates"][0]["currently_linked"] is True
    assert ep_by_num[3]["recommended_action"] == "skip"
    assert edit_preview.json()["duplicate_loan_detected"] is False

    # Regenerate with explicit resolutions keeping #1 linked, #2 generated, #3 skipped.
    regen = await client.patch(
        f"/api/accounts/{loan['id']}",
        headers=auth_headers,
        json={
            "loan_interest_rate": 8.5,
            "regenerate_past_payments": True,
            "past_payments_resolutions": [
                {"number": 1, "action": "link", "transaction_id": jan_real["id"]},
                {"number": 2, "action": "generate"},
                {"number": 3, "action": "skip", "transaction_id": mar_pending["id"]},
            ],
        },
    )
    assert regen.status_code == 200, regen.text
    checking_after_regen = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": checking["id"], "limit": 50},
        )
    ).json()["items"]
    gen_after_regen = [tx for tx in checking_after_regen if tx["source"] == "loan_generated"]
    assert sorted((tx["date"], tx["amount"]) for tx in gen_after_regen) == [
        ("2026-02-10", "867.82"),
        ("2026-04-10", "867.82"),
    ]

    # Direct PUT /api/mortgage-payments/{id} also supports fees_amount.
    manual_fees_put = await client.put(
        f"/api/mortgage-payments/{feb_unrelated['id']}",
        headers=auth_headers,
        json={
            "allocations": [
                {
                    "loan_account_id": loan["id"],
                    "principal_amount": "200.00",
                    "interest_amount": "600.00",
                    "fees_amount": "40.00",
                }
            ]
        },
    )
    assert manual_fees_put.status_code == 200, manual_fees_put.text
    mf_data = manual_fees_put.json()
    assert mf_data["principal_total"] == pytest.approx(200.0)
    assert mf_data["interest_total"] == pytest.approx(600.0)
    assert mf_data["fees_total"] == pytest.approx(40.0)


@pytest.mark.asyncio
async def test_past_payments_fees_preview_create_and_regenerate(
    client, auth_headers, monkeypatch
):
    """Optional monthly fees/insurance are added on top of scheduled P&I when
    previewing, generating, or regenerating past loan payments."""
    _freeze_today(monkeypatch, date(2026, 4, 20))
    balance_date = date(2025, 12, 15)
    first_payment = date(2026, 1, 10)

    checking = (
        await client.post(
            "/api/accounts",
            headers=auth_headers,
            json={
                "name": "Fees Test Checking",
                "type": "checking",
                "balance": 20000,
                "balance_date": "2025-12-01",
                "currency": "USD",
            },
        )
    ).json()

    # An existing debit that includes $250 of insurance/escrow (>20% above 836.44)
    # should still match installment #1 when past_payments_fees=250 is supplied.
    jan_tx = (
        await client.post(
            "/api/transactions",
            headers=auth_headers,
            json={
                "account_id": checking["id"],
                "description": "Mortgage + escrow Jan",
                "amount": "1086.44",
                "currency": "USD",
                "date": "2026-01-10",
                "type": "debit",
                "status": "posted",
            },
        )
    ).json()

    preview_res = await client.post(
        "/api/accounts/loan-past-payments-preview",
        headers=auth_headers,
        json={
            "balance": "100000.00",
            "balance_date": balance_date.isoformat(),
            "currency": "USD",
            "loan_original_amount": "100000.00",
            "loan_interest_rate": "8",
            "loan_rate_period": "yearly_nominal",
            "loan_term_months": 240,
            "loan_first_payment_date": first_payment.isoformat(),
            "loan_amortization": "price",
            "past_payments_account_id": checking["id"],
            "past_payments_fees": "250.00",
        },
    )
    assert preview_res.status_code == 200, preview_res.text
    pv = preview_res.json()
    assert pv["expense_count"] == 4
    # 4 * (836.44 + 250.00) = 4345.76
    assert pv["expense_total"] == pytest.approx(4345.76)
    assert pv["matched_count"] == 1
    assert pv["matched_payments"][0]["number"] == 1
    assert pv["matched_payments"][0]["fees_amount"] == pytest.approx(250.0)
    assert pv["matched_payments"][0]["candidates"][0]["transaction_id"] == jan_tx["id"]
    # 3 remaining installments * 1086.44 = 3259.32
    assert pv["unmatched_expense_total"] == pytest.approx(3259.32)

    # Create loan with past_payments_fees=250.00 on existing checking account.
    loan = await _loan(
        client,
        auth_headers,
        name="Mortgage With Fees",
        balance=100000,
        balance_date=balance_date.isoformat(),
        currency="USD",
        loan_original_amount=100000,
        loan_interest_rate=8,
        loan_rate_period="yearly_nominal",
        loan_term_months=240,
        loan_amortization="price",
        loan_first_payment_date=first_payment.isoformat(),
        generate_past_payments=True,
        past_payments_account_id=checking["id"],
        past_payments_fees="250.00",
    )

    txs = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": checking["id"], "limit": 50},
        )
    ).json()["items"]
    gen_txs = [tx for tx in txs if tx["source"] == "loan_generated"]
    assert len(gen_txs) == 3
    for tx in gen_txs:
        assert Decimal(tx["amount"]) == Decimal("1086.44")
        bd = (
            await client.get(f"/api/mortgage-payments/{tx['id']}", headers=auth_headers)
        ).json()
        assert bd["fees_total"] == pytest.approx(250.0)
        assert bd["principal_total"] + bd["interest_total"] == pytest.approx(836.44)

    # Linked Jan transaction also got 250.00 fees.
    jan_bd = (
        await client.get(f"/api/mortgage-payments/{jan_tx['id']}", headers=auth_headers)
    ).json()
    assert jan_bd["fees_total"] == pytest.approx(250.0)

    # Edit preview omitting past_payments_fees preserves the 250.00 fees.
    edit_pv = (
        await client.post(
            "/api/accounts/loan-past-payments-preview",
            headers=auth_headers,
            json={
                "account_id": loan["id"],
                "balance": "100000.00",
                "balance_date": balance_date.isoformat(),
                "currency": "USD",
                "loan_original_amount": "100000.00",
                "loan_interest_rate": "8.5",
                "loan_rate_period": "yearly_nominal",
                "loan_term_months": 240,
                "loan_first_payment_date": first_payment.isoformat(),
                "loan_amortization": "price",
            },
        )
    ).json()
    # 4 * (867.82 + 250.00) = 4471.28
    assert edit_pv["expense_total"] == pytest.approx(4471.28)
    assert edit_pv["matched_payments"][0]["fees_amount"] == pytest.approx(250.0)

    # Regenerate omitting past_payments_fees preserves 250.00 on regenerated rows.
    regen_preserve = await client.patch(
        f"/api/accounts/{loan['id']}",
        headers=auth_headers,
        json={"loan_interest_rate": 8.5, "regenerate_past_payments": True},
    )
    assert regen_preserve.status_code == 200, regen_preserve.text
    txs_after_preserve = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": checking["id"], "limit": 50},
        )
    ).json()["items"]
    gen_after_preserve = [tx for tx in txs_after_preserve if tx["source"] == "loan_generated"]
    assert len(gen_after_preserve) == 3
    for tx in gen_after_preserve:
        assert Decimal(tx["amount"]) == Decimal("1117.82")  # 867.82 + 250.00

    # Regenerate passing past_payments_fees=0 clears fees on regenerated rows.
    regen_clear = await client.patch(
        f"/api/accounts/{loan['id']}",
        headers=auth_headers,
        json={
            "loan_interest_rate": 8.5,
            "regenerate_past_payments": True,
            "past_payments_fees": "0.00",
        },
    )
    assert regen_clear.status_code == 200, regen_clear.text
    txs_after_clear = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": checking["id"], "limit": 50},
        )
    ).json()["items"]
    gen_after_clear = [tx for tx in txs_after_clear if tx["source"] == "loan_generated"]
    assert len(gen_after_clear) == 3
    for tx in gen_after_clear:
        assert Decimal(tx["amount"]) == Decimal("867.82")
        bd = (
            await client.get(f"/api/mortgage-payments/{tx['id']}", headers=auth_headers)
        ).json()
        assert bd["fees_total"] == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_past_payments_fees_dedicated_checking_nets_to_zero(
    client, auth_headers, monkeypatch
):
    """A dedicated checking account created for generated payments opens with
    sum(P + I + fees) so its current balance nets to 0."""
    _freeze_today(monkeypatch, date(2026, 3, 20))
    loan = await _loan(
        client,
        auth_headers,
        name="Dedicated Fees Loan",
        balance=100000,
        balance_date="2025-12-15",
        currency="USD",
        loan_original_amount=100000,
        loan_interest_rate=8,
        loan_rate_period="yearly_nominal",
        loan_term_months=240,
        loan_amortization="price",
        loan_first_payment_date="2026-01-10",
        generate_past_payments=True,
        create_past_payments_account=True,
        past_payments_account_name="Dedicated Mortgage Checking",
        past_payments_fees="50.00",
    )

    accounts_list = (await client.get("/api/accounts", headers=auth_headers)).json()
    dedicated = next(a for a in accounts_list if a["name"] == "Dedicated Mortgage Checking")
    # 3 installments * (836.44 + 50.00) = 2659.32 opening balance, 3 debits -> 0 current_balance
    assert Decimal(dedicated["balance"]) == Decimal("2659.32")
    assert dedicated["current_balance"] == pytest.approx(0.0)

    # Regenerating with a new fee updates the dedicated account's opening balance too.
    regen = await client.patch(
        f"/api/accounts/{loan['id']}",
        headers=auth_headers,
        json={
            "loan_interest_rate": 8.5,
            "regenerate_past_payments": True,
            "past_payments_fees": "75.00",
        },
    )
    assert regen.status_code == 200, regen.text
    updated_dedicated = (
        await client.get(f"/api/accounts/{dedicated['id']}", headers=auth_headers)
    ).json()
    # 3 * (867.82 + 75.00) = 2828.46
    assert Decimal(updated_dedicated["balance"]) == Decimal("2828.46")
    assert updated_dedicated["current_balance"] == pytest.approx(0.0)

    # Deleting the loan with undo_generated_payments=true also cleanly deletes
    # the dedicated checking account and all of its transactions (including opening balance).
    del_res = await client.delete(
        f"/api/accounts/{loan['id']}",
        headers=auth_headers,
        params={"undo_generated_payments": "true"},
    )
    assert del_res.status_code == 204, del_res.text

    assert (await client.get(f"/api/accounts/{loan['id']}", headers=auth_headers)).status_code == 404
    assert (
        await client.get(f"/api/accounts/{dedicated['id']}", headers=auth_headers)
    ).status_code == 404
    remaining_accounts = (await client.get("/api/accounts", headers=auth_headers)).json()
    assert all(a["id"] != dedicated["id"] for a in remaining_accounts)
    remaining_txs = (
        await client.get("/api/transactions", headers=auth_headers, params={"limit": 50})
    ).json()["items"]
    assert all(tx["account_id"] != dedicated["id"] for tx in remaining_txs)


@pytest.mark.asyncio
async def test_delete_loan_with_dedicated_payer_preserves_account_when_undo_off_or_user_added_tx(
    client, auth_headers, monkeypatch
):
    """A dedicated checking account is kept when undo_generated_payments=false,
    or when the user added their own transaction to that checking account."""
    _freeze_today(monkeypatch, date(2026, 3, 20))

    # Case 1: undo_generated_payments=false keeps the dedicated account and its payments.
    loan1 = await _loan(
        client,
        auth_headers,
        name="Keep Dedicated Loan",
        balance=100000,
        balance_date="2025-12-15",
        currency="USD",
        loan_original_amount=100000,
        loan_interest_rate=8,
        loan_rate_period="yearly_nominal",
        loan_term_months=240,
        loan_amortization="price",
        loan_first_payment_date="2026-01-10",
        generate_past_payments=True,
        create_past_payments_account=True,
        past_payments_account_name="Keep Dedicated Checking",
    )
    accounts1 = (await client.get("/api/accounts", headers=auth_headers)).json()
    dedicated1 = next(a for a in accounts1 if a["name"] == "Keep Dedicated Checking")

    del1 = await client.delete(
        f"/api/accounts/{loan1['id']}",
        headers=auth_headers,
        params={"undo_generated_payments": "false"},
    )
    assert del1.status_code == 204, del1.text
    assert (
        await client.get(f"/api/accounts/{dedicated1['id']}", headers=auth_headers)
    ).status_code == 200
    txs1 = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": dedicated1["id"], "limit": 50},
        )
    ).json()["items"]
    assert len(txs1) == 3

    # Case 2: user added another transaction to the dedicated checking account ->
    # undo_generated_payments=true deletes only the generated payments and keeps the account.
    loan2 = await _loan(
        client,
        auth_headers,
        name="Used Dedicated Loan",
        balance=100000,
        balance_date="2025-12-15",
        currency="USD",
        loan_original_amount=100000,
        loan_interest_rate=8,
        loan_rate_period="yearly_nominal",
        loan_term_months=240,
        loan_amortization="price",
        loan_first_payment_date="2026-01-10",
        generate_past_payments=True,
        create_past_payments_account=True,
        past_payments_account_name="Used Dedicated Checking",
    )
    accounts2 = (await client.get("/api/accounts", headers=auth_headers)).json()
    dedicated2 = next(a for a in accounts2 if a["name"] == "Used Dedicated Checking")
    manual_tx = (
        await client.post(
            "/api/transactions",
            headers=auth_headers,
            json={
                "account_id": dedicated2["id"],
                "description": "Unrelated grocery",
                "amount": "42.00",
                "currency": "USD",
                "date": "2026-02-01",
                "type": "debit",
                "status": "posted",
            },
        )
    ).json()

    del2 = await client.delete(
        f"/api/accounts/{loan2['id']}",
        headers=auth_headers,
        params={"undo_generated_payments": "true"},
    )
    assert del2.status_code == 204, del2.text
    dedicated2_after = await client.get(f"/api/accounts/{dedicated2['id']}", headers=auth_headers)
    assert dedicated2_after.status_code == 200
    # Generated opening balance was removed along with the generated debits,
    # leaving only the user's -42.00 grocery transaction.
    assert dedicated2_after.json()["current_balance"] == pytest.approx(-42.00)
    assert Decimal(dedicated2_after.json()["balance"]) == Decimal("0.00")
    txs2 = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": dedicated2["id"], "include_opening_balance": "true", "limit": 50},
        )
    ).json()["items"]
    assert [tx["id"] for tx in txs2] == [manual_tx["id"]]

    # Case 3: 13-month loan (13 x 836.44 = 10,873.72) on a dedicated checking
    # account + a 500.00 credit -> deleting the loan with
    # undo_generated_payments=true removes both the 13 generated debits and the
    # 10,873.72 generated opening balance, leaving 500.00 (not 11,373.72).
    loan3 = await _loan(
        client,
        auth_headers,
        name="Credit Dedicated Loan",
        balance=100000,
        balance_date="2025-02-15",
        currency="USD",
        loan_original_amount=100000,
        loan_interest_rate=8,
        loan_rate_period="yearly_nominal",
        loan_term_months=240,
        loan_amortization="price",
        loan_first_payment_date="2025-03-10",
        generate_past_payments=True,
        create_past_payments_account=True,
        past_payments_account_name="Credit Dedicated Checking",
    )
    accounts3 = (await client.get("/api/accounts", headers=auth_headers)).json()
    dedicated3 = next(a for a in accounts3 if a["name"] == "Credit Dedicated Checking")
    assert Decimal(dedicated3["balance"]) == Decimal("10873.72")
    credit_tx = (
        await client.post(
            "/api/transactions",
            headers=auth_headers,
            json={
                "account_id": dedicated3["id"],
                "description": "Deposit",
                "amount": "500.00",
                "currency": "USD",
                "date": "2026-02-01",
                "type": "credit",
                "status": "posted",
            },
        )
    ).json()
    assert (
        await client.get(f"/api/accounts/{dedicated3['id']}", headers=auth_headers)
    ).json()["current_balance"] == pytest.approx(500.00)

    del3 = await client.delete(
        f"/api/accounts/{loan3['id']}",
        headers=auth_headers,
        params={"undo_generated_payments": "true"},
    )
    assert del3.status_code == 204, del3.text
    dedicated3_after = (
        await client.get(f"/api/accounts/{dedicated3['id']}", headers=auth_headers)
    ).json()
    assert dedicated3_after["current_balance"] == pytest.approx(500.00)
    assert Decimal(dedicated3_after["balance"]) == Decimal("0.00")
    txs3 = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": dedicated3["id"], "include_opening_balance": "true", "limit": 50},
        )
    ).json()["items"]
    assert [tx["id"] for tx in txs3] == [credit_tx["id"]]


@pytest.mark.asyncio
async def test_preview_rejects_mismatched_currency_and_regenerate_keeps_owner_language(
    client: AsyncClient,
    session: AsyncSession,
    auth_headers,
    test_user: User,
    test_workspace: Workspace,
    monkeypatch: pytest.MonkeyPatch,
):
    """Preview enforces matching loan/payer currency, and regenerating past
    payments as another workspace member keeps the loan owner's language."""
    from sqlalchemy import select

    _freeze_today(monkeypatch, date(2026, 3, 20))
    test_user.preferences = {**(test_user.preferences or {}), "language": "pt-BR"}
    await session.commit()

    eur_checking = (
        await client.post(
            "/api/accounts",
            headers=auth_headers,
            json={
                "name": "EUR Checking",
                "type": "checking",
                "balance": 5000,
                "balance_date": "2025-12-01",
                "currency": "EUR",
            },
        )
    ).json()

    mismatch = await client.post(
        "/api/accounts/loan-past-payments-preview",
        headers=auth_headers,
        json={
            "balance": "100000.00",
            "balance_date": "2025-12-15",
            "currency": "USD",
            "loan_original_amount": "100000.00",
            "loan_interest_rate": "8",
            "loan_rate_period": "yearly_nominal",
            "loan_term_months": 240,
            "loan_first_payment_date": "2026-01-10",
            "loan_amortization": "price",
            "past_payments_account_id": eur_checking["id"],
        },
    )
    assert mismatch.status_code == 400
    assert "currency" in mismatch.json()["detail"].lower()

    usd_checking = (
        await client.post(
            "/api/accounts",
            headers=auth_headers,
            json={
                "name": "USD Checking",
                "type": "checking",
                "balance": 20000,
                "balance_date": "2025-12-01",
                "currency": "USD",
            },
        )
    ).json()

    loan = await _loan(
        client,
        auth_headers,
        name="Casa",
        balance=100000,
        balance_date="2025-12-15",
        currency="USD",
        loan_original_amount=100000,
        loan_interest_rate=8,
        loan_rate_period="yearly_nominal",
        loan_term_months=240,
        loan_amortization="price",
        loan_first_payment_date="2026-01-10",
        generate_past_payments=True,
        past_payments_account_id=usd_checking["id"],
    )

    # Register an English-speaking editor in the same workspace and regenerate.
    editor_email = f"en-editor-{uuid.uuid4().hex[:8]}@example.com"
    reg = await client.post(
        "/api/auth/register",
        json={"email": editor_email, "password": "editorpassword12"},
    )
    assert reg.status_code in (200, 201), reg.text
    editor = (await session.execute(select(User).where(User.email == editor_email))).scalar_one()
    editor.preferences = {"language": "en"}
    session.add(
        WorkspaceMember(
            id=uuid.uuid4(),
            workspace_id=test_workspace.id,
            user_id=editor.id,
            role="editor",
        )
    )
    await session.commit()

    login = await client.post(
        "/api/auth/login",
        data={"username": editor_email, "password": "editorpassword12"},
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert login.status_code == 200, login.text
    editor_headers = {
        "Authorization": f"Bearer {login.json()['access_token']}",
        "X-Workspace-Id": str(test_workspace.id),
    }

    regen = await client.patch(
        f"/api/accounts/{loan['id']}",
        headers=editor_headers,
        json={"loan_interest_rate": 8.5, "regenerate_past_payments": True},
    )
    assert regen.status_code == 200, regen.text

    txs = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": usd_checking["id"], "limit": 20},
        )
    ).json()["items"]
    gen_descs = [tx["description"] for tx in txs if tx["source"] == "loan_generated"]
    assert gen_descs
    # Descriptions remain in the loan owner's pt-BR ("Parcela"), not the editor's en ("Installment").
    assert all("Parcela" in d for d in gen_descs)


@pytest.mark.asyncio
async def test_explicit_resolution_rejects_mismatched_installment_date(
    client: AsyncClient, auth_headers, monkeypatch: pytest.MonkeyPatch
):
    """Linking February's debit to March's installment #1 is rejected by the backend."""
    _freeze_today(monkeypatch, date(2026, 4, 20))
    checking = (
        await client.post(
            "/api/accounts",
            headers=auth_headers,
            json={
                "name": "Checking Date Check",
                "type": "checking",
                "balance": 10000,
                "balance_date": "2026-01-01",
                "currency": "USD",
            },
        )
    ).json()
    feb_tx = (
        await client.post(
            "/api/transactions",
            headers=auth_headers,
            json={
                "account_id": checking["id"],
                "description": "February debit",
                "amount": "836.44",
                "currency": "USD",
                "date": "2026-02-10",
                "type": "debit",
                "status": "posted",
            },
        )
    ).json()

    resp = await client.post(
        "/api/accounts",
        headers=auth_headers,
        json={
            "name": "Shifted Loan",
            "type": "loan",
            "balance": "100000.00",
            "balance_date": "2026-01-15",
            "currency": "USD",
            "loan_original_amount": "100000.00",
            "loan_interest_rate": "8",
            "loan_rate_period": "yearly_nominal",
            "loan_term_months": 240,
            "loan_amortization": "price",
            "loan_first_payment_date": "2026-03-10",
            "generate_past_payments": True,
            "past_payments_account_id": checking["id"],
            "past_payments_resolutions": [
                {"number": 1, "action": "link", "transaction_id": feb_tx["id"]},
            ],
        },
    )
    assert resp.status_code == 400
    assert "date" in resp.json()["detail"].lower()


@pytest.mark.asyncio
async def test_principal_only_loan_exposes_and_supports_regeneration(
    client: AsyncClient, auth_headers, monkeypatch: pytest.MonkeyPatch
):
    """A principal-only loan (no paying account) keeps delete-undo count at 0,
    reports standalone generated rows for regeneration, and replaces them on
    term changes without touching manual entries."""
    _freeze_today(monkeypatch, date(2026, 3, 25))
    loan = await _loan(
        client,
        auth_headers,
        name="Principal Only Regen",
        balance=100000,
        balance_date="2025-12-15",
        currency="USD",
        loan_original_amount=100000,
        loan_interest_rate=8,
        loan_rate_period="yearly_nominal",
        loan_term_months=240,
        loan_amortization="price",
        loan_first_payment_date="2026-01-10",
        generate_past_payments=True,
    )
    manual = (
        await client.post(
            "/api/transactions",
            headers=auth_headers,
            json={
                "account_id": loan["id"],
                "description": "Extra principal payment",
                "amount": "500.00",
                "currency": "USD",
                "date": "2026-02-01",
                "type": "credit",
                "status": "posted",
            },
        )
    ).json()

    info = (await client.get(f"/api/accounts/{loan['id']}", headers=auth_headers)).json()
    assert info["generated_past_payments_count"] == 0
    assert info["can_undo_generated_past_payments"] is False
    assert info["generated_standalone_payments_count"] == 3
    assert info["can_regenerate_past_payments"] is True

    txs_before = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": loan["id"], "limit": 50},
        )
    ).json()["items"]
    amounts_before = sorted(
        (tx["date"], Decimal(tx["amount"]))
        for tx in txs_before
        if tx["source"] == "loan_generated"
    )
    assert len(amounts_before) == 3

    # Change rate to 8.5% and regenerate -> standalone principal credits update.
    regen = await client.patch(
        f"/api/accounts/{loan['id']}",
        headers=auth_headers,
        json={"loan_interest_rate": 8.5, "regenerate_past_payments": True},
    )
    assert regen.status_code == 200, regen.text

    txs_after = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": loan["id"], "limit": 50},
        )
    ).json()["items"]
    amounts_after = sorted(
        (tx["date"], Decimal(tx["amount"]))
        for tx in txs_after
        if tx["source"] == "loan_generated"
    )
    assert len(amounts_after) == 3
    assert amounts_after != amounts_before
    assert any(tx["id"] == manual["id"] for tx in txs_after)
    assert all(tx["date"] in {"2026-01-10", "2026-02-10", "2026-03-10"} for tx in txs_after if tx["source"] == "loan_generated")


@pytest.mark.asyncio
async def test_undo_does_not_delete_users_own_matching_checking_account(
    client: AsyncClient, auth_headers, monkeypatch: pytest.MonkeyPatch
):
    """CodeRabbit #1: A user's own checking account whose opening balance
    happens to equal the generated total and date must NOT be deleted (nor its
    opening balance removed) when undoing a loan's generated payments."""
    _freeze_today(monkeypatch, date(2026, 3, 25))
    # 3 installments at 8%/yr nominal over 240m on 100,000 => 3 * 836.44 = 2,509.32.
    own_checking = (
        await client.post(
            "/api/accounts",
            headers=auth_headers,
            json={
                "name": "My Own Checking",
                "type": "checking",
                "balance": "2509.32",
                "balance_date": "2025-12-15",
                "currency": "USD",
            },
        )
    ).json()
    loan = await _loan(
        client,
        auth_headers,
        name="Loan On Own Account",
        balance=100000,
        balance_date="2025-12-15",
        currency="USD",
        loan_original_amount=100000,
        loan_interest_rate=8,
        loan_rate_period="yearly_nominal",
        loan_term_months=240,
        loan_amortization="price",
        loan_first_payment_date="2026-01-10",
        generate_past_payments=True,
        past_payments_account_id=own_checking["id"],
    )

    del_resp = await client.delete(
        f"/api/accounts/{loan['id']}",
        headers=auth_headers,
        params={"undo_generated_payments": "true"},
    )
    assert del_resp.status_code == 204, del_resp.text

    # The user's checking account and its 2,509.32 opening balance survive intact.
    after = await client.get(f"/api/accounts/{own_checking['id']}", headers=auth_headers)
    assert after.status_code == 200
    assert after.json()["current_balance"] == pytest.approx(2509.32)
    txs = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": own_checking["id"], "include_opening_balance": "true", "limit": 20},
        )
    ).json()["items"]
    assert len(txs) == 1
    assert txs[0]["source"] == "opening_balance"
    assert Decimal(txs[0]["amount"]) == Decimal("2509.32")


@pytest.mark.asyncio
async def test_refused_regeneration_preserves_attachment_files(
    client: AsyncClient,
    session: AsyncSession,
    auth_headers,
    test_user: User,
    test_workspace: Workspace,
    monkeypatch: pytest.MonkeyPatch,
):
    """CodeRabbit #3: If regeneration is refused after deleting old rows in
    the transaction, attachment files in storage must NOT be removed."""
    from sqlalchemy import select

    from app.models.transaction_attachment import TransactionAttachment
    from app.services import attachment_service

    _freeze_today(monkeypatch, date(2026, 3, 25))
    deleted_keys: list[str] = []

    async def _record_delete(keys: list[str]) -> None:
        deleted_keys.extend(keys)

    monkeypatch.setattr(attachment_service, "delete_storage_files", _record_delete)

    loan = await _loan(
        client,
        auth_headers,
        name="Receipt Loan",
        balance=100000,
        balance_date="2025-12-15",
        currency="USD",
        loan_original_amount=100000,
        loan_interest_rate=8,
        loan_rate_period="yearly_nominal",
        loan_term_months=240,
        loan_amortization="price",
        loan_first_payment_date="2026-01-10",
        generate_past_payments=True,
        create_past_payments_account=True,
        past_payments_account_name="Receipt Checking",
    )
    all_accounts = (await client.get("/api/accounts", headers=auth_headers)).json()
    payer = next(a for a in all_accounts if a["name"] == "Receipt Checking")
    payer_txs = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": payer["id"], "limit": 10},
        )
    ).json()["items"]
    gen_tx_id = uuid.UUID(payer_txs[0]["id"])
    storage_key = f"{test_workspace.id}/receipts/jan.pdf"
    session.add(
        TransactionAttachment(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            transaction_id=gen_tx_id,
            filename="jan.pdf",
            content_type="application/pdf",
            size=128,
            storage_key=storage_key,
        )
    )
    await session.commit()

    # Trigger a regeneration that fails AFTER the DB delete inside
    # _regenerate_past_loan_payments (bad explicit resolution date mismatch).
    bad_regen = await client.patch(
        f"/api/accounts/{loan['id']}",
        headers=auth_headers,
        json={
            "loan_interest_rate": 8.5,
            "regenerate_past_payments": True,
            "past_payments_resolutions": [
                {"number": 1, "action": "link", "transaction_id": str(uuid.uuid4())},
            ],
        },
    )
    assert bad_regen.status_code == 400
    assert deleted_keys == []
    still_there = await session.scalar(
        select(TransactionAttachment.storage_key).where(
            TransactionAttachment.transaction_id == gen_tx_id
        )
    )
    assert still_there == storage_key


@pytest.mark.asyncio
async def test_preview_infers_paying_account_when_loan_only_has_linked_payments(
    client: AsyncClient, auth_headers, monkeypatch: pytest.MonkeyPatch
):
    """CodeRabbit #4: When a loan only has linked payments (zero generated
    payer debits), preview must still infer that paying account instead of
    reporting 0 expenses while regeneration posts debits to it."""
    _freeze_today(monkeypatch, date(2026, 2, 25))
    checking = (
        await client.post(
            "/api/accounts",
            headers=auth_headers,
            json={
                "name": "Linked Only Checking",
                "type": "checking",
                "balance": 10000,
                "balance_date": "2025-12-01",
                "currency": "USD",
            },
        )
    ).json()
    for pay_date in ("2026-01-10", "2026-02-10"):
        await client.post(
            "/api/transactions",
            headers=auth_headers,
            json={
                "account_id": checking["id"],
                "description": f"Mortgage {pay_date}",
                "amount": "836.44",
                "currency": "USD",
                "date": pay_date,
                "type": "debit",
                "status": "posted",
            },
        )

    # All 2 due installments (Jan, Feb) match existing debits -> 0 loan_generated payer rows.
    loan = await _loan(
        client,
        auth_headers,
        name="Linked Only Loan",
        balance=100000,
        balance_date="2025-12-15",
        currency="USD",
        loan_original_amount=100000,
        loan_interest_rate=8,
        loan_rate_period="yearly_nominal",
        loan_term_months=240,
        loan_amortization="price",
        loan_first_payment_date="2026-01-10",
        generate_past_payments=True,
        past_payments_account_id=checking["id"],
    )
    info = (await client.get(f"/api/accounts/{loan['id']}", headers=auth_headers)).json()
    assert info["generated_past_payments_count"] == 0

    # Preview without past_payments_account_id while adding a 3rd due date (Dec 25 -> Mar 25).
    pv = await client.post(
        "/api/accounts/loan-past-payments-preview",
        headers=auth_headers,
        json={
            "account_id": loan["id"],
            "balance": "100000.00",
            "balance_date": "2025-12-15",
            "currency": "USD",
            "loan_original_amount": "100000.00",
            "loan_interest_rate": "8",
            "loan_rate_period": "yearly_nominal",
            "loan_term_months": 240,
            "loan_first_payment_date": "2026-01-15",
            "loan_amortization": "price",
        },
    )
    assert pv.status_code == 200, pv.text
    pv_data = pv.json()
    assert pv_data["expense_count"] == 2
    assert pv_data["principal_only_count"] == 0


@pytest.mark.asyncio
async def test_ignored_standalone_generated_row_stays_ignored_across_snapshot_move(
    client: AsyncClient, auth_headers, monkeypatch: pytest.MonkeyPatch
):
    """CodeRabbit #5: A standalone generated principal credit marked ignored
    must stay ignored after moving the loan's balance_date forward and back."""
    _freeze_today(monkeypatch, date(2026, 3, 25))
    loan = await _loan(
        client,
        auth_headers,
        name="Ignored Snapshot Loan",
        balance=1200,
        balance_date="2025-12-15",
        currency="USD",
        loan_original_amount=1200,
        loan_interest_rate=0,
        loan_rate_period="monthly",
        loan_term_months=12,
        loan_amortization="sac",
        loan_first_payment_date="2026-01-10",
        generate_past_payments=True,
    )
    loan_txs = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": loan["id"], "limit": 20},
        )
    ).json()["items"]
    jan_row = next(tx for tx in loan_txs if tx["date"] == "2026-01-10")

    # Mark Jan 10 generated credit as ignored.
    ign = await client.patch(
        f"/api/transactions/{jan_row['id']}/ignore",
        headers=auth_headers,
    )
    assert ign.status_code == 200, ign.text
    assert ign.json()["is_ignored"] is True
    # Only Feb 10 (100) and Mar 10 (100) reduce the 1,200 debt => -1,000.
    assert (
        await client.get(f"/api/accounts/{loan['id']}", headers=auth_headers)
    ).json()["current_balance"] == -1000.0

    # Move snapshot forward past Jan 10 (archives Jan 10), then back to Dec 15 (restores it).
    fwd = await client.patch(
        f"/api/accounts/{loan['id']}",
        headers=auth_headers,
        json={"balance": 1100, "balance_date": "2026-01-31"},
    )
    assert fwd.status_code == 200, fwd.text
    back = await client.patch(
        f"/api/accounts/{loan['id']}",
        headers=auth_headers,
        json={"balance": 1200, "balance_date": "2025-12-15"},
    )
    assert back.status_code == 200, back.text

    restored_jan = (
        await client.get(f"/api/transactions/{jan_row['id']}", headers=auth_headers)
    ).json()
    assert restored_jan["is_ignored"] is True
    assert (
        await client.get(f"/api/accounts/{loan['id']}", headers=auth_headers)
    ).json()["current_balance"] == -1000.0


@pytest.mark.asyncio
async def test_note_on_standalone_generated_row_survives_snapshot_move(
    client: AsyncClient, auth_headers, monkeypatch: pytest.MonkeyPatch
):
    """A note edited on a standalone generated principal entry must survive
    moving the loan's balance_date forward (archiving it) and back."""
    _freeze_today(monkeypatch, date(2026, 3, 25))
    loan = await _loan(
        client,
        auth_headers,
        name="Noted Snapshot Loan",
        balance=1200,
        balance_date="2025-12-15",
        currency="USD",
        loan_original_amount=1200,
        loan_interest_rate=0,
        loan_rate_period="monthly",
        loan_term_months=12,
        loan_amortization="sac",
        loan_first_payment_date="2026-01-10",
        generate_past_payments=True,
    )
    loan_txs = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": loan["id"], "limit": 20},
        )
    ).json()["items"]
    jan_row = next(tx for tx in loan_txs if tx["date"] == "2026-01-10")

    upd = await client.patch(
        f"/api/transactions/{jan_row['id']}",
        headers=auth_headers,
        json={"notes": "Confirmed against January statement"},
    )
    assert upd.status_code == 200, upd.text
    assert upd.json()["notes"] == "Confirmed against January statement"

    fwd = await client.patch(
        f"/api/accounts/{loan['id']}",
        headers=auth_headers,
        json={"balance": 1100, "balance_date": "2026-01-31"},
    )
    assert fwd.status_code == 200, fwd.text
    back = await client.patch(
        f"/api/accounts/{loan['id']}",
        headers=auth_headers,
        json={"balance": 1200, "balance_date": "2025-12-15"},
    )
    assert back.status_code == 200, back.text

    restored_jan = (
        await client.get(f"/api/transactions/{jan_row['id']}", headers=auth_headers)
    ).json()
    assert restored_jan["notes"] == "Confirmed against January statement"


@pytest.mark.asyncio
async def test_undo_preserves_edited_generated_payer_opening_balance(
    client: AsyncClient, auth_headers, monkeypatch: pytest.MonkeyPatch
):
    """Editing a generated payer's opening balance clears its generated marker,
    so undoing the loan preserves the edited opening and account while still
    deleting an untouched control."""
    _freeze_today(monkeypatch, date(2026, 3, 25))

    # Loan 1: edited opening (300 -> 500) must survive undo.
    loan_edited = await _loan(
        client,
        auth_headers,
        name="Edited Opening Loan",
        balance=1200,
        balance_date="2025-12-15",
        currency="USD",
        loan_original_amount=1200,
        loan_interest_rate=0,
        loan_rate_period="monthly",
        loan_term_months=12,
        loan_amortization="sac",
        loan_first_payment_date="2026-01-10",
        generate_past_payments=True,
        create_past_payments_account=True,
        past_payments_account_name="Edited Opening Checking",
    )
    accounts = (await client.get("/api/accounts", headers=auth_headers)).json()
    payer_edited = next(a for a in accounts if a["name"] == "Edited Opening Checking")
    assert Decimal(payer_edited["balance"]) == Decimal("300.00")

    patch_resp = await client.patch(
        f"/api/accounts/{payer_edited['id']}",
        headers=auth_headers,
        json={"balance": "500.00"},
    )
    assert patch_resp.status_code == 200, patch_resp.text

    del_edited = await client.delete(
        f"/api/accounts/{loan_edited['id']}",
        headers=auth_headers,
        params={"undo_generated_payments": "true"},
    )
    assert del_edited.status_code == 204, del_edited.text
    after_edited = await client.get(
        f"/api/accounts/{payer_edited['id']}", headers=auth_headers
    )
    assert after_edited.status_code == 200
    assert after_edited.json()["current_balance"] == pytest.approx(500.00)
    assert Decimal(after_edited.json()["balance"]) == Decimal("500.00")

    # Loan 2: edited opening date also clears the marker and survives undo.
    loan_date = await _loan(
        client,
        auth_headers,
        name="Edited Date Loan",
        balance=1200,
        balance_date="2025-12-15",
        currency="USD",
        loan_original_amount=1200,
        loan_interest_rate=0,
        loan_rate_period="monthly",
        loan_term_months=12,
        loan_amortization="sac",
        loan_first_payment_date="2026-01-10",
        generate_past_payments=True,
        create_past_payments_account=True,
        past_payments_account_name="Edited Date Checking",
        confirm_duplicate_loan=True,
    )
    accounts2 = (await client.get("/api/accounts", headers=auth_headers)).json()
    payer_date = next(a for a in accounts2 if a["name"] == "Edited Date Checking")
    patch_date = await client.patch(
        f"/api/accounts/{payer_date['id']}",
        headers=auth_headers,
        json={"balance_date": "2025-12-01"},
    )
    assert patch_date.status_code == 200, patch_date.text

    del_date = await client.delete(
        f"/api/accounts/{loan_date['id']}",
        headers=auth_headers,
        params={"undo_generated_payments": "true"},
    )
    assert del_date.status_code == 204, del_date.text
    after_date = await client.get(
        f"/api/accounts/{payer_date['id']}", headers=auth_headers
    )
    assert after_date.status_code == 200
    assert after_date.json()["current_balance"] == pytest.approx(300.00)

    # Control: untouched 300 opening is deleted along with the empty checking account.
    loan_control = await _loan(
        client,
        auth_headers,
        name="Untouched Opening Loan",
        balance=1200,
        balance_date="2025-12-15",
        currency="USD",
        loan_original_amount=1200,
        loan_interest_rate=0,
        loan_rate_period="monthly",
        loan_term_months=12,
        loan_amortization="sac",
        loan_first_payment_date="2026-01-10",
        generate_past_payments=True,
        create_past_payments_account=True,
        past_payments_account_name="Untouched Opening Checking",
        confirm_duplicate_loan=True,
    )
    accounts3 = (await client.get("/api/accounts", headers=auth_headers)).json()
    payer_control = next(a for a in accounts3 if a["name"] == "Untouched Opening Checking")
    del_ctrl = await client.delete(
        f"/api/accounts/{loan_control['id']}",
        headers=auth_headers,
        params={"undo_generated_payments": "true"},
    )
    assert del_ctrl.status_code == 204, del_ctrl.text
    assert (
        await client.get(f"/api/accounts/{payer_control['id']}", headers=auth_headers)
    ).status_code == 404


@pytest.mark.asyncio
async def test_all_linked_loan_regenerates_after_rate_change_without_duplicates(
    client: AsyncClient, auth_headers, monkeypatch: pytest.MonkeyPatch
):
    """When every past installment was linked to an existing manual payment
    (zero generated debits), the loan still exposes regeneration and updates
    all allocations cleanly on a rate change without creating duplicate rows."""
    _freeze_today(monkeypatch, date(2025, 8, 25))
    checking = (
        await client.post(
            "/api/accounts",
            headers=auth_headers,
            json={
                "name": "All Linked Checking",
                "type": "checking",
                "balance": 50000,
                "balance_date": "2025-02-01",
                "currency": "USD",
            },
        )
    ).json()
    manual_ids: list[str] = []
    for pay_date in [
        "2025-03-10",
        "2025-04-10",
        "2025-05-10",
        "2025-06-10",
        "2025-07-10",
        "2025-08-10",
    ]:
        tx = (
            await client.post(
                "/api/transactions",
                headers=auth_headers,
                json={
                    "account_id": checking["id"],
                    "description": f"Manual mortgage {pay_date}",
                    "amount": "850.00",
                    "currency": "USD",
                    "date": pay_date,
                    "type": "debit",
                },
            )
        ).json()
        manual_ids.append(tx["id"])

    loan = await _loan(
        client,
        auth_headers,
        name="All Linked Loan",
        balance=100000,
        balance_date="2025-02-15",
        currency="USD",
        loan_original_amount=100000,
        loan_interest_rate=8,
        loan_rate_period="yearly_nominal",
        loan_term_months=240,
        loan_amortization="price",
        loan_first_payment_date="2025-03-10",
        generate_past_payments=True,
        past_payments_account_id=checking["id"],
    )
    info = (await client.get(f"/api/accounts/{loan['id']}", headers=auth_headers)).json()
    assert info["generated_past_payments_count"] == 0
    assert info["can_undo_generated_past_payments"] is False
    assert info["can_regenerate_past_payments"] is True

    regen = await client.patch(
        f"/api/accounts/{loan['id']}",
        headers=auth_headers,
        json={"loan_interest_rate": 8.5, "regenerate_past_payments": True},
    )
    assert regen.status_code == 200, regen.text

    txs_after = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": checking["id"], "limit": 50},
        )
    ).json()["items"]
    assert [tx["id"] for tx in txs_after] and len(txs_after) == 6
    assert {tx["id"] for tx in txs_after} == set(manual_ids)
    # First month at 8.5% has ~708.33 interest (vs 666.67 at 8%).
    first_alloc = (
        await client.get(f"/api/mortgage-payments/{manual_ids[0]}", headers=auth_headers)
    ).json()
    assert first_alloc["interest_total"] == pytest.approx(690.51)
    assert first_alloc["principal_total"] + first_alloc["interest_total"] + first_alloc["fees_total"] == pytest.approx(850.00)


@pytest.mark.asyncio
async def test_long_names_and_descriptions_are_truncated_to_column_limits(
    client: AsyncClient, auth_headers, monkeypatch: pytest.MonkeyPatch
):
    """Generated account names, installment descriptions, and principal
    repayment descriptions stay within VARCHAR(255) / VARCHAR(500)."""
    from app.services import loan_payment_text

    huge_name = "M" * 600
    assert len(loan_payment_text.default_payments_account_name(huge_name, "en")) == 255
    assert loan_payment_text.default_payments_account_name(huge_name, "en").endswith(" — Payments")
    desc = loan_payment_text.installment_description(huge_name, 12, "en")
    assert len(desc) == 500
    assert desc.endswith(" — Installment #12")

    _freeze_today(monkeypatch, date(2026, 2, 20))
    checking = (
        await client.post(
            "/api/accounts",
            headers=auth_headers,
            json={
                "name": "Long Desc Checking",
                "type": "checking",
                "balance": 10000,
                "balance_date": "2025-12-01",
                "currency": "USD",
            },
        )
    ).json()
    long_tx_desc = "D" * 500
    manual_tx = (
        await client.post(
            "/api/transactions",
            headers=auth_headers,
            json={
                "account_id": checking["id"],
                "description": long_tx_desc,
                "amount": "836.44",
                "currency": "USD",
                "date": "2026-01-10",
                "type": "debit",
            },
        )
    ).json()
    assert len(manual_tx["description"]) == 500

    loan = await _loan(
        client,
        auth_headers,
        name="L" * 255,
        balance=100000,
        balance_date="2025-12-15",
        currency="USD",
        loan_original_amount=100000,
        loan_interest_rate=8,
        loan_rate_period="yearly_nominal",
        loan_term_months=240,
        loan_amortization="price",
        loan_first_payment_date="2026-01-10",
        generate_past_payments=True,
        past_payments_account_id=checking["id"],
    )
    loan_txs = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": loan["id"], "limit": 20},
        )
    ).json()["items"]
    principal_rows = [tx for tx in loan_txs if tx["source"] == "mortgage_principal"]
    assert len(principal_rows) == 2
    assert all(len(tx["description"]) <= 500 for tx in principal_rows)
    jan_principal = next(tx for tx in principal_rows if tx["date"] == "2026-01-10")
    assert jan_principal["description"].startswith("Principal repayment: ")
    assert len(jan_principal["description"]) == 500


@pytest.mark.asyncio
async def test_oversized_generated_totals_and_readjustments_return_422(
    client: AsyncClient, auth_headers, monkeypatch: pytest.MonkeyPatch
):
    """Oversized generated payment totals (single payment + fees, dedicated
    account opening total, regeneration total, or compounded readjustments)
    must return 422 rather than crashing with a 500."""
    _freeze_today(monkeypatch, date(2026, 3, 25))

    # 1) Dedicated payer opening total (sum of 3 installments) exceeds Numeric(15, 2).
    dedicated_payload = {
        "name": "Huge Dedicated Loan",
        "type": "loan",
        "balance": "9500000000000.00",
        "balance_date": "2025-12-15",
        "currency": "USD",
        "loan_original_amount": "9500000000000.00",
        "loan_interest_rate": "50",
        "loan_rate_period": "yearly_nominal",
        "loan_term_months": 3,
        "loan_amortization": "price",
        "loan_first_payment_date": "2026-01-10",
        "generate_past_payments": True,
        "create_past_payments_account": True,
    }
    resp_dedicated = await client.post("/api/accounts", headers=auth_headers, json=dedicated_payload)
    assert resp_dedicated.status_code == 422, resp_dedicated.text

    pv_dedicated = await client.post(
        "/api/accounts/loan-past-payments-preview",
        headers=auth_headers,
        json={
            k: v
            for k, v in dedicated_payload.items()
            if k not in {"name", "type", "generate_past_payments"}
        },
    )
    assert pv_dedicated.status_code == 422, pv_dedicated.text

    # 2) Existing paying account where single installment + fees exceeds Numeric(15, 2).
    checking = (
        await client.post(
            "/api/accounts",
            headers=auth_headers,
            json={
                "name": "Huge Fees Checking",
                "type": "checking",
                "balance": "1000.00",
                "balance_date": "2025-12-01",
                "currency": "USD",
            },
        )
    ).json()
    fees_overflow_payload = {
        "name": "Huge Fees Loan",
        "type": "loan",
        "balance": "8000000000000.00",
        "balance_date": "2025-12-15",
        "currency": "USD",
        "loan_original_amount": "8000000000000.00",
        "loan_interest_rate": "0",
        "loan_rate_period": "monthly",
        "loan_term_months": 1,
        "loan_amortization": "sac",
        "loan_first_payment_date": "2026-01-10",
        "generate_past_payments": True,
        "past_payments_account_id": checking["id"],
        "past_payments_fees": "5000000000000.00",
    }
    resp_fees = await client.post("/api/accounts", headers=auth_headers, json=fees_overflow_payload)
    assert resp_fees.status_code == 422, resp_fees.text

    pv_fees = await client.post(
        "/api/accounts/loan-past-payments-preview",
        headers=auth_headers,
        json={
            k: v
            for k, v in fees_overflow_payload.items()
            if k not in {"name", "type", "generate_past_payments"}
        },
    )
    assert pv_fees.status_code == 422, pv_fees.text

    # 3) Regeneration where adding oversized fees overflows the generated payment.
    normal_big = await _loan(
        client,
        auth_headers,
        name="Big Regen Loan",
        balance="8000000000000.00",
        balance_date="2025-12-15",
        currency="USD",
        loan_original_amount="8000000000000.00",
        loan_interest_rate=0,
        loan_rate_period="monthly",
        loan_term_months=1,
        loan_amortization="sac",
        loan_first_payment_date="2026-01-10",
        generate_past_payments=True,
        past_payments_account_id=checking["id"],
    )
    regen_overflow = await client.patch(
        f"/api/accounts/{normal_big['id']}",
        headers=auth_headers,
        json={
            "regenerate_past_payments": True,
            "past_payments_fees": "5000000000000.00",
        },
    )
    assert regen_overflow.status_code == 422, regen_overflow.text

    # 4) Compounded +100% readjustments that overflow Decimal.quantize / Numeric(15, 2).
    adj_dates = [
        {"date": date(2026, 1, 1 + i).isoformat(), "percent": "100"}
        for i in range(25)
    ]
    resp_adj = await client.post(
        "/api/accounts/loan-past-payments-preview",
        headers=auth_headers,
        json={
            "balance": "1000000000.00",
            "balance_date": "2025-12-15",
            "currency": "USD",
            "loan_original_amount": "1000000000.00",
            "loan_interest_rate": "1",
            "loan_rate_period": "monthly",
            "loan_term_months": 12,
            "loan_amortization": "price",
            "loan_first_payment_date": "2026-01-30",
            "loan_readjustments": adj_dates,
        },
    )
    assert resp_adj.status_code == 422, resp_adj.text


@pytest.mark.asyncio
async def test_regenerating_with_fees_does_not_overwrite_users_own_matching_opening_balance(
    client: AsyncClient, auth_headers, monkeypatch: pytest.MonkeyPatch
):
    """If the user opened their own checking account with 300 on the loan's date
    (matching 3 x 100 generated payments), regenerating with a 20 fee must NOT
    change their opening balance to 360."""
    _freeze_today(monkeypatch, date(2026, 3, 25))
    own_checking = (
        await client.post(
            "/api/accounts",
            headers=auth_headers,
            json={
                "name": "Own 300 Checking",
                "type": "checking",
                "balance": "300.00",
                "balance_date": "2025-12-15",
                "currency": "USD",
            },
        )
    ).json()
    loan = await _loan(
        client,
        auth_headers,
        name="Three Hundred Loan",
        balance=1200,
        balance_date="2025-12-15",
        currency="USD",
        loan_original_amount=1200,
        loan_interest_rate=0,
        loan_rate_period="monthly",
        loan_term_months=12,
        loan_amortization="sac",
        loan_first_payment_date="2026-01-10",
        generate_past_payments=True,
        past_payments_account_id=own_checking["id"],
    )

    regen = await client.patch(
        f"/api/accounts/{loan['id']}",
        headers=auth_headers,
        json={"regenerate_past_payments": True, "past_payments_fees": "20.00"},
    )
    assert regen.status_code == 200, regen.text

    checking_after = (
        await client.get(f"/api/accounts/{own_checking['id']}", headers=auth_headers)
    ).json()
    # Opening stays 300.00 (not overwritten to 360.00); 3 debits of 120.00 leave -60.00.
    assert Decimal(checking_after["balance"]) == Decimal("300.00")
    assert checking_after["current_balance"] == pytest.approx(-60.00)


@pytest.mark.asyncio
async def test_rate_change_with_6_replaced_unlinked_payments_gives_13_not_19(
    client: AsyncClient, auth_headers, monkeypatch: pytest.MonkeyPatch
):
    """Generate 13 payments at 8% (836.44), delete 6 of them and replace them
    with 6 manual unlinked payments (850.00), then change rate to 8.5% (867.82)
    and regenerate: must keep 13 payments total (6 replaced + 7 generated),
    not 19."""
    _freeze_today(monkeypatch, date(2026, 3, 25))
    checking = (
        await client.post(
            "/api/accounts",
            headers=auth_headers,
            json={
                "name": "Replaced Payments Checking",
                "type": "checking",
                "balance": 50000,
                "balance_date": "2025-02-01",
                "currency": "USD",
            },
        )
    ).json()
    loan = await _loan(
        client,
        auth_headers,
        name="Replaced Payments Loan",
        balance=100000,
        balance_date="2025-02-15",
        currency="USD",
        loan_original_amount=100000,
        loan_interest_rate=8,
        loan_rate_period="yearly_nominal",
        loan_term_months=240,
        loan_amortization="price",
        loan_first_payment_date="2025-03-10",
        generate_past_payments=True,
        past_payments_account_id=checking["id"],
    )

    txs_before = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": checking["id"], "limit": 50},
        )
    ).json()["items"]
    assert len(txs_before) == 13
    txs_before.sort(key=lambda t: t["date"])

    # Replace the first 6 generated payments with 6 unlinked manual payments of 850.00.
    replaced_ids: list[str] = []
    for gen_tx in txs_before[:6]:
        del_tx = await client.delete(f"/api/transactions/{gen_tx['id']}", headers=auth_headers)
        assert del_tx.status_code == 204, del_tx.text
        manual_tx = (
            await client.post(
                "/api/transactions",
                headers=auth_headers,
                json={
                    "account_id": checking["id"],
                    "description": f"Replaced payment {gen_tx['date']}",
                    "amount": "850.00",
                    "currency": "USD",
                    "date": gen_tx["date"],
                    "type": "debit",
                },
            )
        ).json()
        replaced_ids.append(manual_tx["id"])

    # Edit preview and regeneration at 8.5% both match the 6 replaced payments.
    regen = await client.patch(
        f"/api/accounts/{loan['id']}",
        headers=auth_headers,
        json={"loan_interest_rate": 8.5, "regenerate_past_payments": True},
    )
    assert regen.status_code == 200, regen.text

    txs_after = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": checking["id"], "limit": 50},
        )
    ).json()["items"]
    assert len(txs_after) == 13
    assert len({tx["date"] for tx in txs_after}) == 13
    gen_after = [tx for tx in txs_after if tx["source"] == "loan_generated"]
    assert len(gen_after) == 7
    assert {tx["id"] for tx in txs_after if tx["source"] != "loan_generated"} == set(replaced_ids)


@pytest.mark.asyncio
async def test_setting_loan_balance_to_zero_between_date_changes_preserves_archived_entries(
    client: AsyncClient, auth_headers, monkeypatch: pytest.MonkeyPatch
):
    """Moving a principal-only loan's balance_date forward archives covered
    standalone entries; setting balance=0 in between must restore them instead
    of deleting the archive with the opening balance row."""
    _freeze_today(monkeypatch, date(2026, 3, 25))
    loan = await _loan(
        client,
        auth_headers,
        name="Zero Balance Archive Loan",
        balance=1200,
        balance_date="2025-12-15",
        currency="USD",
        loan_original_amount=1200,
        loan_interest_rate=0,
        loan_rate_period="monthly",
        loan_term_months=12,
        loan_amortization="sac",
        loan_first_payment_date="2026-01-10",
        generate_past_payments=True,
    )
    assert (
        await client.get(f"/api/accounts/{loan['id']}", headers=auth_headers)
    ).json()["current_balance"] == -900.0

    # 1) Move snapshot forward past Jan 10 -> archives Jan 10.
    fwd = await client.patch(
        f"/api/accounts/{loan['id']}",
        headers=auth_headers,
        json={"balance": 1100, "balance_date": "2026-01-31"},
    )
    assert fwd.status_code == 200, fwd.text
    txs_fwd = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": loan["id"], "limit": 20},
        )
    ).json()["items"]
    assert sorted(tx["date"] for tx in txs_fwd if tx["source"] == "loan_generated") == [
        "2026-02-10",
        "2026-03-10",
    ]

    # 2) Set balance to 0 (deletes opening_balance tx) -> archived Jan 10 must be restored, not lost.
    zero = await client.patch(
        f"/api/accounts/{loan['id']}",
        headers=auth_headers,
        json={"balance": 0},
    )
    assert zero.status_code == 200, zero.text

    # 3) Restore original balance & earlier balance_date -> all 3 generated entries are present.
    back = await client.patch(
        f"/api/accounts/{loan['id']}",
        headers=auth_headers,
        json={"balance": 1200, "balance_date": "2025-12-15"},
    )
    assert back.status_code == 200, back.text
    txs_back = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": loan["id"], "limit": 20},
        )
    ).json()["items"]
    assert sorted(tx["date"] for tx in txs_back if tx["source"] == "loan_generated") == [
        "2026-01-10",
        "2026-02-10",
        "2026-03-10",
    ]
    assert (
        await client.get(f"/api/accounts/{loan['id']}", headers=auth_headers)
    ).json()["current_balance"] == -900.0


@pytest.mark.asyncio
async def test_all_linked_loan_rejects_regeneration_when_paying_account_is_closed(
    client: AsyncClient, auth_headers, monkeypatch: pytest.MonkeyPatch
):
    """If all installments are linked to existing payments on a checking account
    and the user later closes that checking account, regeneration must be
    rejected before cleanup so links, breakdowns, and principal entry dates stay
    intact (instead of silently stripping allocations and posting principal-only
    credits on scheduled due dates)."""
    _freeze_today(monkeypatch, date(2026, 2, 20))
    checking = (
        await client.post(
            "/api/accounts",
            headers=auth_headers,
            json={
                "name": "Soon Closed Checking",
                "type": "checking",
                "balance": 20000,
                "balance_date": "2025-12-01",
                "currency": "USD",
            },
        )
    ).json()

    # Pay 2 days after scheduled due dates (Jan 12 and Feb 12 vs Jan 10 and Feb 10).
    payment_dates = ["2026-01-12", "2026-02-12"]
    manual_ids: list[str] = []
    for pay_date in payment_dates:
        tx = (
            await client.post(
                "/api/transactions",
                headers=auth_headers,
                json={
                    "account_id": checking["id"],
                    "description": f"Mortgage debit {pay_date}",
                    "amount": "836.44",
                    "currency": "USD",
                    "date": pay_date,
                    "type": "debit",
                },
            )
        ).json()
        manual_ids.append(tx["id"])

    loan = await _loan(
        client,
        auth_headers,
        name="Closed Payer All-Linked Loan",
        balance=100000,
        balance_date="2025-12-15",
        currency="USD",
        loan_original_amount=100000,
        loan_interest_rate=8,
        loan_rate_period="yearly_nominal",
        loan_term_months=240,
        loan_amortization="price",
        loan_first_payment_date="2026-01-10",
        generate_past_payments=True,
        past_payments_account_id=checking["id"],
    )

    # Confirm all installments are linked and principal entries carry the payment dates.
    loan_txs_before = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": loan["id"], "limit": 20},
        )
    ).json()["items"]
    assert sorted(
        (tx["source"], tx["date"]) for tx in loan_txs_before
    ) == [
        ("mortgage_principal", "2026-01-12"),
        ("mortgage_principal", "2026-02-12"),
    ]

    # Close the checking account.
    close_resp = await client.post(
        f"/api/accounts/{checking['id']}/close", headers=auth_headers
    )
    assert close_resp.status_code == 200, close_resp.text

    # Preview and regeneration both refuse rather than silently dropping links.
    pv = await client.post(
        "/api/accounts/loan-past-payments-preview",
        headers=auth_headers,
        json={
            "account_id": loan["id"],
            "balance": "100000.00",
            "balance_date": "2025-12-15",
            "currency": "USD",
            "loan_original_amount": "100000.00",
            "loan_interest_rate": "8.5",
            "loan_rate_period": "yearly_nominal",
            "loan_term_months": 240,
            "loan_first_payment_date": "2026-01-10",
            "loan_amortization": "price",
        },
    )
    assert pv.status_code == 400, pv.text

    regen = await client.patch(
        f"/api/accounts/{loan['id']}",
        headers=auth_headers,
        json={"loan_interest_rate": 8.5, "regenerate_past_payments": True},
    )
    assert regen.status_code == 400, regen.text
    assert "paying account" in regen.json()["detail"].lower()

    # Links, breakdowns, bank debits, and principal entry payment dates survive intact.
    for mid in manual_ids:
        alloc = (
            await client.get(f"/api/mortgage-payments/{mid}", headers=auth_headers)
        ).json()
        assert len(alloc["allocations"]) == 1
        assert alloc["allocations"][0]["loan_account_id"] == loan["id"]

    loan_txs_after = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": loan["id"], "limit": 20},
        )
    ).json()["items"]
    assert sorted(
        (tx["source"], tx["date"]) for tx in loan_txs_after
    ) == [
        ("mortgage_principal", "2026-01-12"),
        ("mortgage_principal", "2026-02-12"),
    ]
    payer_txs_after = (
        await client.get(
            "/api/transactions",
            headers=auth_headers,
            params={"account_id": checking["id"], "limit": 20},
        )
    ).json()["items"]
    assert {tx["id"] for tx in payer_txs_after} == set(manual_ids)
