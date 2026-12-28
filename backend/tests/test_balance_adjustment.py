import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.models.account import Account
from app.models.fx_rate import FxRate
from app.models.transaction import Transaction
from app.models.user import User
from app.models.workspace import Workspace, WorkspaceMember


async def _account(client: AsyncClient, headers: dict, type_: str = "checking", balance: float = 300, **extra) -> dict:
    response = await client.post(
        "/api/accounts",
        headers=headers,
        json={
            "name": f"Manual {type_}",
            "type": type_,
            "balance": balance,
            "balance_date": (app_today() - timedelta(days=60)).isoformat(),
            **extra,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _adjust(client: AsyncClient, headers: dict, account_id, **body):
    payload = {"balance": "230", "description": "Balance adjustment", **body}
    return await client.post(f"/api/accounts/{account_id}/balance-adjustment", headers=headers, json=payload)


async def _transactions(client: AsyncClient, headers: dict, account_id) -> list[dict]:
    response = await client.get(
        "/api/transactions", headers=headers, params={"account_id": str(account_id), "limit": 100}
    )
    assert response.status_code == 200, response.text
    return response.json()["items"]


async def _summary(client: AsyncClient, headers: dict, account_id) -> dict:
    today = app_today()
    response = await client.get(
        f"/api/accounts/{account_id}/summary",
        headers=headers,
        params={"from": today.replace(day=1).isoformat(), "to": today.isoformat()},
    )
    assert response.status_code == 200, response.text
    return response.json()


async def _read(client: AsyncClient, headers: dict, account_id) -> dict:
    response = await client.get(f"/api/accounts/{account_id}", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


async def _row(client: AsyncClient, headers: dict, account_id, transaction_id) -> dict:
    return next(t for t in await _transactions(client, headers, account_id) if t["id"] == transaction_id)


def _ledger_row(user: User, account_id: str, amount: str, **fields) -> Transaction:
    values = {
        "description": "Seeded",
        "currency": "USD",
        "date": app_today(),
        "type": "debit",
        "source": "manual",
        "status": "posted",
        **fields,
    }
    return Transaction(
        id=uuid.uuid4(), user_id=user.id, account_id=uuid.UUID(account_id), amount=Decimal(amount), **values
    )


@pytest.mark.asyncio
async def test_a_lower_balance_is_recorded_as_a_debit_today(client: AsyncClient, auth_headers):
    account = await _account(client, auth_headers)

    response = await _adjust(client, auth_headers, account["id"], balance="230")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["adjustment"] == -70
    assert body["current_balance"] == 230
    row = await _row(client, auth_headers, account["id"], body["transaction_id"])
    assert row["type"] == "debit"
    assert float(row["amount"]) == 70
    assert row["date"] == app_today().isoformat()
    assert row["source"] == "manual"
    assert row["status"] == "posted"
    assert row["is_paid"] is True
    assert row["description"] == "Balance adjustment"
    assert row["currency"] == account["currency"]
    assert row["category_id"] is None
    assert (await _read(client, auth_headers, account["id"]))["current_balance"] == 230
    assert (await _summary(client, auth_headers, account["id"]))["current_balance"] == 230


@pytest.mark.asyncio
async def test_a_higher_balance_is_recorded_as_a_credit(client: AsyncClient, auth_headers):
    account = await _account(client, auth_headers)

    body = (await _adjust(client, auth_headers, account["id"], balance="345.67")).json()

    assert body["adjustment"] == 45.67
    assert body["current_balance"] == 345.67
    row = await _row(client, auth_headers, account["id"], body["transaction_id"])
    assert row["type"] == "credit"
    assert float(row["amount"]) == 45.67


@pytest.mark.asyncio
@pytest.mark.parametrize(("exclude", "expenses"), [(True, 0), (False, 70)])
async def test_exclusion_from_reports_is_the_callers_choice(client: AsyncClient, auth_headers, exclude, expenses):
    account = await _account(client, auth_headers)

    body = (await _adjust(client, auth_headers, account["id"], exclude_from_pnl=exclude)).json()

    assert body["current_balance"] == 230
    row = await _row(client, auth_headers, account["id"], body["transaction_id"])
    assert row["exclude_from_pnl"] is exclude
    assert (await _summary(client, auth_headers, account["id"]))["monthly_expenses"] == expenses


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("target", "adjustment", "kind"), [("320", 180, "credit"), ("650", -150, "debit"), ("0", 500, "credit")]
)
async def test_a_card_is_given_what_is_owed(
    client: AsyncClient, auth_headers, session: AsyncSession, target, adjustment, kind
):
    card = await _account(client, auth_headers, "credit_card", 500)

    body = (await _adjust(client, auth_headers, card["id"], balance=target)).json()

    assert body["adjustment"] == adjustment
    assert body["current_balance"] == -float(target)
    row = await _row(client, auth_headers, card["id"], body["transaction_id"])
    assert row["type"] == kind
    # The bank's word, so never set by us.
    stored = await session.get(Transaction, uuid.UUID(row["id"]))
    assert stored is not None and stored.card_credit_kind is None


@pytest.mark.asyncio
@pytest.mark.parametrize("exclude", [True, False])
async def test_the_adjustment_moves_the_open_bill(client: AsyncClient, auth_headers, exclude):
    # The last closed cycle is past due, so the bill to pay next is the one open today.
    card = await _account(
        client, auth_headers, "credit_card", 0,
        statement_close_day=(app_today() - timedelta(days=2)).day,
        payment_due_day=(app_today() - timedelta(days=1)).day,
    )
    purchase = await client.post(
        "/api/transactions",
        headers=auth_headers,
        json={
            "account_id": card["id"],
            "description": "Purchase",
            "amount": 500,
            "currency": card["currency"],
            "date": app_today().isoformat(),
            "type": "debit",
        },
    )
    assert purchase.status_code == 201, purchase.text
    before = (await _read(client, auth_headers, card["id"]))["open_bill_total"]
    assert before == 500

    await _adjust(client, auth_headers, card["id"], balance="320", exclude_from_pnl=exclude)

    assert (await _read(client, auth_headers, card["id"]))["open_bill_total"] == 320


@pytest.mark.asyncio
async def test_a_card_in_credit_can_be_cleared(client: AsyncClient, auth_headers, session: AsyncSession, test_user):
    card = await _account(client, auth_headers, "credit_card", 0)
    session.add(_ledger_row(test_user, card["id"], "20", type="credit"))
    await session.commit()

    body = (await _adjust(client, auth_headers, card["id"], balance="0")).json()

    assert body["adjustment"] == -20
    assert body["current_balance"] == 0
    assert (await _row(client, auth_headers, card["id"], body["transaction_id"]))["type"] == "debit"


@pytest.mark.asyncio
async def test_a_matching_balance_records_nothing(client: AsyncClient, auth_headers):
    account = await _account(client, auth_headers)
    before = await _transactions(client, auth_headers, account["id"])

    body = (await _adjust(client, auth_headers, account["id"], balance="300.00")).json()

    assert body == {"adjustment": 0, "current_balance": 300, "transaction_id": None}
    assert len(await _transactions(client, auth_headers, account["id"])) == len(before)


@pytest.mark.asyncio
async def test_repeating_a_request_records_nothing_more(client: AsyncClient, auth_headers):
    account = await _account(client, auth_headers)

    await _adjust(client, auth_headers, account["id"])
    again = (await _adjust(client, auth_headers, account["id"])).json()

    assert again == {"adjustment": 0, "current_balance": 230, "transaction_id": None}
    assert len(await _transactions(client, auth_headers, account["id"])) == 1


@pytest.mark.asyncio
async def test_the_difference_is_taken_from_the_balance_the_account_shows(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user
):
    account = await _account(client, auth_headers)
    ignored_category = (
        await client.post(
            "/api/categories",
            headers=auth_headers,
            json={"name": "Set aside", "icon": "eye-off", "color": "#64748b", "is_ignored": True},
        )
    ).json()
    session.add_all(
        [
            _ledger_row(test_user, account["id"], "11", status="pending"),
            _ledger_row(test_user, account["id"], "13", date=app_today() + timedelta(days=1)),
            _ledger_row(test_user, account["id"], "17", is_ignored=True),
            _ledger_row(test_user, account["id"], "19", category_id=uuid.UUID(ignored_category["id"])),
        ]
    )
    await session.commit()

    body = (await _adjust(client, auth_headers, account["id"])).json()

    assert body["adjustment"] == -70
    assert (await _read(client, auth_headers, account["id"]))["current_balance"] == 230
    assert (await _summary(client, auth_headers, account["id"]))["current_balance"] == 230


@pytest.mark.asyncio
async def test_a_pending_purchase_on_a_card_counts(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user
):
    card = await _account(client, auth_headers, "credit_card", 500)
    session.add(_ledger_row(test_user, card["id"], "25", status="pending"))
    await session.commit()

    body = (await _adjust(client, auth_headers, card["id"], balance="600")).json()

    assert body["adjustment"] == -75
    assert (await _read(client, auth_headers, card["id"]))["current_balance"] == -600
    assert (await _summary(client, auth_headers, card["id"]))["current_balance"] == -600


@pytest.mark.asyncio
async def test_a_foreign_row_counts_by_its_account_amount(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user
):
    account = await _account(client, auth_headers)
    session.add(_ledger_row(test_user, account["id"], "40", currency="EUR", amount_account=Decimal("50")))
    await session.commit()

    body = (await _adjust(client, auth_headers, account["id"])).json()

    # 300 - 50 = 250, so reaching 230 takes 20.
    assert body["adjustment"] == -20
    assert body["current_balance"] == 230


@pytest.mark.asyncio
async def test_the_adjustment_can_be_edited_and_deleted(client: AsyncClient, auth_headers):
    account = await _account(client, auth_headers)
    transaction_id = (await _adjust(client, auth_headers, account["id"])).json()["transaction_id"]

    edited = await client.patch(f"/api/transactions/{transaction_id}", headers=auth_headers, json={"amount": 50})
    assert edited.status_code == 200, edited.text
    assert (await _read(client, auth_headers, account["id"]))["current_balance"] == 250

    deleted = await client.delete(f"/api/transactions/{transaction_id}", headers=auth_headers)
    assert deleted.status_code == 204, deleted.text
    assert (await _read(client, auth_headers, account["id"]))["current_balance"] == 300


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("type_", "target"), [("savings", "230"), ("wallet", "230"), ("investment", "230"), ("checking", "-45.50")]
)
async def test_every_manual_ledger_can_be_adjusted(client: AsyncClient, auth_headers, type_, target):
    account = await _account(client, auth_headers, type_)

    response = await _adjust(client, auth_headers, account["id"], balance=target)

    assert response.status_code == 200, response.text
    assert response.json()["current_balance"] == float(target)


@pytest.mark.asyncio
@pytest.mark.parametrize("type_", ["loan", "closed", "card"])
async def test_accounts_that_refuse_an_adjustment(client: AsyncClient, auth_headers, type_):
    body = {}
    if type_ == "loan":
        account = await _account(client, auth_headers, "loan", 1000)
    elif type_ == "closed":
        account = await _account(client, auth_headers)
        closed = await client.post(f"/api/accounts/{account['id']}/close", headers=auth_headers)
        assert closed.status_code == 200, closed.text
    else:
        account = await _account(client, auth_headers, "credit_card", 500)
        body = {"balance": "-1"}
    before = await _transactions(client, auth_headers, account["id"])

    response = await _adjust(client, auth_headers, account["id"], **body)

    assert response.status_code == 400, response.text
    assert await _transactions(client, auth_headers, account["id"]) == before


@pytest.mark.asyncio
async def test_a_connected_account_is_refused(client: AsyncClient, auth_headers, test_account: Account):
    response = await _adjust(client, auth_headers, test_account.id)

    assert response.status_code == 400, response.text
    assert await _transactions(client, auth_headers, test_account.id) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body", [{"balance": "1.001"}, {"balance": "NaN"}, {"description": ""}, {"description": "x" * 501}]
)
async def test_invalid_requests_record_nothing(client: AsyncClient, auth_headers, body):
    account = await _account(client, auth_headers)

    response = await _adjust(client, auth_headers, account["id"], **body)

    assert response.status_code == 422, response.text
    assert await _transactions(client, auth_headers, account["id"]) == []


@pytest.mark.asyncio
async def test_a_difference_past_the_column_is_refused(client: AsyncClient, auth_headers):
    account = await _account(client, auth_headers, balance=-9000000000000)

    response = await _adjust(client, auth_headers, account["id"], balance="9000000000000")

    assert response.status_code == 400, response.text
    assert await _transactions(client, auth_headers, account["id"]) == []


@pytest.mark.asyncio
async def test_a_conversion_past_the_column_is_refused(
    client: AsyncClient, auth_headers, session: AsyncSession
):
    account = await _account(client, auth_headers, balance=0, currency="USD")
    session.add(FxRate(base_currency="USD", quote_currency="BRL", date=app_today(), rate=Decimal("5"), source="test"))
    await session.commit()

    response = await _adjust(client, auth_headers, account["id"], balance="5000000000000")

    assert response.status_code == 422, response.text
    assert await _transactions(client, auth_headers, account["id"]) == []


@pytest.mark.asyncio
async def test_a_viewer_cannot_adjust(client: AsyncClient, auth_headers, viewer_auth_headers):
    account = await _account(client, auth_headers)

    response = await _adjust(client, viewer_auth_headers, account["id"])

    assert response.status_code == 403, response.text
    assert await _transactions(client, auth_headers, account["id"]) == []


@pytest.mark.asyncio
async def test_an_account_of_another_workspace_is_not_found(
    client: AsyncClient, auth_headers, session: AsyncSession, test_user: User
):
    other = Workspace(id=uuid.uuid4(), name="Other household", kind="personal", created_by_user_id=test_user.id)
    session.add(other)
    await session.flush()
    session.add(WorkspaceMember(id=uuid.uuid4(), workspace_id=other.id, user_id=test_user.id, role="owner"))
    await session.commit()
    other_headers = {**auth_headers, "X-Workspace-Id": str(other.id)}
    account = await _account(client, other_headers)

    response = await _adjust(client, auth_headers, account["id"])

    assert response.status_code == 404, response.text
    assert await _transactions(client, other_headers, account["id"]) == []


@pytest.mark.asyncio
async def test_the_adjustment_is_not_paired_nor_rewritten_by_rules(client: AsyncClient, auth_headers):
    account = await _account(client, auth_headers)
    savings = await _account(client, auth_headers, "savings", 1000)
    category = (
        await client.post("/api/categories", headers=auth_headers, json={"name": "Ruled", "icon": "tag", "color": "#ef4444"})
    ).json()
    rule = await client.post(
        "/api/rules",
        headers=auth_headers,
        json={
            "name": "Catch adjustments",
            "conditions": [{"field": "description", "op": "contains", "value": "Balance adjustment"}],
            "actions": [{"op": "set_category", "value": category["id"]}],
        },
    )
    assert rule.status_code == 201, rule.text
    opposite = await client.post(
        "/api/transactions",
        headers=auth_headers,
        json={
            "account_id": savings["id"],
            "description": "Money in",
            "amount": 70,
            "currency": savings["currency"],
            "date": app_today().isoformat(),
            "type": "credit",
        },
    )
    assert opposite.status_code == 201, opposite.text

    body = (await _adjust(client, auth_headers, account["id"])).json()

    row = await _row(client, auth_headers, account["id"], body["transaction_id"])
    assert row["category_id"] is None
    assert row["transfer_pair_id"] is None
    other = await _row(client, auth_headers, savings["id"], opposite.json()["id"])
    assert other["transfer_pair_id"] is None
