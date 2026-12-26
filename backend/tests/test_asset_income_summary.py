"""The Income tab's figures: payouts by month, type and holding (#2457)."""

import uuid
from datetime import date
from decimal import Decimal

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import event, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.asset import Asset
from app.models.asset_group import AssetGroup
from app.models.asset_income import AssetIncome
from app.models.fx_rate import FxRate
from app.models.transaction import Transaction
from app.models.user import User
from app.models.workspace import Workspace

TODAY = date(2026, 12, 15)
URL = "/api/assets/incomes/summary"


@pytest.fixture(autouse=True)
def _today(monkeypatch):
    for module in ("asset_income_summary_service", "asset_income_service", "asset_service", "fx_rate_service"):
        monkeypatch.setattr(f"app.services.{module}.app_today", lambda: TODAY)


@pytest_asyncio.fixture
async def make_asset(session: AsyncSession, test_user: User, test_workspace: Workspace):
    # The figures are in the display currency of whoever looks.
    test_user.preferences = {**(test_user.preferences or {}), "currency_display": "BRL"}
    await session.commit()

    async def make(name: str, **extra) -> Asset:
        asset = Asset(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=extra.pop("workspace_id", test_workspace.id),
            name=name,
            type="stock",
            currency=extra.pop("currency", "BRL"),
            **extra,
        )
        session.add(asset)
        await session.commit()
        return asset

    return make


async def _pay(session: AsyncSession, asset: Asset, amount: str, day, **extra) -> AssetIncome:
    income = AssetIncome(
        workspace_id=asset.workspace_id,
        asset_id=asset.id,
        income_type=extra.pop("income_type", "dividend"),
        currency=extra.pop("currency", asset.currency),
        amount=Decimal(amount),
        tax_withheld=Decimal(extra.pop("tax", "0")),
        date=day,
        **extra,
    )
    session.add(income)
    await session.commit()
    return income


async def _credit(session: AsyncSession, asset: Asset, account, day: date, **extra) -> Transaction:
    tx = Transaction(
        id=uuid.uuid4(),
        user_id=asset.user_id,
        workspace_id=asset.workspace_id,
        account_id=account.id,
        description="DIVIDENDO ACME",
        amount=Decimal("85"),
        currency="BRL",
        date=day,
        type="credit",
        source="manual",
        **extra,
    )
    session.add(tx)
    await session.commit()
    return tx


async def _rate(session: AsyncSession, quote: str, rate: str, day: date) -> None:
    session.add(FxRate(base_currency="USD", quote_currency=quote, date=day, rate=Decimal(rate), source="test"))
    await session.commit()


async def _summary(client: AsyncClient, headers, **params) -> dict:
    resp = await client.get(URL, headers=headers, params=params)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _figures(row: dict) -> tuple[Decimal, Decimal, Decimal]:
    return Decimal(row["gross"]), Decimal(row["tax_withheld"]), Decimal(row["net"])


def _money(*values: str) -> tuple[Decimal, ...]:
    return tuple(Decimal(value) for value in values)


@pytest.mark.asyncio
async def test_income_by_month_type_and_holding(client, auth_headers, session, make_asset):
    acme = await make_asset("Acme", ticker="ACME3.SA", display_name="My Acme")
    beta = await make_asset("Beta")
    await _pay(session, acme, "100", date(2026, 9, 10), income_type="interest_on_equity", tax="15")
    await _pay(session, acme, "40", date(2026, 11, 3))
    await _pay(session, beta, "25.50", date(2026, 11, 20))

    body = await _summary(client, auth_headers)

    assert body["currency"] == "BRL"
    assert _figures(body) == _money("165.50", "15", "150.50")
    # October and December, with nothing, are listed too.
    assert [(m["month"], Decimal(m["net"])) for m in body["months"]] == [
        ("2026-09-01", Decimal("85")),
        ("2026-10-01", Decimal("0")),
        ("2026-11-01", Decimal("65.50")),
        ("2026-12-01", Decimal("0")),
    ]
    november = body["months"][2]
    assert {k: Decimal(v) for k, v in november["by_type"].items()} == {"dividend": Decimal("65.50")}
    assert {k: Decimal(v) for k, v in november["by_holding"].items()} == {
        str(acme.id): Decimal("40"),
        str(beta.id): Decimal("25.50"),
    }
    assert [(row["income_type"], _figures(row)) for row in body["by_type"]] == [
        ("interest_on_equity", _money("100", "15", "85")),
        ("dividend", _money("65.50", "0", "65.50")),
    ]
    assert [(row["asset_name"], _figures(row)) for row in body["by_holding"]] == [
        ("My Acme", _money("140", "15", "125")),
        ("Beta", _money("25.50", "0", "25.50")),
    ]


@pytest.mark.asyncio
async def test_each_holding_agrees_with_its_own_received_figures(client, auth_headers, session, make_asset):
    acme = await make_asset("Acme")
    await _pay(session, acme, "100", date(2026, 9, 10), tax="15")
    await _pay(session, acme, "500", date(2026, 9, 11), income_type="return_of_capital")
    await _pay(session, acme, "70", date(2026, 12, 16))
    await _pay(session, acme, "30", TODAY)

    [row] = (await _summary(client, auth_headers))["by_holding"]
    own = (await client.get(f"/api/assets/{acme.id}/incomes", headers=auth_headers)).json()

    assert Decimal(row["gross"]) == Decimal(own["received_gross"]) == Decimal("130")
    assert Decimal(row["net"]) == Decimal(own["received_net"]) == Decimal("115")


@pytest.mark.asyncio
async def test_a_linked_payout_falls_in_its_credits_month_not_its_ex_dates(
    client, auth_headers, session, make_asset, test_account
):
    acme = await make_asset("Acme")
    credit = await _credit(session, acme, test_account, date(2026, 11, 5))
    await _pay(
        session, acme, "100", None, tax="15", ex_date=date(2026, 9, 1),
        cash_transaction_id=credit.id, cash_amount=Decimal("85"),
    )

    [november, _december] = (await _summary(client, auth_headers))["months"]
    assert november["month"] == "2026-11-01"
    assert Decimal(november["net"]) == Decimal("85")

    # The date is read through the credit, for the period's start as well.
    assert (await _summary(client, auth_headers, start_date="2026-11-06"))["months"] == []


@pytest.mark.parametrize(
    "change", [{"status": "pending"}, {"date": date(2026, 12, 16)}, {"is_ignored": True}], ids=["pending", "future", "ignored"]
)
@pytest.mark.asyncio
async def test_money_not_in_yet_is_left_out(client, auth_headers, session, make_asset, test_account, change):
    acme = await make_asset("Acme")
    credit = await _credit(session, acme, test_account, date(2026, 11, 5))
    await _pay(session, acme, "85", None, cash_transaction_id=credit.id, cash_amount=Decimal("85"))
    assert Decimal((await _summary(client, auth_headers))["net"]) == Decimal("85")

    await session.execute(update(Transaction).where(Transaction.id == credit.id).values(**change))
    await session.commit()

    body = await _summary(client, auth_headers)
    assert Decimal(body["net"]) == 0
    assert body["months"] == body["by_type"] == body["by_holding"] == []


@pytest.mark.asyncio
async def test_a_period_lists_its_months_from_the_start(client, auth_headers, session, make_asset):
    acme = await make_asset("Acme")
    await _pay(session, acme, "10", date(2026, 9, 30))
    await _pay(session, acme, "20", date(2026, 12, 1))

    body = await _summary(client, auth_headers, start_date="2026-10-01")

    assert [(m["month"], Decimal(m["net"])) for m in body["months"]] == [
        ("2026-10-01", Decimal("0")),
        ("2026-11-01", Decimal("0")),
        ("2026-12-01", Decimal("20")),
    ]
    assert Decimal(body["net"]) == Decimal("20")


@pytest.mark.asyncio
async def test_a_mistyped_year_lists_only_the_months_with_income(client, auth_headers, session, make_asset):
    acme = await make_asset("Acme")
    await _pay(session, acme, "20", date(2026, 11, 3))
    await _pay(session, acme, "10", date(202, 11, 3))

    # A start date far in the past is the same long list.
    for params in ({}, {"start_date": "0001-01-01"}):
        body = await _summary(client, auth_headers, **params)
        assert [(m["month"], Decimal(m["net"])) for m in body["months"]] == [
            ("0202-11-01", Decimal("10")),
            ("2026-11-01", Decimal("20")),
        ]
        assert Decimal(body["net"]) == Decimal("30")


@pytest.mark.asyncio
async def test_fifty_years_still_list_every_month(client, auth_headers, session, make_asset):
    acme = await make_asset("Acme")
    await _pay(session, acme, "10", date(1977, 1, 3))
    assert len((await _summary(client, auth_headers))["months"]) == 600

    await _pay(session, acme, "10", date(1976, 12, 3))
    assert len((await _summary(client, auth_headers))["months"]) == 2


@pytest.mark.asyncio
async def test_each_payout_converts_at_its_payment_date(client, auth_headers, session, make_asset):
    usco = await make_asset("Usco", currency="USD")
    acme = await make_asset("Acme")
    await _rate(session, "BRL", "5", date(2026, 10, 10))
    await _rate(session, "BRL", "6", date(2026, 11, 10))
    await _pay(session, usco, "10", date(2026, 10, 10), tax="3")
    await _pay(session, usco, "10.01", date(2026, 11, 10), tax="3.33")
    await _pay(session, acme, "1", date(2026, 11, 10))

    body = await _summary(client, auth_headers)

    row = body["by_holding"][0]
    assert _figures(row) == _money("110.06", "34.98", "75.08")
    assert row["recorded"] == [{"currency": "USD", "gross": "20.01", "net": "13.68"}]
    total = _figures(body)
    for rows in (body["months"], body["by_type"], body["by_holding"]):
        assert tuple(sum(column) for column in zip(*map(_figures, rows))) == total


@pytest.mark.asyncio
async def test_income_with_no_rate_is_left_out_and_named(client, auth_headers, session, make_asset):
    euco = await make_asset("Euco", currency="EUR")
    acme = await make_asset("Acme")
    await _pay(session, euco, "10", date(2026, 11, 10))
    await _pay(session, acme, "1", date(2026, 11, 10))

    body = await _summary(client, auth_headers)

    assert body["unconverted_currencies"] == ["EUR"]
    assert Decimal(body["net"]) == Decimal("1")
    assert [row["asset_name"] for row in body["by_holding"]] == ["Acme"]


@pytest.mark.asyncio
async def test_sold_holdings_count_and_archived_ones_only_when_sold(client, auth_headers, session, make_asset):
    sold = await make_asset("Sold", sell_date=date(2026, 11, 1))
    archived_sold = await make_asset("Archived and sold", sell_date=date(2026, 11, 1), is_archived=True)
    archived = await make_asset("Archived", is_archived=True)
    for asset, amount in ((sold, "3"), (archived_sold, "2"), (archived, "1")):
        await _pay(session, asset, amount, date(2026, 10, 1))

    rows = (await _summary(client, auth_headers))["by_holding"]

    assert [(row["asset_name"], row["is_sold"]) for row in rows] == [("Sold", True), ("Archived and sold", True)]


@pytest.mark.asyncio
async def test_a_collection_reads_only_its_wallets(
    client, auth_headers, session, make_asset, test_user, test_workspace
):
    wallet = AssetGroup(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Stocks")
    session.add(wallet)
    await session.commit()
    inside = await make_asset("Inside", group_id=wallet.id)
    outside = await make_asset("Outside")
    await _pay(session, inside, "10", date(2026, 11, 10))
    await _pay(session, outside, "20", date(2026, 11, 10))

    body = await _summary(client, auth_headers, asset_group_ids=str(wallet.id))

    assert [row["asset_name"] for row in body["by_holding"]] == ["Inside"]
    assert Decimal(body["net"]) == Decimal("10")


@pytest.mark.asyncio
async def test_income_of_another_workspace_is_not_read(client, auth_headers, session, make_asset, test_user):
    other = Workspace(id=uuid.uuid4(), name="Other", kind="personal", created_by_user_id=test_user.id)
    session.add(other)
    await session.commit()
    theirs = await make_asset("Theirs", workspace_id=other.id)
    await _pay(session, theirs, "10", date(2026, 11, 10))

    assert (await _summary(client, auth_headers))["by_holding"] == []


@pytest.mark.asyncio
async def test_the_number_of_queries_does_not_grow_with_the_holdings(client, auth_headers, session, make_asset):
    await _rate(session, "BRL", "5", date(2026, 10, 10))

    async def queries() -> int:
        seen: list[str] = []

        def record(conn, cursor, statement, *args):
            seen.append(statement)

        engine = session.get_bind()
        event.listen(engine, "before_cursor_execute", record)
        try:
            await _summary(client, auth_headers)
        finally:
            event.remove(engine, "before_cursor_execute", record)
        return len(seen)

    await _pay(session, await make_asset("First", currency="USD"), "10", date(2026, 10, 10))
    await queries()
    one = await queries()
    for index in range(5):
        asset = await make_asset(f"Holding {index}", currency="USD")
        await _pay(session, asset, "10", date(2026, 11, 1 + index))
    await queries()

    assert await queries() == one


@pytest.mark.asyncio
async def test_income_recorded_before_the_holding_changed_currency_is_converted(
    client, auth_headers, session, make_asset
):
    """The holding's own total leaves it out: it adds up one currency only."""
    acme = await make_asset("Acme", currency="USD")
    await _pay(session, acme, "10", date(2026, 11, 10), currency="BRL")

    [row] = (await _summary(client, auth_headers))["by_holding"]

    assert Decimal(row["net"]) == Decimal("10")
    assert row["recorded"] == [{"currency": "BRL", "gross": "10.00", "net": "10.00"}]
