"""Group spending aggregates: they must cover every split, not a page of them."""
import uuid
from datetime import date
from decimal import Decimal

import pytest
from httpx import AsyncClient

from app.models.fx_rate import FxRate
from app.models.transaction import Transaction
from app.models.transaction_split import TransactionSplit

pytestmark = pytest.mark.asyncio


async def _group_with_member(client: AsyncClient, auth_headers: dict):
    resp = await client.post(
        "/api/groups",
        headers=auth_headers,
        json={"name": "Flat", "kind": "social", "default_currency": "USD"},
    )
    assert resp.status_code == 201, resp.text
    group = resp.json()
    resp = await client.post(
        f"/api/groups/{group['id']}/members", headers=auth_headers, json={"name": "Alice"}
    )
    assert resp.status_code == 201, resp.text
    return group, resp.json()


async def test_summary_covers_every_split_not_just_the_recent_page(
    client, auth_headers, session, test_user, test_workspace, test_account, test_categories
):
    """Thirty debits of 10.00 across three months.

    A summary derived from the recent-transactions list would report 200.00
    over a single month, because that list stops at 20 rows.
    """
    group, member = await _group_with_member(client, auth_headers)

    for i in range(30):
        month = 1 + i // 10  # ten in each of January, February, March
        txn = Transaction(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            account_id=test_account.id,
            category_id=test_categories[0].id,
            description=f"Shared {i}",
            amount=Decimal("10.00"),
            date=date(2026, month, 1 + i % 10),
            type="debit",
            source="manual",
        )
        session.add(txn)
        session.add(
            TransactionSplit(
                id=uuid.uuid4(),
                transaction_id=txn.id,
                group_member_id=uuid.UUID(member["id"]),
                workspace_id=test_workspace.id,
                share_amount=Decimal("5.00"),
                share_type="exact",
            )
        )
    await session.commit()

    resp = await client.get(f"/api/groups/{group['id']}/summary", headers=auth_headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()

    assert Decimal(body["total_moved"]) == Decimal("300.00")
    assert [m["month"] for m in body["months"]] == ["2026-01", "2026-02", "2026-03"]
    assert all(Decimal(m["total"]) == Decimal("100.00") for m in body["months"])
    assert len(body["categories"]) == 1
    assert Decimal(body["categories"][0]["total"]) == Decimal("300.00")

    # The list it used to be derived from is still capped.
    resp = await client.get(f"/api/groups/{group['id']}/transactions", headers=auth_headers)
    assert len(resp.json()) == 20


async def test_summary_counts_debits_only(
    client, auth_headers, session, test_user, test_workspace, test_account, test_categories
):
    """Money coming back isn't spend: not in the total, the trend or the
    breakdown, so the headline matches the category bar (#2192)."""
    group, member = await _group_with_member(client, auth_headers)

    for amount, kind in ((Decimal("40.00"), "debit"), (Decimal("10.00"), "credit")):
        txn = Transaction(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            account_id=test_account.id,
            category_id=test_categories[0].id,
            description=kind,
            amount=amount,
            date=date(2026, 5, 4),
            type=kind,
            source="manual",
        )
        session.add(txn)
        session.add(
            TransactionSplit(
                id=uuid.uuid4(),
                transaction_id=txn.id,
                group_member_id=uuid.UUID(member["id"]),
                workspace_id=test_workspace.id,
                share_amount=amount / 2,
                share_type="exact",
            )
        )
    await session.commit()

    body = (await client.get(
        f"/api/groups/{group['id']}/summary", headers=auth_headers
    )).json()
    assert Decimal(body["total_moved"]) == Decimal("40.00")
    assert [Decimal(m["total"]) for m in body["months"]] == [Decimal("40.00")]
    assert Decimal(body["categories"][0]["total"]) == Decimal("40.00")


async def test_summary_is_in_the_group_currency_not_the_viewers(
    client, auth_headers, session, test_user, test_workspace, test_account, test_categories
):
    """A BRL group read by someone who displays NOK (#2192).

    Each row carries an ``amount_primary`` in NOK, as a sync stores it. The
    page labels the figures in BRL, so they must be BRL: a BRL row reads as
    its own amount, a USD row is converted to BRL at its date, and the BRL
    rent credited back to the group counts nowhere.
    """
    test_user.preferences = {**(test_user.preferences or {}), "currency_display": "NOK"}
    resp = await client.post(
        "/api/groups",
        headers=auth_headers,
        json={"name": "Obra", "kind": "social", "default_currency": "BRL"},
    )
    assert resp.status_code == 201, resp.text
    group = resp.json()
    member = (await client.post(
        f"/api/groups/{group['id']}/members", headers=auth_headers, json={"name": "Ana"}
    )).json()

    # The real dollar moves between March and April: each USD row must be
    # converted at the rate of its own date.
    for quote, rate, on in (
        ("BRL", "5.00", date(2026, 3, 1)),
        ("NOK", "10.00", date(2026, 3, 1)),
        ("BRL", "6.00", date(2026, 4, 1)),
        ("NOK", "10.00", date(2026, 4, 1)),
    ):
        session.add(FxRate(
            id=uuid.uuid4(), base_currency="USD", quote_currency=quote,
            rate=Decimal(rate), date=on, source="test",
        ))

    labour, materials = test_categories[0], test_categories[1]
    rows = (
        # amount, currency, amount_primary (NOK), type, category, date
        (Decimal("100.00"), "BRL", Decimal("200.00"), "debit", labour, date(2026, 3, 2)),
        (Decimal("10.00"), "USD", Decimal("100.00"), "debit", materials, date(2026, 3, 3)),
        (Decimal("50.00"), "BRL", Decimal("100.00"), "debit", materials, date(2026, 4, 6)),
        (Decimal("10.00"), "USD", Decimal("100.00"), "debit", materials, date(2026, 4, 7)),
        (Decimal("80.00"), "BRL", Decimal("160.00"), "credit", labour, date(2026, 4, 10)),
    )
    for amount, currency, primary, kind, category, on in rows:
        txn = Transaction(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            account_id=test_account.id,
            category_id=category.id,
            description=kind,
            amount=amount,
            currency=currency,
            amount_primary=primary,
            date=on,
            type=kind,
            source="sync",
        )
        session.add(txn)
        session.add(TransactionSplit(
            id=uuid.uuid4(),
            transaction_id=txn.id,
            group_member_id=uuid.UUID(member["id"]),
            workspace_id=test_workspace.id,
            share_amount=amount,
            share_type="exact",
        ))
    await session.commit()

    body = (await client.get(
        f"/api/groups/{group['id']}/summary", headers=auth_headers
    )).json()

    assert body["default_currency"] == "BRL"
    # March: 100.00 BRL and US$ 10.00 at 5 BRL per dollar. April: 50.00 BRL
    # and US$ 10.00 at 6 BRL per dollar. The credit counts nowhere.
    assert Decimal(body["total_moved"]) == Decimal("260.00")
    assert [(m["month"], Decimal(m["total"])) for m in body["months"]] == [
        ("2026-03", Decimal("150.00")),
        ("2026-04", Decimal("110.00")),
    ]
    by_category = {c["category_id"]: Decimal(c["total"]) for c in body["categories"]}
    assert by_category == {
        str(labour.id): Decimal("100.00"),
        str(materials.id): Decimal("160.00"),
    }
    assert sum(by_category.values()) == Decimal(body["total_moved"])


async def test_summary_rounds_each_converted_row_whatever_its_category(
    client, auth_headers, session, test_user, test_workspace, test_account, test_categories
):
    """Two US$ 0.01 debits in a EUR group at 0.60 euro per dollar.

    Each is EUR 0.01 on its own. Summing them before converting gave
    EUR 0.01 when they shared a category and EUR 0.02 when they didn't, so
    recategorizing a row moved the headline.
    """
    resp = await client.post(
        "/api/groups",
        headers=auth_headers,
        json={"name": "Trip", "kind": "social", "default_currency": "EUR"},
    )
    assert resp.status_code == 201, resp.text
    group = resp.json()
    member = (await client.post(
        f"/api/groups/{group['id']}/members", headers=auth_headers, json={"name": "Bea"}
    )).json()
    session.add(FxRate(
        id=uuid.uuid4(), base_currency="USD", quote_currency="EUR",
        rate=Decimal("0.60"), date=date(2026, 6, 1), source="test",
    ))
    for i in range(2):
        txn = Transaction(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            account_id=test_account.id,
            category_id=test_categories[0].id,
            description=f"Coffee {i}",
            amount=Decimal("0.01"),
            currency="USD",
            date=date(2026, 6, 2),
            type="debit",
            source="manual",
        )
        session.add(txn)
        session.add(TransactionSplit(
            id=uuid.uuid4(),
            transaction_id=txn.id,
            group_member_id=uuid.UUID(member["id"]),
            workspace_id=test_workspace.id,
            share_amount=Decimal("0.01"),
            share_type="exact",
        ))
    await session.commit()

    body = (await client.get(
        f"/api/groups/{group['id']}/summary", headers=auth_headers
    )).json()
    assert Decimal(body["total_moved"]) == Decimal("0.02")
    assert [Decimal(m["total"]) for m in body["months"]] == [Decimal("0.02")]
    assert [Decimal(c["total"]) for c in body["categories"]] == [Decimal("0.02")]


async def test_summary_empty_group(client, auth_headers, test_user):
    resp = await client.post(
        "/api/groups",
        headers=auth_headers,
        json={"name": "Empty", "kind": "social", "default_currency": "EUR"},
    )
    group = resp.json()
    body = (await client.get(
        f"/api/groups/{group['id']}/summary", headers=auth_headers
    )).json()
    assert Decimal(body["total_moved"]) == Decimal("0")
    assert body["months"] == []
    assert body["categories"] == []
    assert body["default_currency"] == "EUR"


async def test_summary_unknown_group_is_404(client, auth_headers, test_user):
    resp = await client.get(f"/api/groups/{uuid.uuid4()}/summary", headers=auth_headers)
    assert resp.status_code == 404
