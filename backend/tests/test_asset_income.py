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


async def _incomes(client: AsyncClient, headers, asset: Asset) -> dict:
    resp = await client.get(f"/api/assets/{asset.id}/incomes", headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _items(client: AsyncClient, headers, asset: Asset) -> list[dict]:
    return (await _incomes(client, headers, asset))["items"]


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
    # The holdings list doesn't read payouts: they have their own list.
    assert "income_gross" not in asset and "income_net" not in asset
    listed = await _incomes(client, auth_headers, acme)
    assert Decimal(listed["received_gross"]) == Decimal("100.00")
    assert Decimal(listed["received_net"]) == Decimal("85.00")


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
    assert Decimal((await _incomes(client, auth_headers, acme))["received_net"]) == Decimal("10")


@pytest.mark.asyncio
async def test_tax_at_or_above_the_gross_is_refused(client, auth_headers, acme):
    resp = await client.post(
        f"/api/assets/{acme.id}/incomes",
        headers=auth_headers,
        json={"income_type": "dividend", "amount": "10", "tax_withheld": "10", "date": "2026-03-10"},
    )
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "asset_income_tax_not_below_gross"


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
    assert resp.json()["detail"]["code"] == "asset_income_tax_not_below_gross"

    assert (await client.delete(f"/api/assets/incomes/{created['id']}", headers=auth_headers)).status_code == 204
    assert await _items(client, auth_headers, acme) == []
    # Gone: a write that reselects it under its lock finds nothing.
    resp = await client.patch(f"/api/assets/incomes/{created['id']}", headers=auth_headers, json={"notes": "x"})
    assert resp.status_code == 404
    assert (await client.delete(f"/api/assets/incomes/{created['id']}", headers=auth_headers)).status_code == 404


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

    [payout] = await _items(client, auth_headers, acme)
    assert payout["cash_transaction_id"] == credit["id"]
    assert payout["date"] == "2026-10-10"
    assert payout["cash_description"] == "DIVIDENDO ACME"
    assert payout["cash_basis"] == "net"
    assert payout["is_received"] is True

    # The credit is left as the bank sent it, and shows the link.
    read = (await client.get(f"/api/transactions/{credit['id']}", headers=auth_headers)).json()
    assert read["category_id"] == category_id
    assert Decimal(str(read["amount"])) == Decimal("85")
    assert read["asset_links"] == [
        {
            "asset_id": str(acme.id),
            "asset_name": "Acme",
            "ticker": "ACME3.SA",
            "asset_type": "stock",
            "isin": None,
            "income_type": "interest_on_equity",
        }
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
    "links, code",
    [
        (lambda a, b: [_link(a, cash_amount="40"), _link(b, cash_amount="20")], "asset_income_parts_over_credit"),
        (lambda a, b: [_link(a, cash_amount="10"), _link(a, cash_amount="10")], "asset_income_holding_twice"),
        (lambda a, b: [_link(a), _link(b, cash_amount="10")], "asset_income_part_missing"),
        (lambda a, b: [_link(a, cash_amount="60")], "asset_income_parts_over_credit"),
        (lambda a, b: [{"asset_id": str(uuid.uuid4()), "income_type": "dividend"}], "asset_income_asset_not_found"),
        (lambda a, b: [_link(a, converted_part="10")], "asset_income_converted_part_same_currency"),
        (lambda a, b: [_link(a, cash_basis="gross", tax_withheld="55")], "asset_income_tax_not_below_gross"),
        (lambda a, b: [_link(a, tax_withheld="9999999999999.99")], "asset_income_gross_too_large"),
    ],
    ids=[
        "parts-over-credit",
        "same-holding-twice",
        "part-missing",
        "one-part-over-credit",
        "unknown-holding",
        "stated-part-in-the-same-currency",
        "tax-at-the-gross",
        "gross-too-large",
    ],
)
@pytest.mark.asyncio
async def test_a_link_that_breaks_a_rule_is_refused(client, auth_headers, account, acme, beta, links, code):
    credit = await _tx(client, auth_headers, account["id"], 55)

    resp = await _put(client, auth_headers, credit, *links(acme, beta))

    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert detail["code"] == code
    assert detail["message"]
    assert await _items(client, auth_headers, acme) == []


@pytest.mark.asyncio
async def test_a_holding_of_another_workspace_cannot_be_linked(
    client, auth_headers, account, session, test_user, test_workspace
):
    other = await _asset(session, test_user, test_workspace, "Other", workspace_id=uuid.uuid4())
    credit = await _tx(client, auth_headers, account["id"], 55)

    resp = await _put(client, auth_headers, credit, _link(other))

    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "asset_income_asset_not_found"


@pytest.mark.asyncio
async def test_only_a_credit_outside_a_transfer_can_be_linked(client, auth_headers, account, acme):
    debit = await _tx(client, auth_headers, account["id"], 55, "debit")
    resp = await _put(client, auth_headers, debit, _link(acme))
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "asset_income_not_credit"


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

    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"]["code"] == "asset_income_transfer_linked"


@pytest.mark.asyncio
async def test_relinking_keeps_the_payout_and_an_empty_list_unlinks(client, auth_headers, account, acme, beta):
    credit = await _tx(client, auth_headers, account["id"], 55)
    await _put(client, auth_headers, credit, _link(acme))
    [payout] = await _items(client, auth_headers, acme)
    await client.patch(f"/api/assets/incomes/{payout['id']}", headers=auth_headers, json={"notes": "kept"})

    resp = await _put(
        client, auth_headers, credit, _link(acme, cash_amount="45", tax_withheld="5"), _link(beta, cash_amount="10")
    )
    assert resp.status_code == 200, resp.text
    [again] = await _items(client, auth_headers, acme)
    assert again["id"] == payout["id"]
    assert again["notes"] == "kept"
    assert Decimal(again["amount"]) == Decimal("50")

    resp = await _put(client, auth_headers, credit)
    assert resp.status_code == 200
    assert resp.json()["links"] == []
    assert await _items(client, auth_headers, acme) == []
    assert await _items(client, auth_headers, beta) == []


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
    assert resp.status_code == 400
    assert resp.json()["detail"] == {
        "code": "asset_income_edit_below_linked",
        "message": "The amount cannot be less than what is linked to holdings",
        "linked": "50.00",
    }

    resp = await client.patch(f"/api/transactions/{credit['id']}", headers=auth_headers, json={"type": "debit"})
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "asset_income_edit_direction"

    resp = await client.patch(f"/api/transactions/{credit['id']}", headers=auth_headers, json={"amount": 50})
    assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
async def test_a_linked_payout_takes_its_date_and_net_from_the_credit(client, auth_headers, account, acme):
    credit = await _tx(client, auth_headers, account["id"], 85)
    await _put(client, auth_headers, credit, _link(acme))
    [payout] = await _items(client, auth_headers, acme)

    for change, code in (
        ({"amount": "90"}, "asset_income_linked_amount"),
        ({"date": "2026-01-01"}, "asset_income_linked_date"),
        ({"income_type": None}, "asset_income_field_empty"),
    ):
        resp = await client.patch(f"/api/assets/incomes/{payout['id']}", headers=auth_headers, json=change)
        assert resp.status_code == 422, change
        assert resp.json()["detail"]["code"] == code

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

    assert await asset_income_service.links_for(session, uuid.uuid4(), [row.id]) == {}

    found = await asset_income_service.links_for(session, acme.workspace_id, [row.id])
    assert [link.asset_name for link in found[row.id]] == ["Acme"]


@pytest.mark.asyncio
async def test_a_linked_credit_moves_its_payouts_and_keeps_its_currency(client, auth_headers, account, acme):
    credit = await _tx(client, auth_headers, account["id"], 55)
    await _put(client, auth_headers, credit, _link(acme))

    resp = await client.patch(
        f"/api/transactions/{credit['id']}", headers=auth_headers, json={"date": "2026-10-20"}
    )
    assert resp.status_code == 200, resp.text
    [payout] = await _items(client, auth_headers, acme)
    assert payout["date"] == "2026-10-20"

    resp = await client.patch(f"/api/transactions/{credit['id']}", headers=auth_headers, json={"currency": "USD"})
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "asset_income_edit_currency"


@pytest.mark.asyncio
async def test_reading_a_credit_twice_lists_each_link_once(client, auth_headers, account, acme):
    credit = await _tx(client, auth_headers, account["id"], 55)
    await _put(client, auth_headers, credit, _link(acme))

    for _ in range(2):
        read = (await client.get(f"/api/transactions/{credit['id']}", headers=auth_headers)).json()
        assert [link["asset_name"] for link in read["asset_links"]] == ["Acme"]

    await _put(client, auth_headers, credit)
    read = (await client.get(f"/api/transactions/{credit['id']}", headers=auth_headers)).json()
    assert read["asset_links"] is None


@pytest.mark.asyncio
async def test_a_payout_keeps_the_currency_it_was_recorded_in(client, auth_headers, acme, session):
    await client.post(
        f"/api/assets/{acme.id}/incomes",
        headers=auth_headers,
        json={"income_type": "dividend", "amount": "10", "date": "2026-03-10"},
    )
    acme.currency = "USD"
    await session.commit()

    listed = await _incomes(client, auth_headers, acme)
    [payout] = listed["items"]
    assert payout["currency"] == "BRL"
    assert listed["currency"] == "USD"
    assert listed["received_gross"] is None and listed["received_net"] is None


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
    assert link["currency"] == "BRL"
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

    listed = await _incomes(client, auth_headers, acme)
    assert [item["is_received"] for item in listed["items"]] == [False, True]
    assert Decimal(listed["received_net"]) == Decimal("10")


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

    [payout] = await _items(client, auth_headers, acme)
    assert payout["date"] == app_today().isoformat()
    assert payout["is_received"] is True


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


# ---------------------------------------------------------------------------
# The date read through the credit
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_linked_payout_keeps_no_date_and_follows_any_writer_of_the_credit(
    client, auth_headers, account, acme, session
):
    from datetime import date

    from sqlalchemy import update

    from app.models.transaction import Transaction

    credit = await _tx(client, auth_headers, account["id"], 55)
    await _put(client, auth_headers, credit, _link(acme))
    stored = (await session.execute(select(AssetIncome).where(AssetIncome.asset_id == acme.id))).scalar_one()
    assert stored.date is None

    # A writer that knows nothing of payouts (a sync filling a placeholder's
    # date, say) moves the credit: the payout moves with it.
    await session.execute(
        update(Transaction).where(Transaction.id == uuid.UUID(credit["id"])).values(date=date(2026, 11, 3))
    )
    await session.commit()

    [payout] = await _items(client, auth_headers, acme)
    assert payout["date"] == "2026-11-03"


@pytest.mark.asyncio
async def test_the_table_refuses_a_linked_payout_with_its_own_date(client, auth_headers, account, acme, session):
    from datetime import date

    from sqlalchemy.exc import IntegrityError

    credit = await _tx(client, auth_headers, account["id"], 55)
    session.add(
        AssetIncome(
            workspace_id=acme.workspace_id,
            asset_id=acme.id,
            income_type="dividend",
            currency="BRL",
            amount=Decimal("10"),
            tax_withheld=Decimal("0"),
            date=date(2026, 10, 10),
            cash_transaction_id=uuid.UUID(credit["id"]),
            cash_amount=Decimal("10"),
        )
    )
    with pytest.raises(IntegrityError):
        await session.flush()
    await session.rollback()


@pytest.mark.asyncio
async def test_a_holding_lists_its_payouts_newest_first_by_their_paid_date(client, auth_headers, account, acme):
    credit = await _tx(client, auth_headers, account["id"], 55, date="2026-05-05")
    await _put(client, auth_headers, credit, _link(acme))
    for day in ("2026-04-01", "2026-06-01"):
        await client.post(
            f"/api/assets/{acme.id}/incomes",
            headers=auth_headers,
            json={"income_type": "dividend", "amount": "10", "date": day},
        )

    listed = await _incomes(client, auth_headers, acme)

    assert set(listed) == {"asset_id", "currency", "received_gross", "received_net", "items"}
    assert listed["asset_id"] == str(acme.id)
    assert listed["currency"] == "BRL"
    assert [item["date"] for item in listed["items"]] == ["2026-06-01", "2026-05-05", "2026-04-01"]
    assert Decimal(listed["received_gross"]) == Decimal("75")


# ---------------------------------------------------------------------------
# Cash basis and the payout's own figures
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_credit_before_tax_is_the_gross(client, auth_headers, account, acme):
    credit = await _tx(client, auth_headers, account["id"], 100)

    resp = await _put(client, auth_headers, credit, _link(acme, cash_basis="gross", tax_withheld="15"))

    assert resp.status_code == 200, resp.text
    [link] = resp.json()["links"]
    assert link["cash_basis"] == "gross"
    assert Decimal(link["amount"]) == Decimal("100")
    assert Decimal(link["net_amount"]) == Decimal("85")
    assert Decimal(link["converted_part"]) == Decimal("100")

    # A tax edit keeps the gross the credit fixes.
    resp = await client.patch(
        f"/api/assets/incomes/{link['income_id']}", headers=auth_headers, json={"tax_withheld": "20"}
    )
    assert resp.status_code == 200, resp.text
    assert Decimal(resp.json()["amount"]) == Decimal("100")
    assert Decimal(resp.json()["net_amount"]) == Decimal("80")
    resp = await client.patch(
        f"/api/assets/incomes/{link['income_id']}", headers=auth_headers, json={"tax_withheld": "100"}
    )
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "asset_income_tax_not_below_gross"


@pytest.mark.asyncio
async def test_a_credit_after_tax_keeps_its_net_on_a_tax_edit(client, auth_headers, account, acme):
    credit = await _tx(client, auth_headers, account["id"], 85)
    [link] = (await _put(client, auth_headers, credit, _link(acme, tax_withheld="15"))).json()["links"]
    assert Decimal(link["converted_part"]) == Decimal("85")

    resp = await client.patch(
        f"/api/assets/incomes/{link['income_id']}", headers=auth_headers, json={"tax_withheld": "25"}
    )

    assert Decimal(resp.json()["amount"]) == Decimal("110")
    assert Decimal(resp.json()["net_amount"]) == Decimal("85")


async def _usd_holding(session, test_user, test_workspace) -> Asset:
    return await _asset(session, test_user, test_workspace, "Usco", ticker="USCO", currency="USD")


async def _rate(session, rate: str, day=None):
    from datetime import date

    from app.models.fx_rate import FxRate

    row = FxRate(
        base_currency="USD",
        quote_currency="BRL",
        date=day or date(2026, 10, 10),
        rate=Decimal(rate),
        source="test",
    )
    session.add(row)
    await session.commit()
    return row


@pytest.mark.asyncio
async def test_a_part_stated_in_the_holdings_currency_is_used_as_given(
    client, auth_headers, account, session, test_user, test_workspace
):
    usd = await _usd_holding(session, test_user, test_workspace)
    await _rate(session, "5")
    credit = await _tx(client, auth_headers, account["id"], 500)

    resp = await _put(
        client, auth_headers, credit, _link(usd, converted_part="98.50", cash_basis="gross", tax_withheld="10")
    )

    assert resp.status_code == 200, resp.text
    [link] = resp.json()["links"]
    assert link["currency"] == "USD"
    assert Decimal(link["cash_amount"]) == Decimal("500")
    assert Decimal(link["converted_part"]) == Decimal("98.50")
    assert Decimal(link["amount"]) == Decimal("98.50")
    assert Decimal(link["net_amount"]) == Decimal("88.50")


@pytest.mark.asyncio
async def test_a_part_left_out_converts_at_the_credits_date(
    client, auth_headers, account, session, test_user, test_workspace
):
    usd = await _usd_holding(session, test_user, test_workspace)
    await _rate(session, "5")
    credit = await _tx(client, auth_headers, account["id"], 500)

    [link] = (await _put(client, auth_headers, credit, _link(usd, tax_withheld="15"))).json()["links"]

    assert Decimal(link["converted_part"]) == Decimal("100")
    assert Decimal(link["amount"]) == Decimal("115")


@pytest.mark.asyncio
async def test_a_kept_link_is_reconverted_only_when_its_part_or_basis_changes(
    client, auth_headers, account, session, test_user, test_workspace
):
    usd = await _usd_holding(session, test_user, test_workspace)
    rate = await _rate(session, "5")
    credit = await _tx(client, auth_headers, account["id"], 500)
    await _put(client, auth_headers, credit, _link(usd, cash_amount="500"))
    rate.rate = Decimal("4")
    await session.commit()

    [kept] = (await _put(client, auth_headers, credit, _link(usd, cash_amount="500", tax_withheld="5"))).json()["links"]
    assert Decimal(kept["converted_part"]) == Decimal("100")
    assert Decimal(kept["amount"]) == Decimal("105")

    [rebased] = (
        await _put(client, auth_headers, credit, _link(usd, cash_amount="500", cash_basis="gross"))
    ).json()["links"]
    assert Decimal(rebased["converted_part"]) == Decimal("125")


@pytest.mark.asyncio
async def test_no_rate_asks_for_the_amount_in_the_holdings_currency(
    client, auth_headers, account, session, test_user, test_workspace
):
    usd = await _usd_holding(session, test_user, test_workspace)
    credit = await _tx(client, auth_headers, account["id"], 500)

    resp = await _put(client, auth_headers, credit, _link(usd))

    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert detail["code"] == "asset_income_no_rate"
    assert (detail["from"], detail["to"], detail["date"]) == ("BRL", "USD", "2026-10-10")
    assert await _items(client, auth_headers, usd) == []

    # The broker's own figure needs no rate.
    resp = await _put(client, auth_headers, credit, _link(usd, converted_part="90"))
    assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
async def test_a_rate_fetched_while_linking_does_not_commit_the_request(
    client, auth_headers, account, session, test_user, test_workspace
):
    from unittest.mock import AsyncMock, patch

    from sqlalchemy import event

    from app.models.fx_rate import FxRate
    from app.services.fx_rate_service import reset_fx_failure_cache
    from tests.conftest import engine

    usd = await _usd_holding(session, test_user, test_workspace)
    credit = await _tx(client, auth_headers, account["id"], 500)
    reset_fx_failure_cache()
    commits: list[int] = []

    def _count(_conn) -> None:
        commits.append(1)

    with patch("app.services.fx_rate_service.OpenExchangeRatesProvider") as provider_class:
        provider = provider_class.return_value
        provider.name = "test"
        provider.fetch_historical = AsyncMock(return_value={"USD": Decimal("1"), "BRL": Decimal("5")})
        provider.fetch_latest = AsyncMock(return_value={"USD": Decimal("1"), "BRL": Decimal("5")})
        event.listen(engine.sync_engine, "commit", _count)
        try:
            resp = await _put(client, auth_headers, credit, _link(usd))
        finally:
            event.remove(engine.sync_engine, "commit", _count)

    assert resp.status_code == 200, resp.text
    assert Decimal(resp.json()["links"][0]["converted_part"]) == Decimal("100")
    # The route's own commit, and no other: a commit in the conversion would
    # have released the credit's lock before the links were written.
    assert len(commits) == 1
    assert (await session.execute(select(FxRate).where(FxRate.quote_currency == "BRL"))).scalars().first()


# ---------------------------------------------------------------------------
# Types and what is received
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_return_of_capital_is_listed_but_not_received_income(client, auth_headers, acme):
    for income_type, amount in (("distribution", "10"), ("return_of_capital", "100")):
        resp = await client.post(
            f"/api/assets/{acme.id}/incomes",
            headers=auth_headers,
            json={"income_type": income_type, "amount": amount, "date": "2026-03-10"},
        )
        assert resp.status_code == 201, resp.text

    listed = await _incomes(client, auth_headers, acme)

    assert sorted(item["income_type"] for item in listed["items"]) == ["distribution", "return_of_capital"]
    assert Decimal(listed["received_gross"]) == Decimal("10")


@pytest.mark.parametrize(
    "credit_extra, change, received",
    [
        ({}, None, True),
        ({"status": "pending"}, None, False),
        ({"date": "2099-01-02"}, None, False),
        ({}, "ignore", False),
    ],
    ids=["posted", "pending", "future", "ignored"],
)
@pytest.mark.asyncio
async def test_a_linked_payout_is_received_once_its_credit_is(
    client, auth_headers, account, acme, session, credit_extra, change, received
):
    from sqlalchemy import update

    from app.models.transaction import Transaction

    credit = await _tx(client, auth_headers, account["id"], 55, **credit_extra)
    assert (await _put(client, auth_headers, credit, _link(acme))).status_code == 200
    if change == "ignore":
        await session.execute(
            update(Transaction).where(Transaction.id == uuid.UUID(credit["id"])).values(is_ignored=True)
        )
        await session.commit()

    listed = await _incomes(client, auth_headers, acme)

    [payout] = listed["items"]
    assert payout["is_received"] is received
    assert (listed["received_net"] is not None) is received


# ---------------------------------------------------------------------------
# Relinking and the workspace boundary
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_relink_that_drops_a_holding_deletes_its_payout(client, auth_headers, account, acme, beta):
    credit = await _tx(client, auth_headers, account["id"], 55)
    await _put(client, auth_headers, credit, _link(acme, cash_amount="40"), _link(beta, cash_amount="15"))

    resp = await _put(client, auth_headers, credit, _link(acme, cash_amount="55"))

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert Decimal(body["unallocated"]) == Decimal("0")
    assert [link["asset_name"] for link in body["links"]] == ["Acme"]
    assert await _items(client, auth_headers, beta) == []


@pytest.mark.asyncio
async def test_link_reads_stay_in_the_credits_workspace(
    client, auth_headers, account, acme, session, test_user, test_workspace
):
    from app.models.transaction import Transaction
    from app.services import asset_income_service

    credit = await _tx(client, auth_headers, account["id"], 55)
    other_ws_id = uuid.uuid4()
    stranger = await _asset(session, test_user, test_workspace, "Stranger", workspace_id=other_ws_id)
    # A payout of another workspace pointing at this credit: never written by
    # the app, but nothing it reads may count it.
    session.add(
        AssetIncome(
            workspace_id=other_ws_id,
            asset_id=stranger.id,
            income_type="dividend",
            currency="BRL",
            amount=Decimal("50"),
            tax_withheld=Decimal("0"),
            cash_transaction_id=uuid.UUID(credit["id"]),
            cash_amount=Decimal("50"),
        )
    )
    await session.commit()
    row = await session.get(Transaction, uuid.UUID(credit["id"]))

    assert await asset_income_service.is_linked(session, row.id) is False
    assert await asset_income_service.linked_total(session, row.id) == Decimal("0")
    links = await asset_income_service.get_links(session, row)
    assert links.links == [] and links.unallocated == Decimal("55")

    resp = await _put(client, auth_headers, credit, _link(acme))
    assert resp.status_code == 200, resp.text
    assert [link["asset_name"] for link in resp.json()["links"]] == ["Acme"]
    # The other workspace's row is left alone by the relink.
    left = (await session.execute(select(AssetIncome).where(AssetIncome.asset_id == stranger.id))).scalars().all()
    assert len(left) == 1


@pytest.mark.asyncio
async def test_an_edit_of_a_linked_credit_is_refused_with_a_code(account, acme, session, client, auth_headers):
    from app.models.transaction import Transaction
    from app.services import asset_income_service

    credit = await _tx(client, auth_headers, account["id"], 55)
    await _put(client, auth_headers, credit, _link(acme, cash_amount="50"))
    row = await session.get(Transaction, uuid.UUID(credit["id"]))

    edits = (
        (asset_income_service.check_edit(session, row, new_type="debit"), "asset_income_edit_direction"),
        (asset_income_service.check_edit(session, row, new_currency="USD"), "asset_income_edit_currency"),
        (asset_income_service.check_edit(session, row, new_amount=Decimal("40")), "asset_income_edit_below_linked"),
    )
    for edit, code in edits:
        with pytest.raises(asset_income_service.IncomeLinkError) as refused:
            await edit
        assert refused.value.code == code
    with pytest.raises(asset_income_service.IncomeLinkError) as refused:
        await asset_income_service.ensure_can_be_transfer(session, row.id)
    assert refused.value.code == "asset_income_transfer_linked"


# ---------------------------------------------------------------------------
# What may be linked (B6)
# ---------------------------------------------------------------------------


async def _row(session: AsyncSession, acme: Asset, account: dict, **fields):
    from datetime import date as date_

    from app.models.transaction import Transaction

    tx = Transaction(
        id=uuid.uuid4(),
        user_id=acme.user_id,
        workspace_id=acme.workspace_id,
        account_id=uuid.UUID(account["id"]),
        description=fields.pop("description", "DIVIDENDO ACME"),
        amount=Decimal(fields.pop("amount", "55")),
        currency="BRL",
        date=fields.pop("date", date_(2026, 10, 10)),
        type=fields.pop("type", "credit"),
        source=fields.pop("source", "manual"),
        **fields,
    )
    session.add(tx)
    await session.commit()
    return {"id": str(tx.id)}


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["opening_balance", "settlement", "mortgage_principal"])
async def test_a_bookkeeping_row_cannot_be_linked(client, auth_headers, account, acme, session, source):
    credit = await _row(session, acme, account, source=source)

    resp = await _put(client, auth_headers, credit, _link(acme))

    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"]["code"] == "asset_income_bookkeeping_source"


@pytest.mark.asyncio
async def test_an_ignored_credit_cannot_be_linked(client, auth_headers, account, acme, session, test_user):
    from app.models.category import Category

    ignored = await _row(session, acme, account, is_ignored=True)
    resp = await _put(client, auth_headers, ignored, _link(acme))
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"]["code"] == "asset_income_ignored"

    hidden = Category(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=acme.workspace_id,
        name="Hidden", icon="eye-off", color="#000000", is_ignored=True,
    )
    session.add(hidden)
    await session.commit()
    in_ignored_category = await _row(session, acme, account, category_id=hidden.id)
    resp = await _put(client, auth_headers, in_ignored_category, _link(acme))
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"]["code"] == "asset_income_ignored"


@pytest.mark.asyncio
async def test_a_pending_credit_can_be_linked(client, auth_headers, account, acme, session):
    pending = await _row(session, acme, account, status="pending")

    resp = await _put(client, auth_headers, pending, _link(acme))

    assert resp.status_code == 200, resp.text
    [payout] = await _items(client, auth_headers, acme)
    assert payout["is_received"] is False


async def _reimburse(client: AsyncClient, headers, anchor: dict, counterpart: dict, amount="30"):
    return await client.put(
        f"/api/transactions/{anchor['id']}/reimbursements",
        headers=headers,
        json={"allocations": [{"counterpart_id": counterpart["id"], "amount": amount}]},
    )


@pytest.mark.asyncio
async def test_a_reimbursement_cannot_be_linked_to_a_holding(client, auth_headers, account, acme):
    dinner = await _tx(client, auth_headers, account["id"], 100, "debit", description="Dinner")
    payback = await _tx(client, auth_headers, account["id"], 30, description="Pix Ana")
    assert (await _reimburse(client, auth_headers, dinner, payback)).status_code == 200

    resp = await _put(client, auth_headers, payback, _link(acme))

    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"]["code"] == "asset_income_reimbursement_linked"
    assert await _items(client, auth_headers, acme) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["counterpart", "anchor"])
async def test_a_credit_linked_to_a_holding_cannot_be_a_reimbursement(
    client, auth_headers, account, acme, side
):
    credit = await _tx(client, auth_headers, account["id"], 30)
    debit = await _tx(client, auth_headers, account["id"], 100, "debit", description="Dinner")
    assert (await _put(client, auth_headers, credit, _link(acme))).status_code == 200

    if side == "counterpart":
        resp = await _reimburse(client, auth_headers, debit, credit)
    else:
        resp = await _reimburse(client, auth_headers, credit, debit)

    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"]["code"] == "asset_income_payout_linked"


@pytest.mark.asyncio
async def test_a_credit_linked_to_a_holding_is_not_offered_as_a_reimbursement(
    client, auth_headers, account, acme
):
    dinner = await _tx(client, auth_headers, account["id"], 100, "debit", description="Dinner")
    linked = await _tx(client, auth_headers, account["id"], 30, description="Pix Ana")
    free = await _tx(client, auth_headers, account["id"], 20, description="Pix Bia")
    assert (await _put(client, auth_headers, linked, _link(acme))).status_code == 200

    resp = await client.get(
        f"/api/transactions/{dinner['id']}/reimbursement-candidates", headers=auth_headers
    )

    assert resp.status_code == 200, resp.text
    assert [row["id"] for row in resp.json()] == [free["id"]]


# ---------------------------------------------------------------------------
# Transfers (B7)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_credit_linked_to_a_holding_is_no_transfer_candidate(client, auth_headers, account, acme):
    bank = (
        await client.post(
            "/api/accounts",
            headers=auth_headers,
            json={"name": "Bank", "type": "checking", "balance": 0, "currency": "BRL"},
        )
    ).json()
    # Far enough apart that creating them doesn't pair them on its own.
    out = await _tx(client, auth_headers, bank["id"], 55, "debit", date="2026-09-20", description="Out")
    linked = await _tx(client, auth_headers, account["id"], 55)
    resp = await _put(client, auth_headers, linked, _link(acme))
    assert resp.status_code == 200, resp.text

    resp = await client.get(f"/api/transactions/{out['id']}/transfer-candidates", headers=auth_headers)
    assert resp.status_code == 200, resp.text
    assert linked["id"] not in [row["id"] for row in resp.json()]

    resp = await client.get(f"/api/transactions/{linked['id']}/transfer-candidates", headers=auth_headers)
    assert resp.status_code == 200, resp.text
    assert resp.json() == []


# ---------------------------------------------------------------------------
# Assets module off (B8)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_transactions_name_holdings_only_with_the_assets_module(
    monkeypatch, client, auth_headers, account, acme, session, test_user
):
    from app.core.config import get_settings
    from app.services import module_limit_service
    from app.services.module_service import ModuleId

    credit = await _tx(client, auth_headers, account["id"], 55)
    assert (await _put(client, auth_headers, credit, _link(acme))).status_code == 200

    async def links() -> tuple:
        listed = (await client.get("/api/transactions", headers=auth_headers)).json()["items"]
        [row] = [item for item in listed if item["id"] == credit["id"]]
        one = (await client.get(f"/api/transactions/{credit['id']}", headers=auth_headers)).json()
        return row["asset_links"], one["asset_links"]

    listed, one = await links()
    assert [link["asset_name"] for link in listed] == ["Acme"]
    assert listed[0]["asset_type"] == "stock"
    assert one == listed

    monkeypatch.setattr(get_settings(), "managed_instance", True)
    await module_limit_service.set_limit(
        session, test_user.id, [m.value for m in ModuleId if m is not ModuleId.ASSETS]
    )
    await session.commit()

    assert await links() == (None, None)
    # The guards stay: the module is off, the links are still there.
    resp = await client.patch(f"/api/transactions/{credit['id']}", headers=auth_headers, json={"amount": 10})
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "asset_income_edit_below_linked"


# ---------------------------------------------------------------------------
# A bank charge taking over a placeholder (B6)
# ---------------------------------------------------------------------------


async def _linked_credit(session: AsyncSession, workspace, user, account_id, *links):
    """A credit with payouts, written as `replace_links` leaves them."""
    from datetime import date as date_

    from app.models.transaction import Transaction

    tx = Transaction(
        id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, account_id=account_id,
        description="FII rendimento", amount=Decimal("100"), currency="BRL",
        date=date_(2026, 1, 10), type="credit", source="recurring", status="pending",
    )
    session.add(tx)
    await session.flush()
    for asset, part, tax, basis in links:
        converted = Decimal(part)
        session.add(AssetIncome(
            workspace_id=workspace.id, asset_id=asset.id, income_type="distribution",
            currency=asset.currency, cash_transaction_id=tx.id, cash_amount=Decimal(part),
            cash_basis=basis, tax_withheld=Decimal(tax),
            amount=converted if basis == "gross" else converted + Decimal(tax),
        ))
    await session.commit()
    return tx


async def _payouts(session: AsyncSession, *assets: Asset) -> list[AssetIncome]:
    result = await session.execute(
        select(AssetIncome)
        .where(AssetIncome.asset_id.in_([a.id for a in assets]))
        .order_by(AssetIncome.amount.desc())
        .execution_options(populate_existing=True)
    )
    return list(result.scalars())


@pytest.mark.asyncio
async def test_a_smaller_charge_shares_itself_out_over_the_payouts(
    session, test_user, test_workspace, test_account, acme, beta
):
    from app.services import asset_income_service

    tx = await _linked_credit(
        session, test_workspace, test_user, test_account.id,
        (acme, "60", "6", "net"), (beta, "40", "4", "gross"),
    )
    tx.amount = Decimal("90")
    await asset_income_service.follow_takeover(session, tx, Decimal("100"), "BRL")

    first, second = await _payouts(session, acme, beta)
    assert (first.cash_amount, first.tax_withheld, first.amount) == (
        Decimal("54.00"), Decimal("5.40"), Decimal("59.40"),
    )
    # The gross basis keeps the part as its gross.
    assert (second.cash_amount, second.tax_withheld, second.amount) == (
        Decimal("36.00"), Decimal("3.60"), Decimal("36.00"),
    )
    assert first.cash_transaction_id == second.cash_transaction_id == tx.id


@pytest.mark.asyncio
async def test_a_charge_still_covering_its_payouts_leaves_them_alone(
    session, test_user, test_workspace, test_account, acme
):
    from app.services import asset_income_service

    tx = await _linked_credit(session, test_workspace, test_user, test_account.id, (acme, "80", "0", "net"))
    tx.amount = Decimal("90")
    await asset_income_service.follow_takeover(session, tx, Decimal("100"), "BRL")

    [payout] = await _payouts(session, acme)
    assert payout.cash_amount == Decimal("80")


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["currency", "direction", "too-small"])
async def test_a_charge_that_cannot_carry_its_payouts_lets_them_go(
    session, test_user, test_workspace, test_account, acme, beta, change
):
    from datetime import date as date_

    from app.services import asset_income_service

    tx = await _linked_credit(
        session, test_workspace, test_user, test_account.id,
        (acme, "60", "0", "net"), (beta, "40", "0", "net"),
    )
    tx.date = date_(2026, 1, 12)
    if change == "currency":
        tx.currency = "USD"
    elif change == "direction":
        tx.type = "debit"
    else:
        tx.amount = Decimal("0.01")
    await asset_income_service.follow_takeover(session, tx, Decimal("100"), "BRL")
    await session.commit()

    payouts = await _payouts(session, acme, beta)
    # On their holdings as entered there, paid on the credit's date.
    assert [(p.cash_transaction_id, p.cash_amount, p.date) for p in payouts] == [
        (None, None, date_(2026, 1, 12)),
        (None, None, date_(2026, 1, 12)),
    ]
    assert [p.amount for p in payouts] == [Decimal("60"), Decimal("40")]


@pytest.mark.asyncio
async def test_a_payout_scaled_to_nothing_lets_go_without_breaking_the_charge(
    session, test_user, test_workspace, test_account
):
    """A cross-currency figure that rounds to 0.00 would break the payout's
    CHECK and abort the import or sync: it leaves the credit instead, as it was."""
    from app.services import asset_income_service

    usd = await _asset(session, test_user, test_workspace, "Usco", ticker="USCO", currency="USD")
    tx = await _linked_credit(session, test_workspace, test_user, test_account.id)
    session.add(AssetIncome(
        workspace_id=test_workspace.id, asset_id=usd.id, income_type="dividend", currency="USD",
        cash_transaction_id=tx.id, cash_amount=Decimal("100"), cash_basis="net",
        tax_withheld=Decimal("0"), amount=Decimal("0.30"),
    ))
    await session.commit()
    tx.amount = Decimal("1")
    await asset_income_service.follow_takeover(session, tx, Decimal("100"), "BRL")
    await session.commit()

    [payout] = await _payouts(session, usd)
    assert (payout.cash_transaction_id, payout.amount, payout.tax_withheld) == (
        None, Decimal("0.30"), Decimal("0"),
    )


@pytest.mark.asyncio
async def test_a_gross_payout_left_with_no_net_keeps_its_recorded_tax(
    session, test_user, test_workspace, test_account, acme
):
    from app.services import asset_income_service

    tx = await _linked_credit(session, test_workspace, test_user, test_account.id, (acme, "1", "0.99", "gross"))
    tx.amount = Decimal("0.50")
    await asset_income_service.follow_takeover(session, tx, Decimal("100"), "BRL")
    await session.commit()

    [payout] = await _payouts(session, acme)
    assert (payout.cash_transaction_id, payout.amount, payout.tax_withheld) == (
        None, Decimal("1"), Decimal("0.99"),
    )


@pytest.mark.asyncio
async def test_an_imported_charge_taking_over_a_placeholder_resizes_its_payout(
    session, test_user, test_workspace, test_account, acme
):
    from datetime import date as date_
    from unittest.mock import AsyncMock, patch

    from app.schemas.recurring_transaction import RecurringTransactionCreate
    from app.schemas.transaction import TransactionImport
    from app.services import reconciliation_policy, reconciliation_rule_service
    from app.services.import_service import import_transactions
    from app.services.recurring_transaction_service import create_recurring_transaction

    await reconciliation_rule_service.upsert_override(
        session, test_workspace.id, test_user.id,
        reconciliation_policy.MATCH_RECURRING["node"], "same_account_exact",
        {"when": {"amount": {"match": "tolerance", "percent": "10"}, "unique_candidate": True}},
    )
    bill = await create_recurring_transaction(
        session, test_workspace.id, test_user.id,
        RecurringTransactionCreate(
            description="FII rendimento", amount=Decimal("100"), currency="BRL",
            type="credit", frequency="monthly", start_date=date_(2026, 1, 10),
            account_id=test_account.id,
        ),
    )
    bill.next_occurrence = date_(2026, 2, 10)
    placeholder = await _linked_credit(
        session, test_workspace, test_user, test_account.id, (acme, "100", "0", "net")
    )
    placeholder.recurring_transaction_id = bill.id
    placeholder.status = "posted"
    placeholder.amount_primary = Decimal("100")
    placeholder.fx_rate_used = Decimal("1")
    await session.commit()

    txns = [TransactionImport(description="FII RENDIMENTO", amount=Decimal("95"),
                              date=date_(2026, 1, 11), type="credit", currency="BRL")]
    with patch("app.services.import_service.apply_rules_to_transaction", new_callable=AsyncMock):
        imported, _, _, _ = await import_transactions(
            session, test_workspace.id, test_user.id, test_account.id, txns, "csv",
        )

    assert imported == 1
    await session.refresh(placeholder)
    assert placeholder.amount == Decimal("95")
    [payout] = await _payouts(session, acme)
    assert payout.cash_transaction_id == placeholder.id
    assert (payout.cash_amount, payout.amount) == (Decimal("95.00"), Decimal("95.00"))


@pytest.mark.asyncio
async def test_a_smaller_charge_keeps_every_payout_it_can_still_fund(
    session, test_user, test_workspace, test_account, acme, beta
):
    """0.99 and 0.01 over a credit lowered to 0.49: proportions alone would
    give the small part nothing; a cent each keeps both links."""
    from app.services import asset_income_service

    tx = await _linked_credit(
        session, test_workspace, test_user, test_account.id,
        (acme, "0.99", "0", "net"), (beta, "0.01", "0", "net"),
    )
    tx.amount = Decimal("0.49")
    await asset_income_service.follow_takeover(session, tx, Decimal("100"), "BRL")
    await session.commit()

    first, second = await _payouts(session, acme, beta)
    assert [(p.cash_transaction_id, p.cash_amount) for p in (first, second)] == [
        (tx.id, Decimal("0.48")), (tx.id, Decimal("0.01")),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(("corrected", "kept"), [("0.015", True), ("0.014", False)])
async def test_a_corrected_charge_funds_payouts_by_its_stored_cents(
    session, test_user, test_workspace, test_account, acme, beta, corrected, kept
):
    """A provider correction can carry more decimals than the column keeps:
    0.015 stores as 0.02 and still funds two one-cent parts, 0.014 stores as
    0.01 and cannot."""
    from app.services import asset_income_service

    tx = await _linked_credit(
        session, test_workspace, test_user, test_account.id,
        (acme, "0.01", "0", "net"), (beta, "0.01", "0", "net"),
    )
    tx.amount = Decimal(corrected)
    await asset_income_service.follow_takeover(session, tx, Decimal("0.02"), "BRL")
    await session.commit()

    first, second = await _payouts(session, acme, beta)
    expected = (tx.id, Decimal("0.01")) if kept else (None, None)
    assert [(p.cash_transaction_id, p.cash_amount) for p in (first, second)] == [expected, expected]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("whole", "parts", "expected"),
    [
        ("0.49", ["0.99", "0.01"], ["0.48", "0.01"]),
        ("90", ["60", "40"], ["54.00", "36.00"]),
        ("1", ["1", "1", "1"], ["0.34", "0.33", "0.33"]),
        ("0.02", ["5", "5", "5"], None),
        # A small part is never raised while the credit shrinks.
        ("0.99", ["0.01", "0.01", "0.98"], ["0.01", "0.01", "0.97"]),
        ("1.00", ["0.01", "1.00"], ["0.01", "0.99"]),
        ("0.02", ["0.01", "0.01", "0.01"], None),
    ],
)
async def test_a_charge_is_shared_out_in_whole_cents(whole, parts, expected):
    from app.services.asset_income_service import _share_out

    shares = _share_out(Decimal(whole), [Decimal(p) for p in parts])
    if expected is None:
        assert shares is None
    else:
        assert shares == [Decimal(e) for e in expected]
        assert sum(shares) == Decimal(whole)


def test_a_shared_out_charge_never_raises_a_part():
    """Over many random splits: shares add up to the credit, each keeps a
    cent, and none ends above the part it was."""
    import random

    from app.services.asset_income_service import _share_out

    rng = random.Random(2457)
    cent = Decimal("0.01")
    for _ in range(2000):
        parts = [Decimal(rng.choice([1, 1, 2, 3, 50, 99, 1000, 123456])) * cent for _ in range(rng.randint(1, 5))]
        total = sum(parts)
        whole = Decimal(rng.randint(0, int(total / cent) - 1)) * cent
        shares = _share_out(whole, parts)
        if whole < cent * len(parts):
            assert shares is None
            continue
        assert shares is not None
        assert sum(shares) == whole
        assert all(cent <= share <= part for share, part in zip(shares, parts))


# ---------------------------------------------------------------------------
# Access tokens
# ---------------------------------------------------------------------------


async def _token(client: AsyncClient, auth_headers, *scopes: str) -> dict:
    resp = await client.post(
        "/api/access-tokens", headers=auth_headers, json={"name": "script", "scopes": list(scopes)}
    )
    assert resp.status_code == 201, resp.text
    return {"Authorization": f"Bearer {resp.json()['token']}"}


@pytest.mark.asyncio
async def test_a_token_reads_each_side_of_a_link_only_with_its_scope(client, auth_headers, account, acme):
    """A link joins a holding and a credit: each side's data goes only to a
    token that may read it."""
    credit = await _tx(client, auth_headers, account["id"], 85)
    assert (await _put(client, auth_headers, credit, _link(acme, tax_withheld="15"))).status_code == 200

    transactions_only = await _token(client, auth_headers, "transactions:read")
    assets_only = await _token(client, auth_headers, "assets:write")
    both = await _token(client, auth_headers, "transactions:read", "assets:read")

    # The holding chip on a transaction is the holding's data.
    for headers, chip in ((transactions_only, None), (both, "Acme")):
        read = (await client.get(f"/api/transactions/{credit['id']}", headers=headers)).json()
        assert (read["asset_links"] or [{}])[0].get("asset_name") == chip
        listed = (await client.get("/api/transactions", headers=headers)).json()
        rows = listed["items"] if isinstance(listed, dict) else listed
        assert (next(r for r in rows if r["id"] == credit["id"])["asset_links"] or [{}])[0].get("asset_name") == chip

    # A credit's links and its part are the credit's data.
    for method in ("get", "put"):
        resp = await client.request(
            method.upper(), f"/api/assets/income-links/{credit['id']}", headers=assets_only,
            **({"json": {"links": []}} if method == "put" else {}),
        )
        assert resp.status_code == 403, resp.text
    assert (await client.get(f"/api/assets/income-links/{credit['id']}", headers=both)).status_code == 200

    [hidden] = await _items(client, assets_only, acme)
    assert hidden["cash_transaction_id"] == credit["id"]
    assert (hidden["cash_amount"], hidden["cash_currency"], hidden["cash_description"]) == (None, None, None)
    assert Decimal(hidden["net_amount"]) == Decimal("85")
    [shown] = await _items(client, both, acme)
    assert Decimal(shown["cash_amount"]) == Decimal("85")
    # The link is still there: the refused PUT replaced nothing.
    assert shown["cash_description"] == "DIVIDENDO ACME"


@pytest.mark.asyncio
async def test_a_refused_edit_names_the_linked_total_only_to_a_token_that_reads_holdings(
    client, auth_headers, account, acme
):
    credit = await _tx(client, auth_headers, account["id"], 55)
    await _put(client, auth_headers, credit, _link(acme, cash_amount="50"))

    for scopes, detail in (
        (("transactions:write",), {}),
        (("transactions:write", "assets:read"), {"linked": "50.00"}),
    ):
        headers = await _token(client, auth_headers, *scopes)
        resp = await client.patch(f"/api/transactions/{credit['id']}", headers=headers, json={"amount": 40})
        assert resp.status_code == 400, resp.text
        assert resp.json()["detail"] == {
            "code": "asset_income_edit_below_linked",
            "message": "The amount cannot be less than what is linked to holdings",
            **detail,
        }


# ---------------------------------------------------------------------------
# A form opened on links that changed since
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_save_from_a_stale_form_is_refused(client, auth_headers, account, acme, beta):
    """Two forms opened on one credit: the second save would replace the
    first one's payout without having seen it."""
    credit = await _tx(client, auth_headers, account["id"], 50)
    opened = (await client.get(f"/api/assets/income-links/{credit['id']}", headers=auth_headers)).json()

    first = await client.put(
        f"/api/assets/income-links/{credit['id']}", headers=auth_headers,
        json={"links": [_link(acme)], "version": opened["version"]},
    )
    assert first.status_code == 200, first.text
    assert first.json()["version"] != opened["version"]
    # The save answers with the version a read gives now.
    assert first.json()["version"] == (await client.get(
        f"/api/assets/income-links/{credit['id']}", headers=auth_headers
    )).json()["version"]

    stale = await client.put(
        f"/api/assets/income-links/{credit['id']}", headers=auth_headers,
        json={"links": [_link(beta)], "version": opened["version"]},
    )
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "asset_income_links_changed"
    assert [link["asset_id"] for link in (await client.get(
        f"/api/assets/income-links/{credit['id']}", headers=auth_headers
    )).json()["links"]] == [str(acme.id)]

    # So is one made after the credit's amount changed under the form.
    current = first.json()["version"]
    assert (await client.patch(
        f"/api/transactions/{credit['id']}", headers=auth_headers, json={"amount": 60},
    )).status_code == 200
    moved = await client.put(
        f"/api/assets/income-links/{credit['id']}", headers=auth_headers,
        json={"links": [], "version": current},
    )
    assert moved.status_code == 409

    # The version read now saves.
    fresh = (await client.get(f"/api/assets/income-links/{credit['id']}", headers=auth_headers)).json()
    resp = await client.put(
        f"/api/assets/income-links/{credit['id']}", headers=auth_headers,
        json={"links": [], "version": fresh["version"]},
    )
    assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
async def test_figures_typed_in_another_currency_are_refused(
    client, auth_headers, account, acme, session
):
    """A sync changed the holding's currency while the form was open: the
    figures typed in the old one must not be recorded in the new one."""
    credit = await _tx(client, auth_headers, account["id"], 50)
    acme.currency = "USD"
    await session.commit()

    resp = await _put(client, auth_headers, credit, _link(acme, tax_withheld="2", currency="BRL"))
    assert resp.status_code == 409
    assert resp.json()["detail"] == {
        "code": "asset_income_currency_changed",
        "message": "The payout is now recorded in USD: review its amounts",
        "currency": "USD",
    }
    assert (await _put(client, auth_headers, credit, _link(acme, currency="usd", converted_part="10"))).status_code == 200


@pytest.mark.asyncio
async def test_a_payout_typed_in_the_holdings_old_currency_is_refused(client, auth_headers, acme, session):
    acme.currency = "EUR"
    await session.commit()
    body = {"income_type": "dividend", "amount": "20", "date": "2026-10-10"}

    refused = await client.post(f"/api/assets/{acme.id}/incomes", headers=auth_headers, json={**body, "currency": "USD"})
    assert refused.status_code == 409
    assert refused.json()["detail"]["code"] == "asset_income_currency_changed"
    assert await _items(client, auth_headers, acme) == []

    saved = await client.post(f"/api/assets/{acme.id}/incomes", headers=auth_headers, json={**body, "currency": "eur"})
    assert saved.status_code == 201, saved.text


@pytest.mark.asyncio
async def test_a_link_names_the_holding_by_the_name_people_gave_it(
    client, auth_headers, account, acme, beta, session
):
    # The provider names stay on `name`; people see `display_name` (#2454).
    acme.display_name = "Zeta wallet"
    beta.display_name = "Alpha wallet"
    await session.commit()
    credit = await _tx(client, auth_headers, account["id"], 100)
    await _put(client, auth_headers, credit, _link(acme, cash_amount="60"), _link(beta, cash_amount="40"))

    links = (await client.get(f"/api/assets/income-links/{credit['id']}", headers=auth_headers)).json()["links"]
    assert [link["asset_name"] for link in links] == ["Alpha wallet", "Zeta wallet"]

    read = (await client.get(f"/api/transactions/{credit['id']}", headers=auth_headers)).json()
    assert [link["asset_name"] for link in read["asset_links"]] == ["Alpha wallet", "Zeta wallet"]
