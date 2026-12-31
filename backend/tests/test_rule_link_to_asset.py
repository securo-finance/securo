"""The `link_to_asset` rule action: a matching credit becomes income from a
holding (#2457)."""

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.models.asset_income import AssetIncome
from app.models.transaction import Transaction
from app.services.asset_income_service import tax_for_rate
from tests.test_asset_income import _asset, _put, _tx

BTG_JCP = "JUROS S/ CAPITAL - À VISTA s/ BRASIL      ON      NM - BBAS3"
JCP = "JUROS S/ CAPITAL"


def _jcp(asset, **extra) -> dict:
    return _fixed(asset, income_type="interest_on_equity", **extra)


def _fixed(asset, **extra) -> dict:
    return {"asset_id": str(asset.id), "income_type": extra.pop("income_type", "dividend"), **extra}


async def _rule(client, headers, link: dict, *, text=JCP, apply=False, **extra):
    return await client.post("/api/rules", headers=headers, json={
        "name": extra.pop("name", "Payouts"),
        "conditions": [{"field": "description", "op": "contains", "value": text}],
        "actions": [{"op": "link_to_asset", "value": link}, *extra.pop("more_actions", [])],
        "apply_to_existing": apply,
        **extra,
    })


async def _preview(client, headers, link: dict, *, text=JCP, **extra):
    resp = await client.post("/api/rules/preview", headers=headers, json={
        "conditions": [{"field": "description", "op": "contains", "value": text}],
        "actions": [{"op": "link_to_asset", "value": link}],
        **extra,
    })
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _links(session, tx: dict) -> list[AssetIncome]:
    return list((await session.scalars(
        select(AssetIncome)
        .where(AssetIncome.cash_transaction_id == uuid.UUID(tx["id"]))
        .execution_options(populate_existing=True)
    )).all())


@pytest.fixture
async def account(client, auth_headers) -> dict:
    resp = await client.post("/api/accounts", headers=auth_headers, json={
        "name": "Broker", "type": "checking", "balance": 0, "currency": "BRL",
    })
    assert resp.status_code in (200, 201), resp.text
    return resp.json()


@pytest.fixture
async def bbas3(session, test_user, test_workspace):
    return await _asset(session, test_user, test_workspace, "Banco do Brasil", ticker="BBAS3.SA")


# ---------------------------------------------------------------------------
# The rate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("part", "rate", "basis", "tax"),
    [
        # Net: gross = net ÷ (1 − rate), to the cent; the tax is the rest.
        ("85.00", "15", "net", "15.00"),
        ("10.00", "15", "net", "1.76"),  # 11.7647 → 11.76
        ("0.05", "15", "net", "0.01"),  # 0.0588 → 0.06
        ("0.01", "15", "net", "0.00"),  # 0.01176 → 0.01: too small to tax
        ("70.00", "30", "net", "30.00"),
        ("1234.56", "17.5", "net", "261.88"),  # 1496.4363 → 1496.44
        ("0.94", "20", "net", "0.24"),  # 0.235, half up
        ("4.10", "15", "gross", "0.62"),  # 0.615, half up
        ("3.75", "9.2", "gross", "0.35"),  # 0.345, half up
        ("1.62", "13.6", "net", "0.26"),  # 0.255, half up
        ("277673.81", "19.718477", "net", "68201.30"),  # just under a half cent
        # Gross: the tax is gross × rate, to the cent.
        ("100.00", "15", "gross", "15.00"),
        ("11.75", "15", "gross", "1.76"),  # 1.7625 → 1.76
        ("0.10", "15", "gross", "0.02"),  # 0.015 → 0.02, half up
    ],
)
def test_tax_for_rate(part, rate, basis, tax):
    assert tax_for_rate(Decimal(part), Decimal(rate), basis) == Decimal(tax)


# ---------------------------------------------------------------------------
# On arrival
# ---------------------------------------------------------------------------


async def test_a_fixed_holding_takes_a_matching_credit_on_arrival(
    client, auth_headers, account, session, bbas3,
):
    resp = await _rule(
        client, auth_headers, _fixed(bbas3, withholding_rate="15"), text="DIVIDENDO ACME",
    )
    assert resp.status_code == 201, resp.text

    credit = await _tx(client, auth_headers, account["id"], "85.00")

    [income] = await _links(session, credit)
    assert income.asset_id == bbas3.id
    assert income.income_type == "dividend"
    assert (income.cash_amount, income.amount, income.tax_withheld) == (
        Decimal("85.00"), Decimal("100.00"), Decimal("15.00"),
    )
    assert income.cash_basis == "net"


async def test_without_a_rate_no_tax_is_recorded(client, auth_headers, account, session, bbas3):
    assert (await _rule(client, auth_headers, _fixed(bbas3), text="DIVIDENDO")).status_code == 201

    credit = await _tx(client, auth_headers, account["id"], "10.00")

    [income] = await _links(session, credit)
    assert (income.amount, income.tax_withheld) == (Decimal("10.00"), Decimal("0.00"))


async def test_a_debit_and_a_transfer_are_never_linked(
    client, auth_headers, account, session, bbas3,
):
    assert (await _rule(client, auth_headers, _fixed(bbas3), text="DIVIDENDO")).status_code == 201
    savings = (await client.post("/api/accounts", headers=auth_headers, json={
        "name": "Savings", "type": "checking", "balance": 0, "currency": "BRL",
    })).json()

    debit = await _tx(client, auth_headers, account["id"], "10.00", type_="debit")
    transfer = (await client.post("/api/transactions/transfer", headers=auth_headers, json={
        "from_account_id": savings["id"], "to_account_id": account["id"],
        "amount": "10.00", "date": "2026-10-10", "description": "DIVIDENDO MOVED",
    })).json()

    assert await _links(session, debit) == []
    assert await _links(session, transfer["credit"]) == []


async def test_a_credit_the_rule_also_ignores_is_not_linked(
    client, auth_headers, account, session, bbas3,
):
    resp = await _rule(
        client, auth_headers, _fixed(bbas3), text="DIVIDENDO",
        more_actions=[{"op": "ignore", "value": True}],
    )
    assert resp.status_code == 201, resp.text

    credit = await _tx(client, auth_headers, account["id"], "10.00")

    assert await _links(session, credit) == []


async def test_an_import_links_the_credits_it_brings(client, auth_headers, account, session, bbas3):
    assert (await _rule(client, auth_headers, _jcp(bbas3, withholding_rate="15"))).status_code == 201

    resp = await client.post("/api/transactions/import", headers=auth_headers, json={
        "account_id": account["id"],
        "transactions": [{
            "description": BTG_JCP, "amount": "85.00", "date": "2026-10-10", "type": "credit",
        }],
    })
    assert resp.status_code == 201, resp.text

    [income] = (await session.scalars(select(AssetIncome))).all()
    assert (income.asset_id, income.amount) == (bbas3.id, Decimal("100.00"))


async def test_a_settled_row_waits_for_the_sync_to_link_it(
    client, auth_headers, account, session, bbas3,
):
    """A pending credit that posts is linked once the sync settles its rows,
    after transfer detection, like a rule's group share."""
    from app.services import rule_service

    credit = await _tx(client, auth_headers, account["id"], "10.00", status="pending")
    assert (await _rule(client, auth_headers, _fixed(bbas3), text="DIVIDENDO")).status_code == 201
    row = await session.get(Transaction, uuid.UUID(credit["id"]))
    row.status = "posted"

    await rule_service.apply_rules_to_settled_transaction(
        session, row.user_id, row, manual_description=False,
    )
    assert await _links(session, credit) == []

    await rule_service.settle_rows_by_rule(session, [])
    assert len(await _links(session, credit)) == 1


async def test_the_first_matching_rule_whose_holding_is_there_links(
    client, auth_headers, account, session, test_user, test_workspace, bbas3,
):
    other = await _asset(session, test_user, test_workspace, "Other", ticker="OTHR3.SA")
    # Priority 0 names a holding deleted since; priority 1 has one.
    gone = bbas3.id
    assert (await _rule(
        client, auth_headers, _jcp(bbas3), name="First", priority=0,
    )).status_code == 201
    assert (await _rule(
        client, auth_headers, _fixed(other), text="JUROS", name="Second", priority=1,
    )).status_code == 201
    assert (await client.delete(f"/api/assets/{gone}", headers=auth_headers)).status_code == 204

    credit = await _tx(client, auth_headers, account["id"], "10.00", description=BTG_JCP)

    [income] = await _links(session, credit)
    assert income.asset_id == other.id


async def test_a_credit_before_tax_takes_the_rate_of_the_gross(
    client, auth_headers, account, session, bbas3,
):
    """The broker posts the tax as its own debit: the credit is the gross, in
    the preview and once saved."""
    link = _fixed(bbas3, cash_basis="gross", withholding_rate="30")
    credit = await _tx(client, auth_headers, account["id"], "10.50")

    body = await _preview(client, auth_headers, link, text="DIVIDENDO")
    shown = body["sample"][0]["link"]
    assert (shown["gross"], shown["tax_withheld"]) == (10.5, 3.15)

    assert (await _rule(client, auth_headers, link, text="DIVIDENDO", apply=True)).status_code == 201
    [income] = await _links(session, credit)
    assert (income.cash_basis, income.amount, income.tax_withheld) == (
        "gross", Decimal("10.50"), Decimal("3.15"),
    )


async def test_one_rule_per_holding_sorts_the_payouts_by_its_conditions(
    client, auth_headers, account, session, test_user, test_workspace, bbas3,
):
    """`JUROS S/ CAPITAL` and the ticker, both as plain text conditions."""
    itub4 = await _asset(session, test_user, test_workspace, "Itau", ticker="ITUB4.SA")
    wanted = {"BBAS3": bbas3.id, "ITUB4": itub4.id}
    for ticker, holding in (("BBAS3", bbas3), ("ITUB4", itub4)):
        resp = await client.post("/api/rules", headers=auth_headers, json={
            "name": f"JCP {ticker}",
            "conditions": [
                {"field": "description", "op": "contains", "value": JCP},
                {"field": "description", "op": "contains", "value": ticker},
            ],
            "actions": [{"op": "link_to_asset", "value": _jcp(holding)}],
        })
        assert resp.status_code == 201, resp.text

    for ticker, holding_id in wanted.items():
        credit = await _tx(
            client, auth_headers, account["id"], "10.00",
            description=f"JUROS S/ CAPITAL - À VISTA s/ X ON NM - {ticker}",
        )
        [income] = await _links(session, credit)
        assert income.asset_id == holding_id


# ---------------------------------------------------------------------------
# Preview and existing transactions
# ---------------------------------------------------------------------------


async def test_preview_shows_the_links_it_would_make(
    client, auth_headers, account, session, test_user, test_workspace, bbas3,
):
    linked = await _tx(client, auth_headers, account["id"], "85.00", description=BTG_JCP)
    fresh = await _tx(
        client, auth_headers, account["id"], "85.00", description=BTG_JCP, date="2026-10-11",
    )
    pending = await _tx(
        client, auth_headers, account["id"], "5.00", date="2026-10-12", description=BTG_JCP,
        status="pending",
    )
    debit = await _tx(
        client, auth_headers, account["id"], "5.00", type_="debit", date="2026-10-13",
        description=BTG_JCP,
    )
    assert (await _put(client, auth_headers, linked, _fixed(bbas3))).status_code == 200

    body = await _preview(client, auth_headers, _jcp(bbas3, withholding_rate="15"))

    items = {item["id"]: item for item in body["sample"]}
    assert (body["matched"], body["will_link"], body["will_change"]) == (4, 1, 1)
    assert items[fresh["id"]]["link"] == {
        "asset_id": str(bbas3.id), "asset_name": "Banco do Brasil", "ticker": "BBAS3.SA",
        "income_type": "interest_on_equity", "currency": "BRL",
        "asset_type": "stock", "isin": None, "gross": 100.0, "tax_withheld": 15.0,
    }
    assert items[fresh["id"]]["will_change"] is True
    assert (items[linked["id"]]["link"], items[linked["id"]]["link_skip"]) == (None, "already_linked")
    assert items[pending["id"]]["link_skip"] == "pending"
    assert (items[debit["id"]]["link"], items[debit["id"]]["link_skip"]) == (None, None)

    # Saved without applying to existing transactions, nothing is linked now.
    body = await _preview(client, auth_headers, _jcp(bbas3), apply_to_existing=False)
    assert body["will_link"] == 0
    assert all(item["link"] is None and item["link_skip"] is None for item in body["sample"])


async def test_preview_in_another_currency_gives_figures_only_with_a_stored_rate(
    client, auth_headers, account, session, test_user, test_workspace,
):
    from tests.test_asset_income import _rate

    usd = await _asset(session, test_user, test_workspace, "Acme", ticker="ACME", currency="USD")
    await _tx(client, auth_headers, account["id"], "85.00", description="DIVIDEND ACME")

    body = await _preview(client, auth_headers, _fixed(usd, withholding_rate="15"), text="ACME")
    assert body["sample"][0]["link"]["gross"] is None

    await _rate(session, "5")
    body = await _preview(client, auth_headers, _fixed(usd, withholding_rate="15"), text="ACME")
    link = body["sample"][0]["link"]
    # 85 BRL at 5 BRL per USD is 17 USD net; 17 ÷ 0.85 = 20 gross.
    assert (link["currency"], link["gross"], link["tax_withheld"]) == ("USD", 20.0, 3.0)


async def test_a_credit_in_another_currency_links_at_the_stored_rate(
    client, auth_headers, account, session, test_user, test_workspace,
):
    from tests.test_asset_income import _rate

    usd = await _asset(session, test_user, test_workspace, "Acme", ticker="ACME", currency="USD")
    await _rate(session, "5")
    assert (await _rule(
        client, auth_headers, _fixed(usd, withholding_rate="15"), text="ACME",
    )).status_code == 201

    credit = await _tx(client, auth_headers, account["id"], "85.00", description="DIVIDEND ACME")

    [income] = await _links(session, credit)
    assert (income.currency, income.cash_amount, income.amount, income.tax_withheld) == (
        "USD", Decimal("85.00"), Decimal("20.00"), Decimal("3.00"),
    )


async def test_apply_to_existing_links_what_is_there_and_keeps_hand_links(
    client, auth_headers, account, session, test_user, test_workspace, bbas3,
):
    other = await _asset(session, test_user, test_workspace, "Other", ticker="OTHR3.SA")
    by_hand = await _tx(client, auth_headers, account["id"], "85.00", description=BTG_JCP)
    waiting = await _tx(
        client, auth_headers, account["id"], "85.00", description=BTG_JCP, date="2026-10-11",
    )
    assert (await _put(
        client, auth_headers, by_hand, _fixed(other, income_type="other"),
    )).status_code == 200

    resp = await _rule(client, auth_headers, _jcp(bbas3, withholding_rate="15"), apply=True)

    assert resp.status_code == 201, resp.text
    assert resp.json()["applied_count"] == 1
    [kept] = await _links(session, by_hand)
    assert (kept.asset_id, kept.income_type, kept.tax_withheld) == (other.id, "other", Decimal("0"))
    [made] = await _links(session, waiting)
    assert (made.asset_id, made.amount) == (bbas3.id, Decimal("100.00"))


async def test_reapplying_all_rules_links_and_never_unlinks(
    client, auth_headers, account, session, bbas3,
):
    credit = await _tx(client, auth_headers, account["id"], "85.00", description=BTG_JCP)
    assert (await _rule(client, auth_headers, _jcp(bbas3))).status_code == 201
    assert await _links(session, credit) == []

    resp = await client.post("/api/rules/apply-all", headers=auth_headers)
    assert resp.status_code == 200, resp.text
    [income] = await _links(session, credit)

    # Run again: the link stays as it is, not doubled nor redone.
    assert (await client.post("/api/rules/apply-all", headers=auth_headers)).status_code == 200
    assert [i.id for i in await _links(session, credit)] == [income.id]


# ---------------------------------------------------------------------------
# What a rule can be saved with
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("change", "message"),
    [
        pytest.param({"asset_id": str(uuid.uuid4())}, "Asset not found", id="unknown-holding"),
        pytest.param({"asset_id": None}, "asset_id", id="no-holding"),
        pytest.param({"cash_basis": "maybe"}, "cash_basis", id="bad-basis"),
        pytest.param({"withholding_rate": "100"}, "withholding_rate", id="rate-100"),
        pytest.param({"withholding_rate": "0"}, "withholding_rate", id="rate-0"),
        pytest.param({"income_type": "bonus"}, "income_type", id="bad-type"),
    ],
)
async def test_a_rule_the_action_cannot_run_is_refused(
    client, auth_headers, bbas3, change, message,
):
    resp = await _rule(client, auth_headers, {**_jcp(bbas3), **change})

    assert resp.status_code in (400, 422), resp.text
    assert message in str(resp.json()["detail"]), resp.text


async def test_a_holding_of_another_workspace_is_refused(
    client, auth_headers, session, test_user,
):
    from app.models.workspace import Workspace

    other = Workspace(id=uuid.uuid4(), name="Other", created_by_user_id=test_user.id)
    session.add(other)
    await session.commit()
    theirs = await _asset(session, test_user, other, "Theirs")

    resp = await _rule(client, auth_headers, _fixed(theirs))

    assert resp.status_code == 400 and "Asset not found" in resp.text


async def test_no_link_without_the_assets_module(
    client, auth_headers, account, session, test_user, monkeypatch, bbas3,
):
    """A rule saved while the module was on links nothing once it is off, and
    a new one cannot be saved."""
    from app.core.config import get_settings
    from app.services import module_limit_service
    from app.services.module_service import ModuleId

    link = _fixed(bbas3)
    assert (await _rule(client, auth_headers, link, text="DIVIDENDO")).status_code == 201
    monkeypatch.setattr(get_settings(), "managed_instance", True)
    await module_limit_service.set_limit(
        session, test_user.id, [m.value for m in ModuleId if m is not ModuleId.ASSETS],
    )
    await session.commit()
    session.expire_all()

    credit = await _tx(client, auth_headers, account["id"], "10.00")
    assert await _links(session, credit) == []
    resp = await _rule(client, auth_headers, link, text="DIVIDENDO", name="Again")
    assert resp.status_code == 400 and "Assets" in resp.json()["detail"], resp.text


async def test_export_keeps_the_action_and_an_import_skips_a_holding_not_there(
    client, auth_headers, bbas3,
):
    assert (await _rule(client, auth_headers, _jcp(bbas3), name="Kept")).status_code == 201
    assert (await _rule(
        client, auth_headers, _fixed(bbas3), text="DIVIDENDO", name="Gone",
    )).status_code == 201
    exported = (await client.get("/api/rules/export", headers=auth_headers)).json()
    actions = {r["name"]: r["actions"][0] for r in exported["rules"]}
    assert actions["Kept"]["value"]["asset_id"] == str(bbas3.id)

    # A holding this workspace does not have makes the import skip the rule.
    for rule in exported["rules"]:
        if rule["name"] == "Gone":
            rule["actions"][0]["value"]["asset_id"] = str(uuid.uuid4())
    resp = await client.post("/api/rules/import", headers=auth_headers, json={
        "payload": exported, "overwrite": True,
    })
    assert resp.status_code == 200, resp.text
    assert (resp.json()["imported"], resp.json()["skipped"]) == (1, 1)


# ---------------------------------------------------------------------------
# Everywhere a rules pass runs
# ---------------------------------------------------------------------------


async def test_a_rule_that_also_renames_links_by_the_text_it_matched(
    client, auth_headers, account, session, bbas3,
):
    """On arrival, in the preview, on apply-to-existing and on a re-apply: new
    description does not match, and the link is made all the same."""
    holding_id = bbas3.id
    existing = [
        await _tx(client, auth_headers, account["id"], "85.00", description=BTG_JCP, date=day)
        for day in ("2026-10-10", "2026-10-11")
    ]
    rename = [{"op": "set_description", "value": "JCP recebido"}]
    actions = [*rename, {"op": "link_to_asset", "value": _jcp(bbas3)}]

    resp = await client.post("/api/rules/preview", headers=auth_headers, json={
        "conditions": [{"field": "description", "op": "contains", "value": JCP}],
        "actions": actions,
    })
    assert resp.json()["will_link"] == 2
    rule = await _rule(client, auth_headers, _jcp(bbas3), more_actions=rename, apply=True)
    assert rule.status_code == 201, rule.text
    assert rule.json()["applied_count"] == 2
    arrived = await _tx(
        client, auth_headers, account["id"], "85.00", description=BTG_JCP, date="2026-10-12",
    )
    for tx in (*existing, arrived):
        [income] = await _links(session, tx)
        assert income.asset_id == holding_id

    # And on a re-apply, where the renamed row goes back to its bank text first.
    assert (await client.put(
        f"/api/assets/income-links/{arrived['id']}", headers=auth_headers, json={"links": []},
    )).status_code == 200
    assert await _links(session, arrived) == []
    assert (await client.post("/api/rules/apply-all", headers=auth_headers)).status_code == 200
    assert len(await _links(session, arrived)) == 1


async def test_a_pending_credit_waits_until_it_posts(client, auth_headers, account, session, bbas3):
    """The bank may still change or drop it, and a linked row is kept."""
    assert (await _rule(client, auth_headers, _fixed(bbas3), text="DIVIDENDO")).status_code == 201
    body_for = _fixed(bbas3)

    credit = await _tx(client, auth_headers, account["id"], "10.00", status="pending")

    assert await _links(session, credit) == []
    body = await _preview(client, auth_headers, body_for, text="DIVIDENDO")
    assert body["sample"][0]["link_skip"] == "pending"


@pytest.mark.parametrize("how", ["edit", "post-today"])
async def test_a_pending_credit_is_linked_when_the_user_posts_it(
    client, auth_headers, account, session, bbas3, how,
):
    """Also when the rule renamed it on arrival and no longer matches its text."""
    holding_id = bbas3.id
    assert (await _rule(
        client, auth_headers, _jcp(bbas3),
        more_actions=[{"op": "set_description", "value": "JCP recebido"}],
    )).status_code == 201
    credit = await _tx(
        client, auth_headers, account["id"], "10.00", description=BTG_JCP, status="pending",
    )
    assert await _links(session, credit) == []

    url = f"/api/transactions/{credit['id']}"
    if how == "edit":
        resp = await client.patch(url, headers=auth_headers, json={"status": "posted"})
    else:
        resp = await client.post(f"{url}/post-today", headers=auth_headers)

    assert resp.status_code == 200, resp.text
    [income] = await _links(session, credit)
    assert income.asset_id == holding_id


async def test_a_credit_posted_today_is_paired_as_a_transfer_before_it_is_linked(
    client, auth_headers, account, session, bbas3,
):
    """Dated days ahead it was out of reach of the debit it answers."""
    from datetime import timedelta

    from app.core.app_clock import app_today

    assert (await _rule(client, auth_headers, _fixed(bbas3), text="DIVIDENDO")).status_code == 201
    savings = (await client.post("/api/accounts", headers=auth_headers, json={
        "name": "Savings", "type": "checking", "balance": 0, "currency": "BRL",
    })).json()
    today = app_today()
    await _tx(
        client, auth_headers, savings["id"], "45.01", type_="debit", description="To broker",
        date=today.isoformat(),
    )
    credit = await _tx(
        client, auth_headers, account["id"], "45.01", status="pending",
        date=(today + timedelta(days=10)).isoformat(),
    )

    resp = await client.post(f"/api/transactions/{credit['id']}/post-today", headers=auth_headers)

    assert resp.status_code == 200, resp.text
    assert resp.json()["transfer_pair_id"] is not None
    assert await _links(session, credit) == []


@pytest.mark.parametrize("path", ["single", "installments", "import"])
async def test_a_credit_that_pairs_as_a_transfer_on_arrival_is_not_linked(
    client, auth_headers, account, session, bbas3, path,
):
    """The other leg is in the books already: the new credit is paired first,
    so the rule never links it."""
    assert (await _rule(client, auth_headers, _fixed(bbas3), text="DIVIDENDO")).status_code == 201
    savings = (await client.post("/api/accounts", headers=auth_headers, json={
        "name": "Savings", "type": "checking", "balance": 0, "currency": "BRL",
    })).json()
    await _tx(client, auth_headers, savings["id"], "45.01", type_="debit", description="To broker")
    row = {"description": "DIVIDENDO ACME", "amount": "45.01", "date": "2026-10-10", "type": "credit"}

    if path == "single":
        await _tx(client, auth_headers, account["id"], "45.01")
    elif path == "installments":
        resp = await client.post("/api/transactions/installments", headers=auth_headers, json={
            "installments": 2, "base": {"account_id": account["id"], **row},
        })
        assert resp.status_code == 201, resp.text
    else:
        resp = await client.post("/api/transactions/import", headers=auth_headers, json={
            "account_id": account["id"], "transactions": [row],
        })
        assert resp.status_code == 201, resp.text

    credits = (await session.scalars(
        select(Transaction)
        .where(Transaction.account_id == uuid.UUID(account["id"]), Transaction.type == "credit")
        .order_by(Transaction.date)
        .execution_options(populate_existing=True)
    )).all()
    assert credits[0].transfer_pair_id is not None
    linked = {i.cash_transaction_id for i in (await session.scalars(select(AssetIncome))).all()}
    assert credits[0].id not in linked


async def test_a_generated_occurrence_is_linked(
    client, auth_headers, account, session, test_user, bbas3,
):
    from datetime import date

    from app.services.recurring_transaction_service import generate_pending

    assert (await _rule(client, auth_headers, _fixed(bbas3), text="DIVIDENDO")).status_code == 201
    resp = await client.post("/api/recurring-transactions", headers=auth_headers, json={
        "description": "DIVIDENDO ACME", "amount": 10, "currency": "BRL", "type": "credit",
        "frequency": "monthly", "day_of_month": 5, "start_date": "2026-01-05",
        "account_id": account["id"],
    })
    assert resp.status_code == 201, resp.text

    await generate_pending(session, test_user.id, up_to=date(2026, 2, 10), include_manual=True)

    rows = (await session.scalars(
        select(Transaction).where(Transaction.source == "recurring", Transaction.status == "posted")
    )).all()
    linked = {i.cash_transaction_id for i in (await session.scalars(select(AssetIncome))).all()}
    assert rows and {row.id for row in rows} == linked


async def test_both_sync_paths_link_the_credits_they_bring(
    client, auth_headers, session, test_user, test_workspace, bbas3,
):
    """The first import of a new connection and a later sync."""
    from dataclasses import replace
    from datetime import date
    from unittest.mock import AsyncMock, patch

    from app.providers.base import AccountData, ConnectionData, TransactionData
    from app.services.connection_service import handle_oauth_callback, sync_connection

    holding_id, user_id, workspace_id = bbas3.id, test_user.id, test_workspace.id
    assert (await _rule(client, auth_headers, _jcp(bbas3))).status_code == 201

    def credit(n: int) -> TransactionData:
        return TransactionData(
            external_id=f"jcp-{n}", description=BTG_JCP, amount=Decimal("85.00"),
            date=date(2026, 10, 9 + n), type="credit", currency="BRL",
        )

    bank_account = AccountData(
        external_id="broker-1", name="Broker", type="checking", balance=Decimal("0"), currency="BRL",
    )
    provider = AsyncMock()
    provider.handle_oauth_callback = AsyncMock(return_value=ConnectionData(
        external_id="item-1", institution_name="Broker", credentials={"token": "t"},
        accounts=[bank_account],
    ))
    provider.refresh_credentials = AsyncMock(return_value={"token": "t"})
    provider.get_accounts = AsyncMock(return_value=[bank_account])
    provider.get_bills = AsyncMock(return_value=[])
    provider.get_holdings = AsyncMock(return_value=[])

    # On each path one credit's other leg is already in the books.
    other = (await client.post("/api/accounts", headers=auth_headers, json={
        "name": "Other bank", "type": "checking", "balance": 0, "currency": "BRL",
    })).json()
    for amount, day in (("61.00", 10), ("62.00", 11)):
        await _tx(
            client, auth_headers, other["id"], amount, type_="debit", date=f"2026-10-{day}",
            description="To broker",
        )

    def moved(n: int) -> TransactionData:
        return replace(credit(n), external_id=f"moved-{n}", amount=Decimal(f"{60 + n}.00"))

    provider.get_transactions = AsyncMock(return_value=[credit(1), moved(1)])

    async def linked() -> list:
        return [(i.asset_id, i.cash_amount) for i in (await session.scalars(select(AssetIncome))).all()]

    with patch("app.services.connection_service.get_provider", return_value=provider):
        connection = await handle_oauth_callback(
            session, workspace_id, user_id, "code", provider_name="pluggy",
        )
        assert await linked() == [(holding_id, Decimal("85.00"))]

        provider.get_transactions = AsyncMock(return_value=[
            credit(1), moved(1), credit(2), moved(2),
        ])
        await sync_connection(session, connection.id, workspace_id, user_id)
    assert await linked() == [(holding_id, Decimal("85.00"))] * 2
    paired = (await session.scalars(select(Transaction.external_id).where(
        Transaction.transfer_pair_id.is_not(None), Transaction.type == "credit",
    ))).all()
    assert set(paired) == {"moved-1", "moved-2"}


async def test_one_credit_no_payout_can_hold_does_not_stop_an_import(
    client, auth_headers, account, session, bbas3,
):
    """Its gross is past the money column: it stays unlinked, the rest lands."""
    link = _fixed(bbas3, withholding_rate="99.9999")
    assert (await _rule(client, auth_headers, link, text="DIVIDENDO")).status_code == 201
    resp = await client.post("/api/transactions/import", headers=auth_headers, json={
        "account_id": account["id"],
        "transactions": [
            {"description": "DIVIDENDO A", "amount": "11000000.00", "date": "2026-10-10", "type": "credit"},
            {"description": "DIVIDENDO B", "amount": "1.00", "date": "2026-10-11", "type": "credit"},
        ],
    })
    assert resp.status_code == 201, resp.text
    assert [i.cash_amount for i in (await session.scalars(select(AssetIncome))).all()] == [Decimal("1.00")]

    body = await _preview(client, auth_headers, link, text="DIVIDENDO")
    skips = {item["description"]: item["link_skip"] for item in body["sample"]}
    assert skips == {"DIVIDENDO A": "not_eligible", "DIVIDENDO B": "already_linked"}


async def test_the_preview_asks_the_database_the_same_for_more_matches(
    client, auth_headers, account, session, bbas3,
):
    from sqlalchemy import event

    link = _fixed(bbas3)
    statements: list[str] = []
    engine = session.bind.sync_engine

    def count(_conn, _cursor, statement, *_rest):
        statements.append(statement)

    async def queries() -> int:
        statements.clear()
        await _preview(client, auth_headers, link, text="DIVIDENDO")
        return len(statements)

    event.listen(engine, "before_cursor_execute", count)
    try:
        await _tx(client, auth_headers, account["id"], "1.00", date="2026-10-01")
        few = await queries()
        for day in range(2, 9):
            await _tx(client, auth_headers, account["id"], "1.00", date=f"2026-10-0{day}")
        assert await queries() == few
    finally:
        event.remove(engine, "before_cursor_execute", count)


# ---------------------------------------------------------------------------
# Access tokens, stale rules and backups
# ---------------------------------------------------------------------------


async def test_a_token_needs_the_assets_scope_to_link_or_to_see_the_holdings(
    client, auth_headers, account, session, bbas3,
):
    link = _fixed(bbas3)
    credit = await _tx(client, auth_headers, account["id"], "10.00")
    saved = await _rule(client, auth_headers, link, text="DIVIDENDO")
    exported = (await client.get("/api/rules/export", headers=auth_headers)).json()

    async def token(*scopes: str) -> dict:
        resp = await client.post("/api/access-tokens", headers=auth_headers, json={
            "name": "script", "scopes": list(scopes),
        })
        assert resp.status_code == 201, resp.text
        return {
            "Authorization": f"Bearer {resp.json()['token']}",
            "X-Workspace-Id": auth_headers.get("X-Workspace-Id", ""),
        }

    rules_only = await token("rules:read", "rules:write")
    body = await _preview(client, rules_only, link, text="DIVIDENDO")
    assert (body["matched"], body["will_link"]) == (1, 0)
    assert "Banco do Brasil" not in str(body)
    url = f"/api/rules/{saved.json()['id']}"
    assert (await _rule(client, rules_only, link, text="DIVIDENDO", name="B")).status_code == 403
    assert (await client.patch(
        url, headers=rules_only, json={"apply_to_existing": True},
    )).status_code == 403
    assert (await client.post("/api/rules/import", headers=rules_only, json={
        "payload": exported, "overwrite": True,
    })).status_code == 403
    assert (await client.post("/api/rules/apply-all", headers=rules_only)).status_code == 200
    assert await _links(session, credit) == []
    assert (await client.patch(url, headers=rules_only, json={
        "is_active": False, "actions": [{"op": "link_to_asset", "value": link}],
    })).status_code == 403
    assert (await client.patch(url, headers=rules_only, json={"is_active": False})).status_code == 200

    both = await token("rules:read", "rules:write", "assets:read", "assets:write")
    resp = await _rule(client, both, link, text="DIVIDENDO", name="C", apply=True)
    assert resp.status_code == 201, resp.text
    assert len(await _links(session, credit)) == 1


async def test_a_rule_whose_holding_is_gone_can_be_switched_off_but_not_on(
    client, auth_headers, bbas3,
):
    asset_id = bbas3.id
    url = f"/api/rules/{(await _rule(client, auth_headers, _fixed(bbas3), text='X')).json()['id']}"
    assert (await client.delete(f"/api/assets/{asset_id}", headers=auth_headers)).status_code == 204

    # The editor sends the whole rule back, unchanged, with a new name.
    saved = next(r for r in (await client.get("/api/rules", headers=auth_headers)).json() if r["name"] == "Payouts")
    renamed = {k: saved[k] for k in ("conditions_op", "conditions", "actions", "is_active")}
    resp = await client.patch(url, headers=auth_headers, json={**renamed, "name": "Renamed"})
    assert resp.status_code == 200, resp.text
    assert (await client.patch(url, headers=auth_headers, json={"is_active": False})).status_code == 200
    resp = await client.patch(url, headers=auth_headers, json={"is_active": True})
    assert resp.status_code == 400 and "Asset not found" in resp.text


@pytest.mark.parametrize("content", ["configuration", "both"])
async def test_a_backup_with_a_rule_whose_holding_is_missing_restores(
    client, auth_headers, bbas3, content,
):
    asset_id = bbas3.id
    assert (await _rule(client, auth_headers, _fixed(bbas3), text="X")).status_code == 201
    if content == "both":
        await client.delete(f"/api/assets/{asset_id}", headers=auth_headers)
    archive = await client.get("/api/export/backup", headers=auth_headers)

    restored = await client.post(
        "/api/backups/restore-upload", headers=auth_headers,
        files={"file": ("backup.zip", archive.content, "application/zip")},
        data={"content": content, "mode": "new_workspace"},
    )

    assert restored.status_code == 200, restored.text
    assert restored.json()["restored_counts"]["rules"] == 1


# ---------------------------------------------------------------------------
# What a link leaves alone, and what still gets one
# ---------------------------------------------------------------------------


async def test_an_edit_does_not_link_again_what_the_user_unlinked(
    client, auth_headers, account, session, bbas3,
):
    assert (await _rule(client, auth_headers, _fixed(bbas3), text="DIVIDENDO")).status_code == 201
    credit = await _tx(client, auth_headers, account["id"], "10.00")
    assert len(await _links(session, credit)) == 1
    assert (await _put(client, auth_headers, credit)).status_code == 200

    resp = await client.patch(
        f"/api/transactions/{credit['id']}", headers=auth_headers,
        json={"notes": "mine", "status": "posted"},
    )

    assert resp.status_code == 200, resp.text
    assert await _links(session, credit) == []


async def test_a_credit_whose_category_was_picked_is_linked(
    client, auth_headers, account, session, test_categories, bbas3,
):
    category = str(test_categories[0].id)
    assert (await _rule(client, auth_headers, _fixed(bbas3), text="DIVIDENDO")).status_code == 201

    credit = await _tx(client, auth_headers, account["id"], "10.00", category_id=category)

    assert credit["category_id"] == category
    assert len(await _links(session, credit)) == 1


async def test_installments_entered_with_splits_are_linked(
    client, auth_headers, account, session, bbas3,
):
    assert (await _rule(client, auth_headers, _fixed(bbas3), text="DIVIDENDO")).status_code == 201

    resp = await client.post("/api/transactions/installments", headers=auth_headers, json={
        "installments": 2, "base": {
            "account_id": account["id"], "description": "DIVIDENDO ACME", "amount": "20.00",
            "date": "2026-10-10", "type": "credit", "splits": {"share_type": "equal", "splits": []},
        },
    })

    assert resp.status_code == 201, resp.text
    assert len(await _links(session, resp.json()[0])) == 1


async def test_a_pending_occurrence_an_import_takes_over_is_linked(
    client, auth_headers, account, session, test_user, bbas3,
):
    from datetime import date

    from app.services.recurring_transaction_service import generate_pending

    holding = _fixed(bbas3)
    resp = await client.post("/api/recurring-transactions", headers=auth_headers, json={
        "description": "DIVIDENDO ACME", "amount": 10, "currency": "BRL", "type": "credit",
        "frequency": "monthly", "day_of_month": 10, "start_date": "2026-10-10",
        "account_id": account["id"],
    })
    assert resp.status_code == 201, resp.text
    await generate_pending(session, test_user.id, up_to=date(2026, 10, 12), include_manual=True)
    [row] = (await session.scalars(select(Transaction).where(Transaction.source == "recurring"))).all()
    row.status = "pending"
    await session.commit()
    row_id = str(row.id)
    assert (await _rule(client, auth_headers, holding, text="DIVIDENDO")).status_code == 201

    resp = await client.post("/api/transactions/import", headers=auth_headers, json={
        "account_id": account["id"], "transactions": [{
            "description": "DIVIDENDO ACME LTDA", "amount": "10.00", "date": "2026-10-11",
            "type": "credit",
        }],
    })

    assert resp.status_code == 201, resp.text
    await session.refresh(row)
    assert (row.status, row.source) != ("pending", "recurring")
    assert len(await _links(session, {"id": row_id})) == 1


@pytest.mark.parametrize("why", ["transfer", "ignored-category", "reimbursement"])
async def test_the_preview_says_which_credits_cannot_be_linked(
    client, auth_headers, account, session, test_user, test_workspace, bbas3, why,
):
    from app.models.category import Category
    from tests.test_asset_income import _reimburse

    link = _fixed(bbas3)
    if why == "transfer":
        savings = (await client.post("/api/accounts", headers=auth_headers, json={
            "name": "Savings", "type": "checking", "balance": 0, "currency": "BRL",
        })).json()
        await client.post("/api/transactions/transfer", headers=auth_headers, json={
            "from_account_id": savings["id"], "to_account_id": account["id"],
            "amount": "30.00", "date": "2026-10-10", "description": "DIVIDENDO MOVED",
        })
    elif why == "ignored-category":
        hidden = Category(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
            name="Hidden", icon="eye-off", color="#000000", is_ignored=True,
        )
        session.add(hidden)
        await session.commit()
        await _tx(client, auth_headers, account["id"], "30.00", category_id=str(hidden.id))
    else:
        dinner = await _tx(client, auth_headers, account["id"], "30.00", type_="debit", description="Dinner")
        payback = await _tx(client, auth_headers, account["id"], "30.00", date="2026-10-20")
        assert (await _reimburse(client, auth_headers, dinner, payback)).status_code == 200

    body = await _preview(client, auth_headers, link, text="DIVIDENDO")

    [credit] = [item for item in body["sample"] if item["type"] == "credit"]
    assert (credit["link"], credit["link_skip"]) == (None, "not_eligible")
    assert body["will_link"] == 0


async def test_a_rule_links_once(client, auth_headers, bbas3):
    resp = await _rule(
        client, auth_headers, _fixed(bbas3),
        more_actions=[{"op": "link_to_asset", "value": _jcp(bbas3)}],
    )
    assert resp.status_code == 400 and "only once" in resp.json()["detail"], resp.text


async def test_a_credit_pending_again_under_the_lock_is_not_linked(
    client, auth_headers, account, session, bbas3,
):
    """An edit saved after the batch read the row."""
    from sqlalchemy import update

    from app.services import asset_income_service

    credit = await _tx(client, auth_headers, account["id"], "10.00")
    asset_id, workspace_id = bbas3.id, bbas3.workspace_id
    row = await session.get(Transaction, uuid.UUID(credit["id"]))
    assert row.status == "posted"
    await session.execute(
        update(Transaction).where(Transaction.id == row.id).values(status="pending")
        .execution_options(synchronize_session=False)
    )

    with pytest.raises(asset_income_service.IncomeLinkError) as refused:
        await asset_income_service.link_whole_credit(
            session, workspace_id, row, asset_id, "dividend", posted_only=True,
        )

    assert refused.value.code == "asset_income_pending"
    assert await _links(session, credit) == []


async def test_a_posted_credit_is_matched_by_its_current_text_too(
    client, auth_headers, account, session, bbas3,
):
    """A rule renamed it and added the note that keeps that rule from matching
    again, so from the arrival text nothing leads to the linking rule."""
    renames = await client.post("/api/rules", headers=auth_headers, json={
        "name": "Renames", "priority": 0,
        "conditions": [
            {"field": "description", "op": "contains", "value": "DIVIDENDO"},
            {"field": "notes", "op": "not_contains", "value": "#seen"},
        ],
        "actions": [
            {"op": "set_description", "value": "Payout"}, {"op": "append_notes", "value": "#seen"},
        ],
    })
    assert renames.status_code == 201, renames.text
    assert (await _rule(client, auth_headers, _fixed(bbas3), text="Payout", priority=1)).status_code == 201
    credit = await _tx(client, auth_headers, account["id"], "10.00", status="pending")

    resp = await client.patch(
        f"/api/transactions/{credit['id']}", headers=auth_headers, json={"status": "posted"},
    )

    assert resp.status_code == 200, resp.text
    assert len(await _links(session, credit)) == 1


async def test_the_assistant_can_propose_switching_off_a_rule_whose_holding_is_gone(
    client, auth_headers, session, test_user, test_workspace, bbas3,
):
    from mcp_server.auth import CallContext
    from mcp_server.tools.rules import propose_update_rule

    asset_id, ctx = bbas3.id, CallContext(user_id=test_user.id, workspace_id=test_workspace.id)
    rule_id = (await _rule(client, auth_headers, _fixed(bbas3), text="X")).json()["id"]
    assert (await client.delete(f"/api/assets/{asset_id}", headers=auth_headers)).status_code == 204

    result = await propose_update_rule(
        session=session, ctx=ctx, rule_id=rule_id, is_active=False,
    )

    assert (result["kind"], result["preview"]["will_link"]) == ("update_rule", 0), result


async def test_a_posted_credit_skips_a_rule_whose_holding_is_gone(
    client, auth_headers, account, session, test_user, test_workspace, bbas3,
):
    """Its arrival text leads to a deleted holding, its current text to one
    still there."""
    gone = await _asset(session, test_user, test_workspace, "Gone")
    gone_id, holding_id = gone.id, bbas3.id
    credit = await _tx(client, auth_headers, account["id"], "10.00", status="pending")
    row = await session.get(Transaction, uuid.UUID(credit["id"]))
    row.original_description, row.description = "DIVIDENDO ACME", "Payout"
    row.description_is_rule_managed = True
    await session.commit()
    for name, link, text in (("Gone", _fixed(gone), "DIVIDENDO"), ("Kept", _fixed(bbas3), "Payout")):
        assert (await _rule(client, auth_headers, link, text=text, name=name)).status_code == 201
    assert (await client.delete(f"/api/assets/{gone_id}", headers=auth_headers)).status_code == 204

    resp = await client.patch(
        f"/api/transactions/{credit['id']}", headers=auth_headers, json={"status": "posted"},
    )

    assert resp.status_code == 200, resp.text
    [income] = await _links(session, credit)
    assert income.asset_id == holding_id
