"""Payouts on holdings and their links to credits (#2457)."""

import uuid
from decimal import Decimal

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.asset import Asset
from app.models.asset_income import AssetIncome
from app.models.user import User
from app.models.workspace import Workspace


async def _asset(session: AsyncSession, user: User, workspace: Workspace, name: str, **extra) -> Asset:
    asset = Asset(
        id=uuid.uuid4(),
        user_id=user.id,
        workspace_id=extra.pop("workspace_id", workspace.id),
        name=name,
        type="stock",
        currency=extra.pop("currency", "BRL"),
        valuation_method="market_price",
        ticker=extra.pop("ticker", None),
        last_price=Decimal("30.00"),
        position=0,
        **extra,
    )
    session.add(asset)
    await session.commit()
    await session.refresh(asset)
    return asset


@pytest_asyncio.fixture
async def acme(session: AsyncSession, test_user: User, test_workspace: Workspace) -> Asset:
    return await _asset(session, test_user, test_workspace, "Acme", ticker="ACME3.SA")


@pytest_asyncio.fixture
async def beta(session: AsyncSession, test_user: User, test_workspace: Workspace) -> Asset:
    return await _asset(session, test_user, test_workspace, "Beta", ticker="BETA11.SA")


@pytest_asyncio.fixture
async def account(client: AsyncClient, auth_headers) -> dict:
    resp = await client.post(
        "/api/accounts",
        headers=auth_headers,
        json={"name": "Broker", "type": "checking", "balance": 0, "currency": "BRL"},
    )
    assert resp.status_code in (200, 201), resp.text
    return resp.json()


async def _tx(client: AsyncClient, headers, account_id, amount, type_="credit", **extra) -> dict:
    payload = {
        "account_id": account_id,
        "description": extra.pop("description", "DIVIDENDO ACME"),
        "amount": amount,
        "date": extra.pop("date", "2026-10-10"),
        "type": type_,
        "currency": "BRL",
        **extra,
    }
    resp = await client.post("/api/transactions", headers=headers, json=payload)
    assert resp.status_code == 201, resp.text
    return resp.json()


def _link(asset: Asset, **extra) -> dict:
    return {"asset_id": str(asset.id), "income_type": extra.pop("income_type", "dividend"), **extra}


async def _put(client: AsyncClient, headers, tx: dict, *links: dict):
    return await client.put(
        f"/api/assets/income-links/{tx['id']}", headers=headers, json={"links": list(links)}
    )


# ---------------------------------------------------------------------------
# Entered on the holding
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_payout_entered_on_the_holding_moves_no_units(client, auth_headers, acme):
    await client.post(
        f"/api/assets/{acme.id}/transactions",
        headers=auth_headers,
        json={"kind": "buy", "quantity": 10, "price": 20, "date": "2026-01-01"},
    )

    resp = await client.post(
        f"/api/assets/{acme.id}/incomes",
        headers=auth_headers,
        json={
            "income_type": "interest_on_equity",
            "amount": "100.00",
            "tax_withheld": "15.00",
            "date": "2026-03-10",
            "ex_date": "2026-02-27",
        },
    )

    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert Decimal(body["net_amount"]) == Decimal("85.00")
    assert body["currency"] == "BRL"
    assert body["cash_transaction_id"] is None

    asset = (await client.get(f"/api/assets/{acme.id}", headers=auth_headers)).json()
    assert asset["units"] == 10
    assert round(asset["average_price"], 2) == 20.00
    assert asset["transaction_count"] == 1
    assert Decimal(asset["income_gross"]) == Decimal("100.00")
    assert Decimal(asset["income_net"]) == Decimal("85.00")


@pytest.mark.asyncio
async def test_a_payout_on_a_holding_with_no_ledger_keeps_its_value(client, auth_headers, acme):
    before = (await client.get(f"/api/assets/{acme.id}", headers=auth_headers)).json()

    await client.post(
        f"/api/assets/{acme.id}/incomes",
        headers=auth_headers,
        json={"income_type": "dividend", "amount": "10", "date": "2026-03-10"},
    )

    after = (await client.get(f"/api/assets/{acme.id}", headers=auth_headers)).json()
    assert after["units"] == before["units"]
    assert after["transaction_count"] == 0
    listed = (await client.get("/api/assets", headers=auth_headers)).json()
    assert Decimal(next(a for a in listed if a["id"] == str(acme.id))["income_net"]) == Decimal("10")


@pytest.mark.asyncio
async def test_tax_at_or_above_the_gross_is_refused(client, auth_headers, acme):
    resp = await client.post(
        f"/api/assets/{acme.id}/incomes",
        headers=auth_headers,
        json={"income_type": "dividend", "amount": "10", "tax_withheld": "10", "date": "2026-03-10"},
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_edit_and_delete_a_payout(client, auth_headers, acme):
    created = (
        await client.post(
            f"/api/assets/{acme.id}/incomes",
            headers=auth_headers,
            json={"income_type": "dividend", "amount": "10", "date": "2026-03-10", "ex_date": "2026-03-01"},
        )
    ).json()

    resp = await client.patch(
        f"/api/assets/incomes/{created['id']}",
        headers=auth_headers,
        json={"amount": "12", "tax_withheld": "2", "ex_date": None, "notes": "Q1"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert Decimal(body["net_amount"]) == Decimal("10")
    assert body["ex_date"] is None
    assert body["notes"] == "Q1"

    resp = await client.patch(
        f"/api/assets/incomes/{created['id']}", headers=auth_headers, json={"tax_withheld": "12"}
    )
    assert resp.status_code == 422

    assert (await client.delete(f"/api/assets/incomes/{created['id']}", headers=auth_headers)).status_code == 204
    assert (await client.get(f"/api/assets/{acme.id}/incomes", headers=auth_headers)).json() == []


@pytest.mark.asyncio
async def test_a_viewer_reads_but_cannot_write(client, auth_headers, viewer_auth_headers, acme):
    resp = await client.post(
        f"/api/assets/{acme.id}/incomes",
        headers=viewer_auth_headers,
        json={"income_type": "dividend", "amount": "10", "date": "2026-03-10"},
    )
    assert resp.status_code == 403
    assert (await client.get(f"/api/assets/{acme.id}/incomes", headers=viewer_auth_headers)).status_code == 200


@pytest.mark.asyncio
async def test_a_holding_of_another_workspace_is_not_found(
    client, auth_headers, session, test_user, test_workspace
):
    other = await _asset(session, test_user, test_workspace, "Other", workspace_id=uuid.uuid4())
    resp = await client.get(f"/api/assets/{other.id}/incomes", headers=auth_headers)
    assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Linked from a credit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_link_a_whole_credit_to_one_holding(client, auth_headers, account, acme, test_categories):
    category_id = str(test_categories[0].id)
    credit = await _tx(client, auth_headers, account["id"], 85, category_id=category_id)

    resp = await _put(client, auth_headers, credit, _link(acme, income_type="interest_on_equity", tax_withheld="15"))

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert Decimal(body["unallocated"]) == Decimal("0")
    [link] = body["links"]
    assert Decimal(link["cash_amount"]) == Decimal("85")
    assert Decimal(link["amount"]) == Decimal("100")
    assert Decimal(link["net_amount"]) == Decimal("85")

    [payout] = (await client.get(f"/api/assets/{acme.id}/incomes", headers=auth_headers)).json()
    assert payout["cash_transaction_id"] == credit["id"]
    assert payout["date"] == "2026-10-10"
    assert payout["cash_description"] == "DIVIDENDO ACME"

    # The credit is left as the bank sent it, and shows the link.
    read = (await client.get(f"/api/transactions/{credit['id']}", headers=auth_headers)).json()
    assert read["category_id"] == category_id
    assert Decimal(str(read["amount"])) == Decimal("85")
    assert read["asset_links"] == [
        {"asset_id": str(acme.id), "asset_name": "Acme", "ticker": "ACME3.SA", "income_type": "interest_on_equity"}
    ]
    listed = (await client.get("/api/transactions", headers=auth_headers)).json()
    rows = listed["items"] if isinstance(listed, dict) else listed
    assert next(r for r in rows if r["id"] == credit["id"])["asset_links"][0]["asset_name"] == "Acme"


@pytest.mark.asyncio
async def test_split_a_credit_across_holdings(client, auth_headers, account, acme, beta):
    credit = await _tx(client, auth_headers, account["id"], 55)

    resp = await _put(
        client, auth_headers, credit, _link(acme, cash_amount="40"), _link(beta, cash_amount="10")
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert Decimal(body["unallocated"]) == Decimal("5")
    assert {link["asset_name"]: Decimal(link["cash_amount"]) for link in body["links"]} == {
        "Acme": Decimal("40"),
        "Beta": Decimal("10"),
    }


@pytest.mark.parametrize(
    "links, message",
    [
        (lambda a, b: [_link(a, cash_amount="40"), _link(b, cash_amount="20")], "more than the transaction"),
        (lambda a, b: [_link(a, cash_amount="10"), _link(a, cash_amount="10")], "only once"),
        (lambda a, b: [_link(a), _link(b, cash_amount="10")], "its part"),
        (lambda a, b: [_link(a, cash_amount="60")], "more than the transaction"),
        (lambda a, b: [{"asset_id": str(uuid.uuid4()), "income_type": "dividend"}], "Asset not found"),
    ],
    ids=["parts-over-credit", "same-holding-twice", "part-missing", "one-part-over-credit", "unknown-holding"],
)
@pytest.mark.asyncio
async def test_a_link_that_breaks_a_rule_is_refused(client, auth_headers, account, acme, beta, links, message):
    credit = await _tx(client, auth_headers, account["id"], 55)

    resp = await _put(client, auth_headers, credit, *links(acme, beta))

    assert resp.status_code == 422
    assert message in resp.json()["detail"]
    assert (await client.get(f"/api/assets/{acme.id}/incomes", headers=auth_headers)).json() == []


@pytest.mark.asyncio
async def test_a_holding_of_another_workspace_cannot_be_linked(
    client, auth_headers, account, session, test_user, test_workspace
):
    other = await _asset(session, test_user, test_workspace, "Other", workspace_id=uuid.uuid4())
    credit = await _tx(client, auth_headers, account["id"], 55)

    resp = await _put(client, auth_headers, credit, _link(other))

    assert resp.status_code == 422
    assert "Asset not found" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_only_a_credit_outside_a_transfer_can_be_linked(client, auth_headers, account, acme):
    debit = await _tx(client, auth_headers, account["id"], 55, "debit")
    resp = await _put(client, auth_headers, debit, _link(acme))
    assert resp.status_code == 422
    assert "Only a credit" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_a_linked_credit_cannot_become_a_transfer(client, auth_headers, account, acme):
    other_account = (
        await client.post(
            "/api/accounts",
            headers=auth_headers,
            json={"name": "Bank", "type": "checking", "balance": 0, "currency": "BRL"},
        )
    ).json()
    credit = await _tx(client, auth_headers, account["id"], 55)
    # Far from the credit, so creating it doesn't pair them on its own.
    debit = await _tx(client, auth_headers, other_account["id"], 55, "debit", date="2026-01-02", description="Out")
    linked = await _put(client, auth_headers, credit, _link(acme))
    assert linked.status_code == 200, linked.text

    resp = await client.post(
        "/api/transactions/link-transfer",
        headers=auth_headers,
        json={"transaction_ids": [debit["id"], credit["id"]]},
    )

    assert resp.status_code in (400, 422), resp.text
    assert "asset income" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_relinking_keeps_the_payout_and_an_empty_list_unlinks(client, auth_headers, account, acme, beta):
    credit = await _tx(client, auth_headers, account["id"], 55)
    await _put(client, auth_headers, credit, _link(acme))
    [payout] = (await client.get(f"/api/assets/{acme.id}/incomes", headers=auth_headers)).json()
    await client.patch(f"/api/assets/incomes/{payout['id']}", headers=auth_headers, json={"notes": "kept"})

    resp = await _put(
        client, auth_headers, credit, _link(acme, cash_amount="45", tax_withheld="5"), _link(beta, cash_amount="10")
    )
    assert resp.status_code == 200, resp.text
    [again] = (await client.get(f"/api/assets/{acme.id}/incomes", headers=auth_headers)).json()
    assert again["id"] == payout["id"]
    assert again["notes"] == "kept"
    assert Decimal(again["amount"]) == Decimal("50")

    resp = await _put(client, auth_headers, credit)
    assert resp.status_code == 200
    assert resp.json()["links"] == []
    assert (await client.get(f"/api/assets/{acme.id}/incomes", headers=auth_headers)).json() == []
    assert (await client.get(f"/api/assets/{beta.id}/incomes", headers=auth_headers)).json() == []


@pytest.mark.asyncio
async def test_deleting_the_credit_removes_its_payouts(client, auth_headers, account, acme, session):
    credit = await _tx(client, auth_headers, account["id"], 55)
    await _put(client, auth_headers, credit, _link(acme))
    manual = await client.post(
        f"/api/assets/{acme.id}/incomes",
        headers=auth_headers,
        json={"income_type": "dividend", "amount": "10", "date": "2026-03-10"},
    )
    assert manual.status_code == 201

    resp = await client.delete(f"/api/transactions/{credit['id']}", headers=auth_headers)
    assert resp.status_code in (200, 204), resp.text

    left = (await session.execute(select(AssetIncome).where(AssetIncome.asset_id == acme.id))).scalars().all()
    assert [row.cash_transaction_id for row in left] == [None]


@pytest.mark.asyncio
async def test_a_linked_credit_keeps_its_direction_and_covers_its_links(client, auth_headers, account, acme):
    credit = await _tx(client, auth_headers, account["id"], 55)
    await _put(client, auth_headers, credit, _link(acme, cash_amount="50"))

    resp = await client.patch(f"/api/transactions/{credit['id']}", headers=auth_headers, json={"amount": 40})
    assert resp.status_code in (400, 422)
    assert "linked to holdings" in resp.json()["detail"]

    resp = await client.patch(f"/api/transactions/{credit['id']}", headers=auth_headers, json={"type": "debit"})
    assert resp.status_code in (400, 422)
    assert "direction" in resp.json()["detail"]

    resp = await client.patch(f"/api/transactions/{credit['id']}", headers=auth_headers, json={"amount": 50})
    assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
async def test_a_linked_payout_takes_its_date_and_net_from_the_credit(client, auth_headers, account, acme):
    credit = await _tx(client, auth_headers, account["id"], 85)
    await _put(client, auth_headers, credit, _link(acme))
    [payout] = (await client.get(f"/api/assets/{acme.id}/incomes", headers=auth_headers)).json()

    for change in ({"amount": "90"}, {"date": "2026-01-01"}):
        resp = await client.patch(f"/api/assets/incomes/{payout['id']}", headers=auth_headers, json=change)
        assert resp.status_code == 422, change

    resp = await client.patch(
        f"/api/assets/incomes/{payout['id']}",
        headers=auth_headers,
        json={"tax_withheld": "15", "income_type": "interest_on_equity"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert Decimal(body["amount"]) == Decimal("100")
    assert Decimal(body["net_amount"]) == Decimal("85")
    assert body["income_type"] == "interest_on_equity"


@pytest.mark.asyncio
async def test_a_viewer_cannot_link(client, viewer_auth_headers, auth_headers, account, acme):
    credit = await _tx(client, auth_headers, account["id"], 55)
    assert (await _put(client, viewer_auth_headers, credit, _link(acme))).status_code == 403
    resp = await client.get(f"/api/assets/income-links/{credit['id']}", headers=viewer_auth_headers)
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_a_credit_seen_from_another_workspace_names_no_holdings(
    client, auth_headers, account, acme, session
):
    from app.models.transaction import Transaction
    from app.services import asset_income_service

    credit = await _tx(client, auth_headers, account["id"], 55)
    await _put(client, auth_headers, credit, _link(acme))
    row = await session.get(Transaction, uuid.UUID(credit["id"]))

    await asset_income_service.annotate(session, [row], uuid.uuid4())
    assert row.asset_links is None

    await asset_income_service.annotate(session, [row], acme.workspace_id)
    assert [link.asset_name for link in row.asset_links] == ["Acme"]


@pytest.mark.asyncio
async def test_a_linked_credit_moves_its_payouts_and_keeps_its_currency(client, auth_headers, account, acme):
    credit = await _tx(client, auth_headers, account["id"], 55)
    await _put(client, auth_headers, credit, _link(acme))

    resp = await client.patch(
        f"/api/transactions/{credit['id']}", headers=auth_headers, json={"date": "2026-10-20"}
    )
    assert resp.status_code == 200, resp.text
    [payout] = (await client.get(f"/api/assets/{acme.id}/incomes", headers=auth_headers)).json()
    assert payout["date"] == "2026-10-20"

    resp = await client.patch(f"/api/transactions/{credit['id']}", headers=auth_headers, json={"currency": "USD"})
    assert resp.status_code in (400, 422)
    assert "currency" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_reading_a_credit_twice_lists_each_link_once(client, auth_headers, account, acme, session):
    from app.models.transaction import Transaction
    from app.services import asset_income_service

    credit = await _tx(client, auth_headers, account["id"], 55)
    await _put(client, auth_headers, credit, _link(acme))
    row = await session.get(Transaction, uuid.UUID(credit["id"]))

    await asset_income_service.annotate(session, [row], acme.workspace_id)
    await asset_income_service.annotate(session, [row], acme.workspace_id)
    assert len(row.asset_links) == 1

    await _put(client, auth_headers, credit)
    await asset_income_service.annotate(session, [row], acme.workspace_id)
    assert row.asset_links is None


@pytest.mark.asyncio
async def test_a_payout_keeps_the_currency_it_was_recorded_in(client, auth_headers, acme, session):
    await client.post(
        f"/api/assets/{acme.id}/incomes",
        headers=auth_headers,
        json={"income_type": "dividend", "amount": "10", "date": "2026-03-10"},
    )
    acme.currency = "USD"
    await session.commit()

    [payout] = (await client.get(f"/api/assets/{acme.id}/incomes", headers=auth_headers)).json()
    assert payout["currency"] == "BRL"
    asset = (await client.get(f"/api/assets/{acme.id}", headers=auth_headers)).json()
    assert asset["income_net"] is None


@pytest.mark.asyncio
async def test_relinking_keeps_a_payout_in_the_currency_it_was_recorded_in(
    client, auth_headers, account, acme, session
):
    credit = await _tx(client, auth_headers, account["id"], 55)
    await _put(client, auth_headers, credit, _link(acme, tax_withheld="5"))
    acme.currency = "USD"
    await session.commit()

    resp = await _put(client, auth_headers, credit, _link(acme, tax_withheld="6"))

    assert resp.status_code == 200, resp.text
    [link] = resp.json()["links"]
    assert link["asset_currency"] == "BRL"
    assert Decimal(link["amount"]) == Decimal("61")


@pytest.mark.asyncio
async def test_a_payout_dated_later_is_listed_but_not_yet_received(client, auth_headers, acme):
    for day in ("2026-03-10", "2099-01-02"):
        resp = await client.post(
            f"/api/assets/{acme.id}/incomes",
            headers=auth_headers,
            json={"income_type": "dividend", "amount": "10", "date": day},
        )
        assert resp.status_code == 201, resp.text

    assert len((await client.get(f"/api/assets/{acme.id}/incomes", headers=auth_headers)).json()) == 2
    asset = (await client.get(f"/api/assets/{acme.id}", headers=auth_headers)).json()
    assert Decimal(asset["income_net"]) == Decimal("10")


@pytest.mark.asyncio
async def test_a_gross_past_the_money_column_is_refused(client, auth_headers, account, acme):
    credit = await _tx(client, auth_headers, account["id"], 1)
    too_much = "9999999999999.99"

    resp = await _put(client, auth_headers, credit, _link(acme, tax_withheld=too_much))
    assert resp.status_code == 422, resp.text

    linked = await _put(client, auth_headers, credit, _link(acme))
    [link] = linked.json()["links"]
    resp = await client.patch(
        f"/api/assets/incomes/{link['income_id']}", headers=auth_headers, json={"tax_withheld": too_much}
    )
    assert resp.status_code == 422, resp.text


@pytest.mark.asyncio
async def test_changing_only_the_type_keeps_a_converted_net(
    client, auth_headers, account, session, test_user, test_workspace
):
    from datetime import date

    from app.models.fx_rate import FxRate

    usd = await _asset(session, test_user, test_workspace, "Usco", ticker="USCO", currency="USD")
    rate = FxRate(base_currency="USD", quote_currency="BRL", date=date(2026, 10, 10), rate=Decimal("5"), source="test")
    session.add(rate)
    await session.commit()
    credit = await _tx(client, auth_headers, account["id"], 100)
    first = await _put(client, auth_headers, credit, _link(usd, cash_amount="100"))
    assert Decimal(first.json()["links"][0]["amount"]) == Decimal("20")

    rate.rate = Decimal("4")
    await session.commit()
    resp = await _put(client, auth_headers, credit, _link(usd, cash_amount="100", income_type="interest"))

    [link] = resp.json()["links"]
    assert link["income_type"] == "interest"
    assert Decimal(link["amount"]) == Decimal("20")


@pytest.mark.asyncio
async def test_posting_a_credit_today_moves_its_payouts(client, auth_headers, account, acme):
    from app.core.app_clock import app_today

    credit = await _tx(client, auth_headers, account["id"], 50, status="pending")
    await _put(client, auth_headers, credit, _link(acme))

    resp = await client.post(f"/api/transactions/{credit['id']}/post-today", headers=auth_headers)
    assert resp.status_code == 200, resp.text

    [payout] = (await client.get(f"/api/assets/{acme.id}/incomes", headers=auth_headers)).json()
    assert payout["date"] == app_today().isoformat()


@pytest.mark.asyncio
async def test_detection_never_pairs_a_linked_credit(
    client, auth_headers, account, acme, session, test_workspace
):
    from app.services import transfer_detection_service

    other = (
        await client.post(
            "/api/accounts",
            headers=auth_headers,
            json={"name": "Savings", "type": "savings", "balance": 0, "currency": "BRL"},
        )
    ).json()
    credit = await _tx(client, auth_headers, account["id"], 100, description="TED RECEBIDA")
    await _put(client, auth_headers, credit, _link(acme))
    await _tx(client, auth_headers, other["id"], 100, type_="debit", description="TED ENVIADA")

    # Detection runs when the debit is created, and again on demand.
    seen = (await client.get(f"/api/transactions/{credit['id']}", headers=auth_headers)).json()
    assert seen["transfer_pair_id"] is None
    assert await transfer_detection_service.detect_transfer_pairs(session, test_workspace.id) == 0
    # The same rows unlinked do pair, so the link is what keeps them apart.
    await _put(client, auth_headers, credit)
    assert await transfer_detection_service.detect_transfer_pairs(session, test_workspace.id) == 1
