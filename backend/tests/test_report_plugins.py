"""Report plugins: a query and a chart in the manifest, added up and drawn by Securo (ADR 0028)."""
from __future__ import annotations

import copy
import json
import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.models.account import Account
from app.models.category import Category
from app.models.transaction import Transaction
from app.plugins.manifest import parse_manifest
from tests.test_data_plugins import MANIFEST, PLUGIN, V1, catalog  # noqa: F401  (fixture)

PET_SPENDING: dict[str, Any] = {
    "key": "pet-spending",
    "name": {"en": "Pet spending", "pt-BR": "Gastos com bichos"},
    "description": {"en": "What the pets cost, month by month."},
    "measure": "expenses",
    "group_by": "month",
    "categories": ["pets"],
    "chart": "bar",
}
BY_CATEGORY: dict[str, Any] = {
    "key": "by-category",
    "name": {"en": "Spending by category"},
    "group_by": "category",
    "chart": "pie",
    "limit": 3,
}


def _manifest(*reports: dict[str, Any]) -> dict[str, Any]:
    manifest: dict[str, Any] = copy.deepcopy(MANIFEST)
    reports_ = [copy.deepcopy(r) for r in (reports or (PET_SPENDING, BY_CATEGORY))]
    manifest["contributes"] = {**manifest["contributes"], "reports": reports_}
    return manifest


# --- The manifest ----------------------------------------------------------------


def test_a_plugin_can_declare_reports():
    reports = parse_manifest(_manifest()).contributes.reports
    assert [(r.key, r.measure, r.group_by, r.chart) for r in reports] == [
        ("pet-spending", "expenses", "month", "bar"),
        ("by-category", "expenses", "category", "pie"),
    ]


def test_a_report_only_plugin_is_valid():
    manifest = copy.deepcopy(MANIFEST)
    manifest["contributes"] = {"reports": [dict(PET_SPENDING, categories=[])]}
    assert parse_manifest(manifest).contributes.reports[0].categories == []


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda r: r.update(chart="line", group_by="category"), "needs group_by month"),
        (lambda r: r.update(chart="pie", group_by="month"), "pie"),
        (lambda r: r.update(chart="pie", group_by="payee", measure="net"), "pie"),
        (lambda r: r.update(categories=["nope"]), "unknown category"),
        (lambda r: r.update(categories=["pets", "pets"]), "unique"),
        (lambda r: r.update(group_by="tag"), "group_by"),
        (lambda r: r.update(query="SELECT 1"), "Extra inputs"),
        (lambda r: r.update(limit=50), "limit"),
    ],
    ids=["line-not-by-month", "pie-by-month", "pie-net", "unknown-category", "duplicate-category",
         "unknown-group", "no-raw-query", "limit"],
)
def test_reports_that_break_the_rules_are_refused(change, message):
    report = copy.deepcopy(PET_SPENDING)
    change(report)
    with pytest.raises(ValidationError, match=message):
        parse_manifest(_manifest(report))


def test_report_keys_are_unique():
    with pytest.raises(ValidationError, match="reports: keys must be unique"):
        parse_manifest(_manifest(PET_SPENDING, dict(BY_CATEGORY, key="pet-spending")))


def test_a_default_category_can_be_named():
    report = dict(PET_SPENDING, categories=["groceries"])
    assert parse_manifest(_manifest(report)).contributes.reports[0].categories == ["groceries"]


# --- Installing and reading it ----------------------------------------------------


async def _apply(client: AsyncClient, headers: dict, action: str = "install") -> None:
    plan = (await client.get(f"/api/plugins/{PLUGIN}/plan", params={"action": action}, headers=headers)).json()
    body = {"action": action, "commit": plan["commit"], "token": plan["token"]}
    resp = await client.post(f"/api/plugins/{PLUGIN}/apply", json=body, headers=headers)
    assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
async def test_installed_plugins_list_their_reports(client: AsyncClient, auth_headers: dict, catalog):  # noqa: F811
    catalog.manifests[V1] = _manifest()
    entries = (await client.get("/api/plugins/catalog", headers=auth_headers)).json()
    assert entries[0]["supported"] is True and entries[0]["contributes"]["reports"] == 2
    detail = (await client.get(f"/api/plugins/{PLUGIN}", headers=auth_headers)).json()
    assert [r["key"] for r in detail["contents"]["reports"]] == ["pet-spending", "by-category"]

    await _apply(client, auth_headers)
    catalog.down = True  # the library reads what was installed, never the catalog
    (installed,) = (await client.get("/api/plugins", headers=auth_headers)).json()
    assert installed["reports"][0] == {
        "key": "pet-spending",
        "name": {"en": "Pet spending", "pt-BR": "Gastos com bichos"},
        "description": {"en": "What the pets cost, month by month."},
        "code": False,
        "inputs": [],
        "measure": "expenses",
        "group_by": "month",
        "chart": "bar",
    }


# --- Running it -------------------------------------------------------------------


async def _ledger(session: AsyncSession, user, workspace) -> dict[str, Any]:
    """A workspace with the plugin's pets category and a few months of spending."""
    account = Account(
        id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, name="Checking", type="checking",
        balance=Decimal("0"), currency="BRL",
    )
    other_account = Account(
        id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, name="Card", type="credit_card",
        balance=Decimal("0"), currency="BRL",
    )
    session.add_all([account, other_account])
    await session.flush()
    pets = (await session.scalars(
        select(Category).where(Category.workspace_id == workspace.id, Category.source == PLUGIN,
                               Category.source_key == "pets")
    )).one()
    today = app_today()
    this_month = today.replace(day=1)
    last_month = (this_month - timedelta(days=1)).replace(day=1)
    others = [
        Category(id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, name=name, icon="tag", color="#123456")
        for name in ("Rent", "Food", "Fun", "Books")
    ]
    session.add_all(others)
    await session.flush()

    def tx(amount: str, day: date, category: Category | None, *, kind: str = "debit", acct: Account = account,
           status: str = "posted", payee: str | None = None) -> Transaction:
        return Transaction(
            id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, account_id=acct.id,
            category_id=category.id if category else None, description="x", amount=Decimal(amount), date=day,
            type=kind, source="manual", currency="BRL", status=status, payee=payee,
            amount_primary=Decimal(amount), created_at=datetime.now(timezone.utc),
        )

    session.add_all([
        tx("100.00", last_month, pets, payee="Pet Shop"),
        tx("40.00", this_month, pets, payee="Pet Shop"),
        tx("60.00", this_month, pets, acct=other_account, payee="Vet"),
        tx("999.00", this_month, pets, status="pending"),  # not settled: never counted
        tx("1500.00", this_month, others[0]),
        tx("300.00", this_month, others[1]),
        tx("50.00", this_month, others[2]),
        tx("20.00", this_month, others[3]),
        tx("5000.00", this_month, None, kind="credit"),  # income
        tx("25.00", today + timedelta(days=40), pets),  # the future isn't in a report yet
    ])
    await session.commit()
    return {"account": account, "card": other_account, "this_month": this_month, "last_month": last_month,
            "today": today}


async def _report(client, headers, key, start, end, **params):
    return await client.get(
        f"/api/reports/plugins/{PLUGIN}/{key}",
        params={"start_date": start.isoformat(), "end_date": end.isoformat(), **params},
        headers=headers,
    )


@pytest.fixture
async def installed(client: AsyncClient, auth_headers: dict, catalog, session, test_user, test_workspace):  # noqa: F811
    catalog.manifests[V1] = _manifest(
        PET_SPENDING,
        BY_CATEGORY,
        {"key": "net", "name": {"en": "Net by month"}, "measure": "net", "group_by": "month", "chart": "line"},
        {"key": "payees", "name": {"en": "Pets by payee"}, "group_by": "payee", "categories": ["pets"],
         "chart": "table"},
        {"key": "accounts", "name": {"en": "By account"}, "group_by": "account", "categories": ["pets"]},
        {"key": "groups", "name": {"en": "By group"}, "group_by": "category_group"},
    )
    await _apply(client, auth_headers)
    return await _ledger(session, test_user, test_workspace)


@pytest.mark.asyncio
async def test_a_report_by_month_adds_up_its_categories_with_every_month_listed(
    client: AsyncClient, auth_headers: dict, installed
):
    resp = await _report(client, auth_headers, "pet-spending", installed["last_month"], installed["today"])
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["chart"], body["group_by"], body["measure"]) == ("bar", "month", "expenses")
    assert [(r["key"], r["value"]) for r in body["rows"]] == [
        (installed["last_month"].strftime("%Y-%m"), 100.0),
        (installed["this_month"].strftime("%Y-%m"), 100.0),
    ]
    assert body["total"] == 200.0


@pytest.mark.asyncio
async def test_a_report_by_category_keeps_the_largest_and_adds_up_the_rest(
    client: AsyncClient, auth_headers: dict, installed
):
    body = (await _report(client, auth_headers, "by-category", installed["this_month"], installed["today"])).json()
    assert [(r["label"], r["value"]) for r in body["rows"]] == [("Rent", 1500.0), ("Food", 300.0), (None, 170.0)]
    assert body["rows"][-1]["key"] == "other" and body["rows"][0]["color"] == "#123456"
    assert body["total"] == 1970.0


@pytest.mark.asyncio
async def test_net_reports_subtract_spending_from_income(client: AsyncClient, auth_headers: dict, installed):
    body = (await _report(client, auth_headers, "net", installed["this_month"], installed["today"])).json()
    assert body["rows"][-1]["value"] == 5000.0 - 1970.0


@pytest.mark.asyncio
async def test_reports_split_by_payee_and_by_account(client: AsyncClient, auth_headers: dict, installed):
    body = (await _report(client, auth_headers, "payees", installed["last_month"], installed["today"])).json()
    assert [(r["label"], r["value"]) for r in body["rows"]] == [("Pet Shop", 140.0), ("Vet", 60.0)]
    body = (await _report(client, auth_headers, "accounts", installed["last_month"], installed["today"])).json()
    assert [(r["label"], r["value"]) for r in body["rows"]] == [("Checking", 140.0), ("Card", 60.0)]


@pytest.mark.asyncio
async def test_a_report_reads_only_the_accounts_picked(client: AsyncClient, auth_headers: dict, installed):
    resp = await _report(client, auth_headers, "payees", installed["last_month"], installed["today"],
                         account_ids=[str(installed["card"].id)])
    assert [(r["label"], r["value"]) for r in resp.json()["rows"]] == [("Vet", 60.0)]


async def _split_expenses(session: AsyncSession, user, workspace, ledger) -> dict[str, Any]:
    """Two of the ledger's expenses paid for a group: one in BRL, one in USD.

    A 200 BRL charge where a friend owes 80, and a 100 USD charge stamped at
    5.50 where the friend owes 40 USD. The viewer's share is 120 and 330.
    """
    from app.models.group import Group, GroupMember
    from app.models.transaction_split import TransactionSplit

    group = Group(id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, name="Trip")
    session.add(group)
    await session.flush()
    me = GroupMember(id=uuid.uuid4(), group_id=group.id, workspace_id=workspace.id, name="Me", is_self=True)
    friend = GroupMember(id=uuid.uuid4(), group_id=group.id, workspace_id=workspace.id, name="Friend")
    session.add_all([me, friend])
    await session.flush()
    pets = (await session.scalars(
        select(Category).where(Category.workspace_id == workspace.id, Category.source == PLUGIN,
                               Category.source_key == "pets")
    )).one()
    brl = Transaction(
        id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, account_id=ledger["account"].id,
        category_id=pets.id, description="Aluguel de carro", amount=Decimal("200.00"),
        amount_primary=Decimal("200.00"), date=ledger["this_month"], type="debit", source="manual",
        currency="BRL", status="posted", created_at=datetime.now(timezone.utc),
    )
    usd = Transaction(
        id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, account_id=ledger["card"].id,
        category_id=pets.id, description="Hostel", amount=Decimal("100.00"), amount_primary=Decimal("550.00"),
        date=ledger["this_month"], type="debit", source="manual", currency="USD", status="posted",
        created_at=datetime.now(timezone.utc),
    )
    session.add_all([brl, usd])
    await session.flush()
    session.add_all([
        TransactionSplit(id=uuid.uuid4(), transaction_id=brl.id, workspace_id=workspace.id,
                         group_member_id=me.id, share_amount=Decimal("120.00")),
        TransactionSplit(id=uuid.uuid4(), transaction_id=brl.id, workspace_id=workspace.id,
                         group_member_id=friend.id, share_amount=Decimal("80.00")),
        TransactionSplit(id=uuid.uuid4(), transaction_id=usd.id, workspace_id=workspace.id,
                         group_member_id=me.id, share_amount=Decimal("60.00")),
        TransactionSplit(id=uuid.uuid4(), transaction_id=usd.id, workspace_id=workspace.id,
                         group_member_id=friend.id, share_amount=Decimal("40.00")),
    ])
    await session.commit()
    return {"brl": brl, "usd": usd, "pets": pets}


@pytest.mark.asyncio
async def test_a_split_expense_counts_only_the_viewers_share(
    client: AsyncClient, auth_headers: dict, installed, session, test_user, test_workspace
):
    """The share-only model, as on the dashboard and the native reports (#305).

    The two split rows count 120 and 330 (the USD row at the rate stored on
    it), not 200 and 550, in every grouping the report offers.
    """
    splits = await _split_expenses(session, test_user, test_workspace, installed)
    start, end = installed["this_month"], installed["today"]

    body = (await _report(client, auth_headers, "by-category", start, end)).json()
    pets_row = next(r for r in body["rows"] if r["key"] == str(splits["pets"].id))
    assert pets_row["value"] == 550.0
    assert body["total"] == 2420.0

    body = (await _report(client, auth_headers, "pet-spending", start, end)).json()
    assert [(r["key"], r["value"]) for r in body["rows"]] == [(start.strftime("%Y-%m"), 550.0)]

    body = (await _report(client, auth_headers, "groups", start, end)).json()
    assert body["total"] == 2420.0

    body = (await _report(client, auth_headers, "payees", start, end)).json()
    assert [(r["label"], r["value"]) for r in body["rows"]] == [(None, 450.0), ("Vet", 60.0), ("Pet Shop", 40.0)]
    assert body["total"] == 550.0

    body = (await _report(client, auth_headers, "accounts", start, end)).json()
    assert [(r["label"], r["value"]) for r in body["rows"]] == [("Card", 390.0), ("Checking", 160.0)]

    body = (await _report(client, auth_headers, "net", start, end)).json()
    assert sum(r["value"] for r in body["rows"]) == 5000.0 - 2420.0

    # The native report over the same period adds up to the same expense total.
    native = (await client.get(
        "/api/reports/income-expenses",
        params={"start_date": start.isoformat(), "end_date": end.isoformat(), "interval": "monthly"},
        headers=auth_headers,
    )).json()
    expenses = next(b for b in native["summary"]["breakdowns"] if b["key"] == "expenses")
    assert expenses["value"] == 2420.0


@pytest.mark.asyncio
async def test_the_transactions_input_gives_the_viewers_share(
    installed, session, test_user, test_workspace
):
    """A code report gets the viewer's part of each row, so it can add up
    what the native figures count (ADR 0028)."""
    from app.services import plugin_report_service
    from app.services._query_filters import reporting_date_col
    from app.services.admin_service import get_credit_card_accounting_mode

    splits = await _split_expenses(session, test_user, test_workspace, installed)
    report_date = reporting_date_col(await get_credit_card_accounting_mode(session))
    data = await plugin_report_service._transactions_input(
        session, test_workspace.id, test_user.id, "BRL",
        installed["this_month"], installed["today"], None, report_date,
    )
    rows = {r["id"]: r for r in data["rows"]}
    brl, usd = rows[str(splits["brl"].id)], rows[str(splits["usd"].id)]
    assert (brl["amount"], brl["my_share_amount"], brl["my_share_amount_primary"]) == (
        "200.00", "120.00", "120.00"
    )
    assert (usd["amount"], usd["amount_primary"], usd["my_share_amount"], usd["my_share_amount_primary"]) == (
        "100.00", "550.00", "60.00", "330.00"
    )
    rent = next(r for r in data["rows"] if r["amount"] == "1500.00" and r["type"] == "debit")
    assert (rent["my_share_amount"], rent["my_share_amount_primary"]) == ("1500.00", "1500.00")


async def _group(session, test_user, test_workspace, *, viewer_is_a_member: bool):
    """A group of the viewer's, with two members."""
    from app.models.group import Group, GroupMember

    group = Group(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Flat")
    session.add(group)
    await session.flush()
    members = [
        GroupMember(
            id=uuid.uuid4(), group_id=group.id, workspace_id=test_workspace.id, name=name,
            is_self=viewer_is_a_member and name == "Me",
        )
        for name in ("Me", "Friend")
    ]
    session.add_all(members)
    await session.flush()
    return group, members[0], members[1]


async def _wallet(session, test_user, test_workspace, currency: str = "BRL"):
    account = Account(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Wallet", type="checking",
        balance=Decimal("0"), currency=currency,
    )
    session.add(account)
    await session.flush()
    return account


def _row(test_user, test_workspace, account, kind: str, amount: str, *, amount_primary: str | None = None):
    return Transaction(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, account_id=account.id,
        description=kind, amount=Decimal(amount),
        amount_primary=None if amount_primary is None else Decimal(amount_primary),
        date=app_today(), type=kind, source="manual", currency=account.currency, status="posted",
        created_at=datetime.now(timezone.utc),
    )


@pytest.mark.asyncio
async def test_a_group_that_nets_to_zero_gross_keeps_the_viewers_share(session, test_user, test_workspace):
    """A 100 credit beside a 100 split debit nets to zero gross, but the
    viewer's own part of it is still 40: the friend's share comes off."""
    from app.models.transaction_split import TransactionSplit
    from app.services import plugin_report_service

    account = await _wallet(session, test_user, test_workspace)
    _, me, friend = await _group(session, test_user, test_workspace, viewer_is_a_member=True)
    credit = _row(test_user, test_workspace, account, "credit", "100.00", amount_primary="100.00")
    debit = _row(test_user, test_workspace, account, "debit", "100.00", amount_primary="100.00")
    session.add_all([credit, debit])
    await session.flush()
    session.add_all([
        TransactionSplit(id=uuid.uuid4(), transaction_id=debit.id, workspace_id=test_workspace.id,
                         group_member_id=me.id, share_amount=Decimal("60.00")),
        TransactionSplit(id=uuid.uuid4(), transaction_id=debit.id, workspace_id=test_workspace.id,
                         group_member_id=friend.id, share_amount=Decimal("40.00")),
    ])
    await session.commit()

    manifest = parse_manifest(_manifest({
        "key": "net-accounts", "name": {"en": "Net by account"}, "measure": "net",
        "group_by": "account", "chart": "table",
    }))
    result = await plugin_report_service.run_report(
        session, test_workspace.id, test_user.id, manifest, manifest.contributes.reports[0],
        app_today(), app_today(), [account.id],
    )
    assert [(r.label, float(r.value)) for r in result.rows] == [("Wallet", 40.0)]


@pytest.mark.asyncio
async def test_a_group_without_a_viewer_member_entry_counts_the_same_in_both_reports(
    session, test_user, test_workspace
):
    """The viewer paid for two members they don't represent: the query report
    takes every share off, and the code-report input says the same."""
    from app.models.transaction_split import TransactionSplit
    from app.services import plugin_report_service
    from app.services._query_filters import reporting_date_col
    from app.services.admin_service import get_credit_card_accounting_mode

    account = await _wallet(session, test_user, test_workspace)
    _, me, friend = await _group(session, test_user, test_workspace, viewer_is_a_member=False)
    debit = _row(test_user, test_workspace, account, "debit", "100.00", amount_primary="100.00")
    session.add(debit)
    await session.flush()
    session.add_all([
        TransactionSplit(id=uuid.uuid4(), transaction_id=debit.id, workspace_id=test_workspace.id,
                         group_member_id=me.id, share_amount=Decimal("60.00")),
        TransactionSplit(id=uuid.uuid4(), transaction_id=debit.id, workspace_id=test_workspace.id,
                         group_member_id=friend.id, share_amount=Decimal("40.00")),
    ])
    await session.commit()

    manifest = parse_manifest(_manifest({
        "key": "by-account", "name": {"en": "By account"}, "group_by": "account", "chart": "table",
    }))
    result = await plugin_report_service.run_report(
        session, test_workspace.id, test_user.id, manifest, manifest.contributes.reports[0],
        app_today(), app_today(), [account.id],
    )
    assert (result.rows, float(result.total)) == ([], 0.0)

    report_date = reporting_date_col(await get_credit_card_accounting_mode(session))
    data = await plugin_report_service._transactions_input(
        session, test_workspace.id, test_user.id, "BRL", app_today(), app_today(), [account.id], report_date,
    )
    (row,) = data["rows"]
    assert (row["amount"], row["my_share_amount"], row["my_share_amount_primary"]) == (
        "100.00", "0.00", "0.00"
    )


@pytest.mark.asyncio
async def test_a_split_row_without_a_stored_conversion_agrees_with_the_native_report(
    client: AsyncClient, auth_headers: dict, session, test_user, test_workspace
):
    """A USD row stored without `amount_primary` counts its raw amount in
    both reports, so they keep the same figure (ADR 0028)."""
    from app.models.fx_rate import FxRate
    from app.models.transaction_split import TransactionSplit

    session.add(FxRate(base_currency="USD", quote_currency="BRL", date=app_today(),
                       rate=Decimal("5.50"), source="test"))
    account = await _wallet(session, test_user, test_workspace, currency="USD")
    _, me, friend = await _group(session, test_user, test_workspace, viewer_is_a_member=True)
    debit = _row(test_user, test_workspace, account, "debit", "100.00")
    session.add(debit)
    await session.flush()
    session.add_all([
        TransactionSplit(id=uuid.uuid4(), transaction_id=debit.id, workspace_id=test_workspace.id,
                         group_member_id=me.id, share_amount=Decimal("60.00")),
        TransactionSplit(id=uuid.uuid4(), transaction_id=debit.id, workspace_id=test_workspace.id,
                         group_member_id=friend.id, share_amount=Decimal("40.00")),
    ])
    await session.commit()

    today = app_today()
    native = (await client.get(
        "/api/reports/income-expenses",
        params={"start_date": today.isoformat(), "end_date": today.isoformat(), "interval": "monthly"},
        headers=auth_headers,
    )).json()
    expenses = next(b for b in native["summary"]["breakdowns"] if b["key"] == "expenses")

    from app.services import plugin_report_service

    manifest = parse_manifest(_manifest({
        "key": "by-account", "name": {"en": "By account"}, "group_by": "account", "chart": "table",
    }))
    result = await plugin_report_service.run_report(
        session, test_workspace.id, test_user.id, manifest, manifest.contributes.reports[0],
        today, today, None,
    )
    assert float(result.total) == expenses["value"]


@pytest.mark.asyncio
async def test_a_viewer_can_read_a_report(client: AsyncClient, viewer_auth_headers: dict, installed):
    resp = await _report(client, viewer_auth_headers, "pet-spending", installed["this_month"], installed["today"])
    assert resp.status_code == 200 and resp.json()["total"] == 100.0


@pytest.mark.asyncio
async def test_a_report_the_workspace_doesnt_have_is_not_found(
    client: AsyncClient, auth_headers: dict, installed, monkeypatch
):
    today = installed["today"]
    assert (await _report(client, auth_headers, "nope", today, today)).status_code == 404
    resp = await client.get(f"/api/reports/plugins/other/plugin/pet-spending?start_date={today}&end_date={today}",
                            headers=auth_headers)
    assert resp.status_code == 404
    monkeypatch.setenv("PLUGINS_ENABLED", "false")
    assert (await _report(client, auth_headers, "pet-spending", today, today)).status_code == 404


@pytest.mark.asyncio
async def test_a_period_that_runs_backwards_or_too_long_is_refused(client: AsyncClient, auth_headers: dict, installed):
    today = installed["today"]
    assert (await _report(client, auth_headers, "pet-spending", today, today - timedelta(days=1))).status_code == 422
    assert (await _report(client, auth_headers, "pet-spending", today - timedelta(days=800), today)).status_code == 422


@pytest.mark.asyncio
async def test_a_two_year_window_at_the_end_of_a_31_day_month_is_read(
    client: AsyncClient, auth_headers: dict, installed
):
    # The plugin tabs trim their 2Y preset, which spans 760 days on this date,
    # to the 731 days the API reads (frontend/src/lib/report-period.ts); one
    # day more is still refused.
    end = date(2027, 3, 31)
    assert (await _report(client, auth_headers, "pet-spending", end - timedelta(days=731), end)).status_code == 200
    assert (await _report(client, auth_headers, "pet-spending", end - timedelta(days=732), end)).status_code == 422


@pytest.mark.asyncio
async def test_removing_the_plugin_takes_its_reports(client: AsyncClient, auth_headers: dict, installed):
    await _apply(client, auth_headers, "remove")
    today = installed["today"]
    assert (await _report(client, auth_headers, "pet-spending", today, today)).status_code == 404


# --- Code reports ----------------------------------------------------------------

from app.plugins.report_view import (  # noqa: E402
    MAX_BLOCKS,
    MAX_POINTS,
    MAX_SERIES,
    MAX_TOTAL_POINTS,
    ChartBlock,
    InvalidView,
    parse_view,
)
from tests import test_code_plugins as code_plugins  # noqa: E402

code_catalog = code_plugins.catalog
plugin_runner = code_plugins.plugin_runner
CODE_PLUGIN = code_plugins.PLUGIN

REPORT_SOURCE = '''
import json
from collections import defaultdict
from decimal import Decimal


class Plugin:
    def report(self, params, context):
        data = params["data"]
        if params["report"] == "broken":
            raise RuntimeError("the numbers don't add up")
        if params["report"] == "bad-view":
            return {"blocks": [{"type": "html", "html": "<script>x</script>"}]}
        if params["report"] == "huge-view":
            chart = {"type": "chart", "chart": "line", "x": list(range(1000)),
                     "series": [{"name": f"series {i}", "values": [1] * 1000} for i in range(12)]}
            return {"blocks": [chart for _ in range(22)]}
        names = {c["id"]: c["name"] for c in data.get("categories", [])}
        totals = defaultdict(Decimal)
        for tx in data["transactions"]["rows"]:
            if tx["type"] == "debit" and tx["status"] == "posted":
                totals[names.get(tx["category_id"], "None")] += Decimal(tx["amount"])
        top = sorted(totals.items(), key=lambda kv: -kv[1])
        return {
            "blocks": [
                {"type": "kpi", "label": "Spent", "value": float(sum(totals.values()))},
                {"type": "chart", "chart": "horizontal_bar", "x": [k for k, _ in top],
                 "series": [{"name": "Spent", "values": [float(v) for _, v in top]}]},
                {"type": "text", "text": json.dumps({
                    "accounts": len(data.get("accounts", [])), "period": [params["start_date"], params["end_date"]],
                    "currency": params["currency"], "workspace": context.securo["workspace_id"],
                })},
            ]
        }

plugin = Plugin()
'''


def _code_manifest(**report: Any) -> dict[str, Any]:
    manifest: dict[str, Any] = copy.deepcopy(code_plugins.MANIFEST)
    manifest["api_scopes"] = [
        {"scope": "transactions:read", "purpose": "Reads your spending for its reports"},
        {"scope": "accounts:read", "purpose": "Reads your accounts for its reports"},
        {"scope": "categories:read", "purpose": "Names your categories in its reports"},
    ]
    base = {"key": "insights", "name": {"en": "Insights"}, "code": True,
            "inputs": ["transactions", "accounts", "categories"]}
    reports = [dict(base, **report)] + [
        dict(base, key=k, inputs=[]) for k in ("broken", "bad-view", "huge-view")
    ]
    manifest["contributes"] = {"reports": reports}
    return manifest


def test_a_code_report_reads_only_what_its_scopes_grant():
    parse_manifest(_code_manifest())
    manifest = _code_manifest()
    manifest["api_scopes"] = [{"scope": "transactions:read", "purpose": "x"}]
    with pytest.raises(ValidationError, match="input accounts needs accounts:read"):
        parse_manifest(manifest)
    manifest["api_scopes"] = [
        {"scope": s, "purpose": "x"} for s in ("transactions:write", "accounts:write", "categories:write")
    ]
    parse_manifest(manifest)  # write includes read

    goals_manifest = _code_manifest(inputs=["goals"])
    with pytest.raises(ValidationError, match="input goals needs goals:read"):
        parse_manifest(goals_manifest)
    goals_manifest["api_scopes"] = [{"scope": "goals:read", "purpose": "Reads your goals"}]
    parse_manifest(goals_manifest)
    goals_manifest["api_scopes"] = [{"scope": "goals:write", "purpose": "Manages your goals"}]
    parse_manifest(goals_manifest)  # write includes read

    assets_manifest = _code_manifest(inputs=["assets"])
    with pytest.raises(ValidationError, match="input assets needs assets:read"):
        parse_manifest(assets_manifest)
    assets_manifest["api_scopes"] = [{"scope": "assets:read", "purpose": "Reads your holdings"}]
    parse_manifest(assets_manifest)
    assets_manifest["api_scopes"] = [{"scope": "assets:write", "purpose": "Manages your holdings"}]
    parse_manifest(assets_manifest)  # write includes read

    trades_manifest = _code_manifest(inputs=["asset_transactions"])
    with pytest.raises(ValidationError, match="input asset_transactions needs assets:read"):
        parse_manifest(trades_manifest)
    trades_manifest["api_scopes"] = [{"scope": "assets:read", "purpose": "Reads your trades"}]
    parse_manifest(trades_manifest)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda m: m.pop("runtime"), "runtime"),
        (lambda m: m["contributes"]["reports"][0].update(group_by="month"), "computes its own view"),
        (lambda m: m["contributes"]["reports"][0].update(code=False), "inputs are for a code report"),
        (lambda m: m["contributes"]["reports"][0].update(inputs=["transactions", "transactions"]), "unique"),
        (lambda m: m["contributes"]["reports"][0].update(inputs=["passwords"]), "inputs"),
    ],
    ids=["no-runtime", "query-fields", "inputs-without-code", "duplicate-input", "unknown-input"],
)
def test_code_reports_that_break_the_rules_are_refused(change, message):
    manifest = _code_manifest()
    change(manifest)
    with pytest.raises(ValidationError, match=message):
        parse_manifest(manifest)


def _chart(points: int = MAX_POINTS, series: int = MAX_SERIES) -> dict[str, Any]:
    return {
        "type": "chart", "chart": "line", "x": list(range(points)),
        "series": [{"name": f"series {i}", "values": [1] * points} for i in range(series)],
    }


def test_a_view_draws_a_bounded_number_of_points_in_all():
    # One chart at the block limits is a report's own chart, and it is allowed.
    view = parse_view({"blocks": [_chart()]})
    block = view.blocks[0]
    assert isinstance(block, ChartBlock)
    assert len(block.series) == MAX_SERIES
    # The charts can't add up past one view's total, however many blocks fit:
    # at the block limits a second chart is already one too many.
    with pytest.raises(InvalidView, match="chart points"):
        parse_view({"blocks": [_chart(), _chart()]})
    # The view that took the browser down: 22 charts, each at the block limits.
    with pytest.raises(InvalidView, match="chart points"):
        parse_view({"blocks": [_chart() for _ in range(22)]})
    # Small charts still fit many to a view: 24 blocks of a hundred points each.
    parse_view({"blocks": [_chart(points=MAX_TOTAL_POINTS // MAX_BLOCKS, series=1)] * MAX_BLOCKS})


def test_a_view_is_data_only():
    view = parse_view({"blocks": [
        {"type": "kpi", "label": "Spent", "value": 10.5, "delta": -2, "format": "currency"},
        {"type": "chart", "chart": "stacked_bar", "x": ["2026-10", "2026-11"], "x_format": "month",
         "series": [{"name": "Food", "values": [1, 2], "color": "#112233"}, {"name": "Rent", "values": [3, None]}]},
        {"type": "table", "columns": [{"key": "name", "label": "Name"}, {"key": "v", "label": "V", "format": "number"}],
         "rows": [{"name": "a", "v": 1}]},
        {"type": "text", "text": "<b>shown as text</b>"},
    ]})
    assert [b.type for b in view.blocks] == ["kpi", "chart", "table", "text"]
    for bad in (
        {"blocks": []},
        {"blocks": [{"type": "html", "html": "<script>"}]},
        {"blocks": [{"type": "kpi", "label": "x", "value": 1, "onclick": "x"}]},
        {"blocks": [{"type": "chart", "chart": "bar", "x": [1, 2], "series": [{"name": "a", "values": [1]}]}]},
        {"blocks": [{"type": "chart", "chart": "pie", "x": [1], "series": [{"name": "a", "values": [1]},
                                                                           {"name": "b", "values": [1]}]}]},
        {"blocks": [{"type": "chart", "chart": "bar", "x": [1], "series": [{"name": "a", "values": [1],
                                                                            "color": "url(x)"}]}]},
        {"blocks": [{"type": "table", "columns": [{"key": "a", "label": "A"}], "rows": [{"b": 1}]}]},
        {"blocks": [{"type": "text", "text": "x"}] * 25},
    ):
        with pytest.raises(InvalidView):
            parse_view(bad)



@pytest.mark.parametrize("chart", ["pie", "donut"])
def test_a_pie_or_donut_view_still_parses(chart: str):
    # Securo draws both as ranked bars now (ADR 0087), but a plugin that asks
    # for one keeps working: the contract still takes them.
    view = parse_view({"blocks": [{"type": "chart", "chart": chart, "x": ["Food", "Rent"],
                                   "series": [{"name": "Spent", "values": [1, 3]}],
                                   "colors": ["#111111", None]}]})
    block = view.blocks[0]
    assert isinstance(block, ChartBlock)
    assert block.chart == chart

async def _install_code_report(client, headers, fake) -> None:
    fake.manifests[code_plugins.V1] = _code_manifest()
    fake.archives[code_plugins.V1] = code_plugins._tarball(REPORT_SOURCE)
    plan = (await client.get(f"/api/plugins/{CODE_PLUGIN}/plan", params={"action": "install"}, headers=headers)).json()
    body = {"action": "install", "commit": plan["commit"], "token": plan["token"]}
    resp = await client.post(f"/api/plugins/{CODE_PLUGIN}/apply", json=body, headers=headers)
    assert resp.status_code == 200, resp.text


async def _code_report(client, headers, key, start, end, **params):
    return await client.get(
        f"/api/reports/plugins/{CODE_PLUGIN}/{key}",
        params={"start_date": start.isoformat(), "end_date": end.isoformat(), **params},
        headers=headers,
    )


@pytest.mark.asyncio
async def test_a_code_report_computes_its_view_from_the_inputs_it_asked_for(
    client: AsyncClient, auth_headers: dict, code_catalog, plugin_runner, session, test_user, test_workspace
):
    await _install_code_report(client, auth_headers, code_catalog)
    installed = (await client.get("/api/plugins", headers=auth_headers)).json()
    assert installed[0]["reports"][0]["code"] is True
    ledger = await _ledger_without_plugin(session, test_user, test_workspace)
    resp = await _code_report(client, auth_headers, "insights", ledger["last_month"], ledger["today"])
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["code"] is True and body["rows"] == []
    kpi, chart, text = body["view"]["blocks"]
    assert (kpi["type"], kpi["label"], kpi["value"], kpi["format"]) == ("kpi", "Spent", 2070.0, "currency")
    assert chart["x"][:2] == ["Rent", "Food"] and chart["series"][0]["values"][:2] == [1500.0, 300.0]
    facts = json.loads(text["text"])
    assert facts["accounts"] == 2 and facts["workspace"] == str(test_workspace.id)
    assert facts["period"] == [ledger["last_month"].isoformat(), ledger["today"].isoformat()]
    assert body["view"]["currency"] == facts["currency"]


@pytest.mark.asyncio
async def test_a_code_report_reads_only_the_accounts_picked(
    client: AsyncClient, auth_headers: dict, code_catalog, plugin_runner, session, test_user, test_workspace
):
    await _install_code_report(client, auth_headers, code_catalog)
    ledger = await _ledger_without_plugin(session, test_user, test_workspace)
    resp = await _code_report(client, auth_headers, "insights", ledger["last_month"], ledger["today"],
                              account_ids=[str(ledger["card"].id)])
    kpi, _, text = resp.json()["view"]["blocks"]
    assert kpi["value"] == 60.0 and json.loads(text["text"])["accounts"] == 1


GOALS_REPORT_SOURCE = '''
import json
from decimal import Decimal


class Plugin:
    def report(self, params, context):
        goals = params["data"].get("goals", [])
        items = [
            {
                "label": g["name"],
                "value": float(Decimal(g["current_amount_primary"])),
                "target": float(Decimal(g["target_amount_primary"])),
            }
            for g in goals
        ]
        return {
            "blocks": [
                {"type": "progress", "items": items, "over_is": "good"},
                {"type": "text", "text": json.dumps({
                    "keys": sorted(params["data"].keys()),
                    "goals": [(g["name"], g["current_amount"], g["target_amount"], g["percentage"]) for g in goals],
                })},
            ]
        }

plugin = Plugin()
'''


@pytest.mark.asyncio
async def test_a_code_report_reads_workspace_goals(
    client: AsyncClient, auth_headers: dict, code_catalog, plugin_runner, session, test_user, test_workspace
):
    from app.models.goal import Goal
    from app.models.workspace import Workspace

    manifest = _code_manifest(key="goal-progress", name={"en": "Goal progress"}, inputs=["goals"])
    manifest["api_scopes"] = [{"scope": "goals:read", "purpose": "Reads your goals for its charts"}]
    code_catalog.manifests[code_plugins.V1] = manifest
    code_catalog.archives[code_plugins.V1] = code_plugins._tarball(GOALS_REPORT_SOURCE)
    plan = (
        await client.get(f"/api/plugins/{CODE_PLUGIN}/plan", params={"action": "install"}, headers=auth_headers)
    ).json()
    apply_resp = await client.post(
        f"/api/plugins/{CODE_PLUGIN}/apply",
        json={"action": "install", "commit": plan["commit"], "token": plan["token"]},
        headers=auth_headers,
    )
    assert apply_resp.status_code == 200, apply_resp.text

    other_ws = Workspace(
        id=uuid.uuid4(), name="Other", kind="personal", created_by_user_id=test_user.id,
        default_currency="BRL", locale="pt-BR",
    )
    session.add(other_ws)
    await session.flush()
    session.add_all([
        Goal(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
            name="Emergency Fund", target_amount=Decimal("10000.00"), current_amount=Decimal("2500.00"),
            currency="BRL", tracking_type="manual",
        ),
        Goal(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=other_ws.id,
            name="Other Workspace Goal", target_amount=Decimal("5000.00"), current_amount=Decimal("1000.00"),
            currency="BRL", tracking_type="manual",
        ),
    ])
    await session.commit()

    today = app_today()
    resp = await _code_report(client, auth_headers, "goal-progress", today, today)
    assert resp.status_code == 200, resp.text
    progress, text = resp.json()["view"]["blocks"]
    assert progress["type"] == "progress" and progress["over_is"] == "good"
    assert progress["items"] == [{"label": "Emergency Fund", "value": 2500.0, "target": 10000.0}]
    facts = json.loads(text["text"])
    assert facts == {
        "keys": ["goals"],
        "goals": [["Emergency Fund", "2500.00", "10000.00", 25.0]],
    }


ASSETS_REPORT_SOURCE = '''
import json


class Plugin:
    def report(self, params, context):
        assets = params["data"]["assets"]
        tickers = {a["id"]: a["ticker"] for a in assets}
        return {
            "blocks": [
                {"type": "text", "text": json.dumps({
                    "keys": sorted(params["data"].keys()),
                    "assets": [(a["ticker"], a["units"], a["average_price"]) for a in assets],
                    "trades": [
                        (tickers.get(t["asset_id"]), t["kind"], t["date"])
                        for t in params["data"]["asset_transactions"]
                    ],
                })},
            ]
        }

plugin = Plugin()
'''


@pytest.mark.asyncio
async def test_a_code_report_reads_holdings_and_trades_older_than_its_period(
    client: AsyncClient, auth_headers: dict, code_catalog, plugin_runner, session, test_user, test_workspace,
    monkeypatch,
):
    from app.models.asset import Asset
    from app.models.asset_transaction import AssetTransaction
    from app.services import plugin_report_service
    from app.services.module_service import resolve_modules

    manifest = _code_manifest(key="tax", name={"en": "Tax"}, inputs=["assets", "asset_transactions"])
    manifest["api_scopes"] = [{"scope": "assets:read", "purpose": "Reads your holdings for the tax return"}]
    code_catalog.manifests[code_plugins.V1] = manifest
    code_catalog.archives[code_plugins.V1] = code_plugins._tarball(ASSETS_REPORT_SOURCE)
    plan = (
        await client.get(f"/api/plugins/{CODE_PLUGIN}/plan", params={"action": "install"}, headers=auth_headers)
    ).json()
    apply_resp = await client.post(
        f"/api/plugins/{CODE_PLUGIN}/apply",
        json={"action": "install", "commit": plan["commit"], "token": plan["token"]},
        headers=auth_headers,
    )
    assert apply_resp.status_code == 200, apply_resp.text

    stock = Asset(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="Itau",
        type="investment", currency="BRL", valuation_method="market_price", ticker="ITUB4",
        units=Decimal("100"), average_price=Decimal("30"), purchase_price=Decimal("3000"),
        source="manual", position=0,
    )
    session.add(stock)
    await session.flush()
    session.add(AssetTransaction(
        id=uuid.uuid4(), asset_id=stock.id, workspace_id=test_workspace.id, kind="buy",
        date=date(2015, 4, 1), quantity=Decimal("100"), price=Decimal("30"), fee=Decimal("0"), source="manual",
    ))
    await session.commit()

    today = app_today()
    resp = await _code_report(client, auth_headers, "tax", today, today)
    assert resp.status_code == 200, resp.text
    [text] = resp.json()["view"]["blocks"]
    assert json.loads(text["text"]) == {
        "keys": ["asset_transactions", "assets"],
        "assets": [["ITUB4", "100", "30"]],
        "trades": [["ITUB4", "buy", "2015-04-01"]],
    }

    # Without the assets module the API refuses holdings (ADR 0054), and so do both inputs.
    without_assets = lambda workspace: [m for m in resolve_modules(workspace) if m != "assets"]  # noqa: E731
    monkeypatch.setattr(plugin_report_service, "resolve_modules", without_assets)
    resp = await _code_report(client, auth_headers, "tax", today, today)
    assert resp.status_code == 200, resp.text
    [text] = resp.json()["view"]["blocks"]
    assert json.loads(text["text"]) == {"keys": ["asset_transactions", "assets"], "assets": [], "trades": []}


@pytest.mark.asyncio
async def test_a_failing_or_invalid_code_report_is_an_error_for_the_page(
    client: AsyncClient, auth_headers: dict, code_catalog, plugin_runner
):
    await _install_code_report(client, auth_headers, code_catalog)
    today = app_today()
    broken = await _code_report(client, auth_headers, "broken", today, today)
    assert broken.status_code == 502 and "the numbers don't add up" in broken.json()["detail"]
    bad = await _code_report(client, auth_headers, "bad-view", today, today)
    assert bad.status_code == 502 and "invalid view" in bad.json()["detail"]
    assert "<script>" not in bad.json()["detail"]
    huge = await _code_report(client, auth_headers, "huge-view", today, today)
    assert huge.status_code == 502 and "invalid view" in huge.json()["detail"]
    assert "chart points" in huge.json()["detail"]


@pytest.mark.asyncio
async def test_a_plugin_with_code_reports_needs_the_runner_to_install(
    client: AsyncClient, auth_headers: dict, code_catalog, monkeypatch
):
    from app.plugins import runner

    code_catalog.manifests[code_plugins.V1] = _code_manifest()
    monkeypatch.setattr(runner, "configured", lambda: False)
    (entry,) = (await client.get("/api/plugins/catalog", headers=auth_headers)).json()
    assert entry["supported"] is False


@pytest.mark.asyncio
async def test_a_code_report_without_the_runner_is_unavailable(
    client: AsyncClient, auth_headers: dict, code_catalog, plugin_runner, monkeypatch
):
    await _install_code_report(client, auth_headers, code_catalog)
    from app.plugins import runner

    monkeypatch.setattr(runner, "configured", lambda: False)
    today = app_today()
    assert (await _code_report(client, auth_headers, "insights", today, today)).status_code == 503


async def _ledger_without_plugin(session: AsyncSession, user, workspace) -> dict[str, Any]:
    """The same spending as `_ledger`, with a category of its own instead of the plugin's."""
    pets = Category(id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, name="Pets", icon="dog",
                    color="#F97316", source=PLUGIN, source_key="pets")
    session.add(pets)
    await session.commit()
    return await _ledger(session, user, workspace)


def test_a_view_lays_out_and_mixes_every_kind_of_block():
    view = parse_view({"blocks": [
        {"type": "kpi", "label": "Spent", "value": 10, "delta": 2, "delta_good": "down", "width": "quarter"},
        {"type": "chart", "chart": "combo", "width": "two_thirds", "x": ["2026-10", "2026-11", "2026-12"],
         "x_format": "month", "y2_format": "percent",
         "series": [
             {"name": "Income", "values": [5, 6, 7], "kind": "bar"},
             {"name": "Net", "values": [-1, 2, 3], "kind": "bar", "negative_color": "#FF0000"},
             {"name": "Savings rate", "values": [10, 20, 30], "kind": "line", "axis": "right",
              "projected_from": "2026-11"},
         ],
         "references": [{"label": "Target", "y": 25, "axis": "right"}, {"label": "Today", "x": "2026-11"}]},
        {"type": "heatmap", "x": ["Mon", "Tue"], "y": ["Oct", "Nov"], "values": [[1, 2], [None, 4]]},
        {"type": "treemap", "items": [{"name": "Home", "children": [{"name": "Rent", "value": 10}]},
                                      {"name": "Fun", "value": 3}]},
        {"type": "sankey", "nodes": ["Salary", "Rent", "Saved"],
         "links": [{"source": 0, "target": 1, "value": 10}, {"source": 0, "target": 2, "value": 5}]},
        {"type": "waterfall", "steps": [{"label": "Start", "value": 100, "total": True}, {"label": "In", "value": 30},
                                        {"label": "Out", "value": -50}, {"label": "End", "value": 80, "total": True}]},
        {"type": "progress", "items": [{"label": "Food", "value": 120, "target": 100}], "over_is": "bad"},
        {"type": "table", "columns": [{"key": "a", "label": "A"}, {"key": "v", "label": "V", "format": "currency",
                                      "total": True, "bar": True, "signed": True}],
         "rows": [{"a": "x", "v": -1}], "sort_by": "v", "page_size": 10},
    ]})
    assert [b.type for b in view.blocks] == [
        "kpi", "chart", "heatmap", "treemap", "sankey", "waterfall", "progress", "table",
    ]


@pytest.mark.parametrize(
    "block",
    [
        {"type": "chart", "chart": "bar", "x": [1], "series": [{"name": "a", "values": [1], "projected_from": 9}]},
        {"type": "chart", "chart": "pie", "x": [1], "series": [{"name": "a", "values": [1], "axis": "right"}]},
        {"type": "chart", "chart": "line", "x": [1], "series": [{"name": "a", "values": [1]}],
         "references": [{"label": "x"}]},
        {"type": "heatmap", "x": ["a", "b"], "y": ["c"], "values": [[1]]},
        {"type": "heatmap", "x": list(range(60)), "y": list(range(60)), "values": [[1] * 60] * 60},
        {"type": "treemap", "items": [{"name": "empty"}]},
        {"type": "sankey", "nodes": ["a", "b"], "links": [{"source": 0, "target": 5, "value": 1}]},
        {"type": "sankey", "nodes": ["a", "b"], "links": [{"source": 0, "target": 0, "value": 1}]},
        {"type": "sankey", "nodes": ["a", "b", "c"], "links": [{"source": 0, "target": 1, "value": 1},
                                                              {"source": 1, "target": 2, "value": 1},
                                                              {"source": 2, "target": 0, "value": 1}]},
        {"type": "progress", "items": [{"label": "x", "value": 1, "target": 0}]},
        {"type": "table", "columns": [{"key": "a", "label": "A"}], "rows": [], "sort_by": "b"},
        {"type": "kpi", "label": "x", "value": 1, "width": "huge"},
    ],
    ids=["projected-from-unknown", "pie-second-axis", "reference-nowhere", "heatmap-shape", "heatmap-too-big",
         "treemap-empty-item", "sankey-unknown-node", "sankey-loop", "sankey-cycle", "progress-zero-target", "table-sort-unknown",
         "unknown-width"],
)
def test_blocks_that_cant_be_drawn_are_refused(block):
    with pytest.raises(InvalidView):
        parse_view({"blocks": [block]})
