"""Linking several credits to one holding at once (#2457)."""

import uuid
from decimal import Decimal

import pytest

from app.models.transaction import Transaction
from tests.test_asset_income import (  # noqa: F401  (fixtures)
    _asset,
    _items,
    _link,
    _put,
    _rate,
    _reimburse,
    _row,
    _token,
    _tx,
    _usd_holding,
    account,
    acme,
    beta,
)

pytestmark = pytest.mark.asyncio


async def _bulk(client, headers, asset, *credits, **extra):
    return await client.post(
        f"/api/assets/{asset.id if hasattr(asset, 'id') else asset}/income-links",
        headers=headers,
        json={"transaction_ids": [c["id"] for c in credits], "income_type": "dividend", **extra},
    )


def _counts(resp) -> tuple[int, int, int]:
    assert resp.status_code == 200, resp.text
    body = resp.json()
    return body["updated"], body["skipped"], len(body["no_rate"])


async def test_each_credit_becomes_its_own_payout(
    client, auth_headers, account, acme, test_categories,  # noqa: F811
):
    await client.post(
        f"/api/assets/{acme.id}/transactions", headers=auth_headers,
        json={"kind": "buy", "quantity": 10, "price": 20, "date": "2026-01-01"},
    )
    category = str(test_categories[0].id)
    june = await _tx(client, auth_headers, account["id"], "40.00", date="2026-06-10", category_id=category)
    july = await _tx(client, auth_headers, account["id"], "55.50", date="2026-07-10")

    # The same credit sent twice is one credit.
    assert _counts(await _bulk(client, auth_headers, acme, june, july, july)) == (2, 0, 0)

    payouts = await _items(client, auth_headers, acme)
    assert [(p["date"], Decimal(p["amount"]), Decimal(p["cash_amount"]), p["cash_transaction_id"]) for p in payouts] == [
        ("2026-07-10", Decimal("55.50"), Decimal("55.50"), july["id"]),
        ("2026-06-10", Decimal("40.00"), Decimal("40.00"), june["id"]),
    ]
    assert {(p["income_type"], Decimal(p["tax_withheld"])) for p in payouts} == {("dividend", Decimal(0))}
    kept = (await client.get(f"/api/transactions/{june['id']}", headers=auth_headers)).json()
    assert (kept["category_id"], Decimal(str(kept["amount"]))) == (category, Decimal("40"))
    holding = (await client.get(f"/api/assets/{acme.id}", headers=auth_headers)).json()
    assert (holding["units"], round(holding["average_price"], 2)) == (10, 20.00)


async def test_what_cannot_be_linked_is_skipped_and_the_rest_goes_on(
    client, auth_headers, account, acme, beta, session,  # noqa: F811
):
    good = [await _tx(client, auth_headers, account["id"], amount) for amount in (10, 20)]
    by_hand = await _tx(client, auth_headers, account["id"], 30)
    assert (await _put(client, auth_headers, by_hand, _link(beta, income_type="interest"))).status_code == 200
    debit = await _tx(client, auth_headers, account["id"], 40, "debit")
    transfer = await _row(session, acme, account, transfer_pair_id=uuid.uuid4())
    ignored = await _row(session, acme, account, is_ignored=True)
    opening = await _row(session, acme, account, source="opening_balance")
    expense = await _tx(client, auth_headers, account["id"], 100, "debit")
    paid_back = await _tx(client, auth_headers, account["id"], 50)
    resp = await _reimburse(client, auth_headers, expense, paid_back)
    assert resp.status_code == 200, resp.text
    gone = {"id": str(uuid.uuid4())}

    resp = await _bulk(
        client, auth_headers, acme,
        good[0], by_hand, debit, transfer, ignored, opening, paid_back, gone, good[1],
    )

    assert _counts(resp) == (2, 7, 0)
    linked = {p["cash_transaction_id"] for p in await _items(client, auth_headers, acme)}
    assert linked == {c["id"] for c in good}
    # The link made by hand is as it was.
    [kept] = await _items(client, auth_headers, beta)
    assert (kept["cash_transaction_id"], kept["income_type"]) == (by_hand["id"], "interest")


async def test_linking_again_changes_nothing(client, auth_headers, account, acme):  # noqa: F811
    credit = await _tx(client, auth_headers, account["id"], 10)
    assert _counts(await _bulk(client, auth_headers, acme, credit)) == (1, 0, 0)

    resp = await _bulk(client, auth_headers, acme, credit, income_type="interest", withholding_rate="15")

    assert _counts(resp) == (0, 1, 0)
    [payout] = await _items(client, auth_headers, acme)
    assert (payout["income_type"], Decimal(payout["tax_withheld"])) == ("dividend", Decimal(0))


@pytest.mark.parametrize(
    ("basis", "figures"),
    [
        # 85 / (1 - 15%) = 100; 10 / 0.85 = 11.76
        ("net", {("100.00", "15.00", "85.00"), ("11.76", "1.76", "10.00")}),
        # 85 * 15% = 12.75; 10 * 15% = 1.50
        ("gross", {("85.00", "12.75", "72.25"), ("10.00", "1.50", "8.50")}),
    ],
)
async def test_the_rate_works_out_each_credits_own_tax(
    client, auth_headers, account, acme, basis, figures,  # noqa: F811
):
    credits = [await _tx(client, auth_headers, account["id"], amount) for amount in (85, 10)]

    resp = await _bulk(client, auth_headers, acme, *credits, cash_basis=basis, withholding_rate="15")

    assert _counts(resp) == (2, 0, 0)
    payouts = await _items(client, auth_headers, acme)
    assert {(p["amount"], p["tax_withheld"], p["net_amount"]) for p in payouts} == figures
    assert {p["cash_basis"] for p in payouts} == {basis}


async def test_a_pending_credit_is_linked_as_in_the_dialog(client, auth_headers, account, acme, session):  # noqa: F811
    pending = await _row(session, acme, account, status="pending")

    assert _counts(await _bulk(client, auth_headers, acme, pending)) == (1, 0, 0)

    [payout] = await _items(client, auth_headers, acme)
    assert payout["is_received"] is False


async def test_another_currency_converts_at_each_credits_date_or_is_told_apart(
    client, auth_headers, account, session, test_user, test_workspace,  # noqa: F811
):
    from datetime import date
    from unittest.mock import patch

    from app.services import fx_rate_service

    usd = await _usd_holding(session, test_user, test_workspace)
    await _rate(session, "5", date(2026, 10, 9))
    await _rate(session, "4", date(2026, 10, 10))
    first = await _tx(client, auth_headers, account["id"], 500, date="2026-10-09")
    second = await _tx(client, auth_headers, account["id"], 500, date="2026-10-10")
    no_rate = await _tx(client, auth_headers, account["id"], 500, date="2026-10-11")
    debit = await _tx(client, auth_headers, account["id"], 500, "debit")

    real = fx_rate_service.convert_or_none

    async def _none_on_the_11th(session, amount, from_, to, day=None, **kwargs):
        if day == date(2026, 10, 11):
            return None, None
        return await real(session, amount, from_, to, day, **kwargs)

    with patch.object(fx_rate_service, "convert_or_none", _none_on_the_11th):
        resp = await _bulk(client, auth_headers, usd, first, second, no_rate, debit, withholding_rate="20")

    assert _counts(resp) == (2, 2, 1)
    assert resp.json()["no_rate"] == [no_rate["id"]]
    payouts = await _items(client, auth_headers, usd)
    assert [(p["date"], p["currency"], p["net_amount"], p["tax_withheld"]) for p in payouts] == [
        ("2026-10-10", "USD", "125.00", "31.25"),
        ("2026-10-09", "USD", "100.00", "25.00"),
    ]


async def test_a_provider_that_is_down_is_asked_a_few_times_and_before_any_lock(
    client, auth_headers, account, session, test_user, test_workspace,  # noqa: F811
):
    from unittest.mock import AsyncMock, patch

    from app.services import asset_income_service
    from app.services.fx_rate_service import reset_fx_failure_cache

    usd = await _usd_holding(session, test_user, test_workspace)
    credits = [
        await _tx(client, auth_headers, account["id"], 10, date=f"2026-10-{day:02}") for day in range(1, 9)
    ]
    events: list[str] = []
    link = asset_income_service.link_whole_credit

    async def _fetch(*_args, **_kwargs):
        events.append("fetch")
        raise RuntimeError("down")

    async def _link_whole(*args, **kwargs):
        events.append("link")
        return await link(*args, **kwargs)

    reset_fx_failure_cache()
    try:
        with (
            patch("app.services.fx_rate_service.OpenExchangeRatesProvider") as provider_class,
            patch.object(asset_income_service, "link_whole_credit", _link_whole),
        ):
            provider_class.return_value.fetch_historical = AsyncMock(side_effect=_fetch)
            provider_class.return_value.fetch_latest = AsyncMock(side_effect=_fetch)
            resp = await _bulk(client, auth_headers, usd, *credits)
    finally:
        reset_fx_failure_cache()

    assert _counts(resp) == (0, 8, 8)
    assert events == ["fetch"] * 3 + ["link"] * 8


async def test_figures_no_payout_can_hold_skip_only_their_credit(client, auth_headers, account, acme):  # noqa: F811
    huge = await _tx(client, auth_headers, account["id"], "9999999999999.99")
    credit = await _tx(client, auth_headers, account["id"], 10)

    resp = await _bulk(client, auth_headers, acme, huge, credit, withholding_rate="50")

    assert _counts(resp) == (1, 1, 0)


async def test_nothing_crosses_workspaces(
    client, auth_headers, account, acme, session, test_user, test_workspace,  # noqa: F811
):
    from app.models.workspace import Workspace

    elsewhere = Workspace(id=uuid.uuid4(), name="Other", kind="personal", created_by_user_id=test_user.id)
    session.add(elsewhere)
    await session.commit()
    own = await _tx(client, auth_headers, account["id"], 10)
    foreign = await _row(session, acme, account)
    row = await session.get(Transaction, uuid.UUID(foreign["id"]))
    row.workspace_id = elsewhere.id
    await session.commit()

    assert _counts(await _bulk(client, auth_headers, acme, own, foreign)) == (1, 1, 0)

    other = await _asset(session, test_user, test_workspace, "Other", workspace_id=elsewhere.id)
    fresh = await _tx(client, auth_headers, account["id"], 10)
    debit = await _tx(client, auth_headers, account["id"], 10, "debit")
    for chosen in (fresh, debit):
        assert (await _bulk(client, auth_headers, other, chosen)).status_code == 404


async def test_who_may_link(
    client, auth_headers, viewer_auth_headers, account, acme, session, test_user, monkeypatch,  # noqa: F811
):
    from app.core.config import get_settings
    from app.services import module_limit_service
    from app.services.module_service import ModuleId

    asset_id = str(acme.id)
    credit = await _tx(client, auth_headers, account["id"], 10)
    assert (await _bulk(client, viewer_auth_headers, acme, credit)).status_code == 403
    # A payout shows its credit's amount: as for one link, a token needs both.
    for scopes, status in (
        (("assets:write",), 403),
        (("transactions:read", "assets:read"), 403),
        (("transactions:write",), 403),
    ):
        headers = await _token(client, auth_headers, *scopes)
        assert (await _bulk(client, headers, acme, credit)).status_code == status, scopes
    assert await _items(client, auth_headers, acme) == []
    both = await _token(client, auth_headers, "transactions:read", "assets:write")
    assert _counts(await _bulk(client, both, acme, credit)) == (1, 0, 0)

    monkeypatch.setattr(get_settings(), "managed_instance", True)
    await module_limit_service.set_limit(
        session, test_user.id, [m.value for m in ModuleId if m is not ModuleId.ASSETS],
    )
    await session.commit()
    session.expire_all()
    off = await _bulk(client, auth_headers, asset_id, credit)
    assert off.status_code == 404, off.text


@pytest.mark.parametrize(
    "bad",
    [
        {"transaction_ids": []},
        {"transaction_ids": [str(uuid.uuid4()) for _ in range(501)]},
        {"withholding_rate": "0"},
        {"withholding_rate": "100"},
        {"income_type": "salary"},
    ],
)
async def test_a_request_out_of_bounds_is_refused(client, auth_headers, acme, bad):  # noqa: F811
    assert (await _bulk(client, auth_headers, acme, {"id": str(uuid.uuid4())}, **bad)).status_code == 422
