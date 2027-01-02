"""End-to-end-ish tests for transaction CRUD with splits attached."""

import pytest
from httpx import AsyncClient


async def _create_account(client: AsyncClient, auth_headers, name="Wallet") -> dict:
    resp = await client.post(
        "/api/accounts",
        headers=auth_headers,
        json={
            "name": name,
            "type": "checking",
            "balance": 0,
            "currency": "USD",
        },
    )
    assert resp.status_code in (200, 201), resp.text
    return resp.json()


async def _create_group_with_members(client, auth_headers, *names):
    g = (
        await client.post(
            "/api/groups",
            headers=auth_headers,
            json={"name": f"Trip-{names[0]}", "kind": "social", "default_currency": "USD"},
        )
    ).json()
    members = []
    for n in names:
        m = (
            await client.post(
                f"/api/groups/{g['id']}/members",
                headers=auth_headers,
                json={"name": n, "is_self": n == names[0]},
            )
        ).json()
        members.append(m)
    return g, members


@pytest.mark.asyncio
async def test_create_transaction_with_equal_split(client, auth_headers, test_user):
    account = await _create_account(client, auth_headers)
    _, members = await _create_group_with_members(client, auth_headers, "Me", "A", "B")

    resp = await client.post(
        "/api/transactions",
        headers=auth_headers,
        json={
            "account_id": account["id"],
            "description": "Dinner",
            "amount": 99,
            "date": "2026-04-28",
            "type": "debit",
            "currency": "USD",
            "splits": {
                "share_type": "equal",
                "splits": [{"group_member_id": m["id"]} for m in members],
            },
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    splits = body["splits"]
    assert len(splits) == 3
    total = sum(float(s["share_amount"]) for s in splits)
    assert abs(total - 99.0) < 0.01


@pytest.mark.asyncio
async def test_update_transaction_replaces_splits(client, auth_headers, test_user):
    account = await _create_account(client, auth_headers)
    _, members = await _create_group_with_members(client, auth_headers, "Me", "A", "B")

    create = await client.post(
        "/api/transactions",
        headers=auth_headers,
        json={
            "account_id": account["id"],
            "description": "X",
            "amount": 60,
            "date": "2026-04-28",
            "type": "debit",
            "currency": "USD",
            "splits": {
                "share_type": "equal",
                "splits": [{"group_member_id": m["id"]} for m in members],
            },
        },
    )
    tx_id = create.json()["id"]

    update = await client.patch(
        f"/api/transactions/{tx_id}",
        headers=auth_headers,
        json={
            "splits": {
                "share_type": "exact",
                "splits": [
                    {"group_member_id": members[0]["id"], "share_amount": "20.00"},
                    {"group_member_id": members[1]["id"], "share_amount": "40.00"},
                ],
            }
        },
    )
    assert update.status_code == 200, update.text
    splits = update.json()["splits"]
    assert len(splits) == 2
    by_member = {s["group_member_id"]: float(s["share_amount"]) for s in splits}
    assert by_member[members[0]["id"]] == 20.0
    assert by_member[members[1]["id"]] == 40.0


@pytest.mark.asyncio
async def test_split_validation_bubbles_400(client, auth_headers, test_user):
    account = await _create_account(client, auth_headers)
    _, members = await _create_group_with_members(client, auth_headers, "Me", "A")

    resp = await client.post(
        "/api/transactions",
        headers=auth_headers,
        json={
            "account_id": account["id"],
            "description": "Bad",
            "amount": 100,
            "date": "2026-04-28",
            "type": "debit",
            "currency": "USD",
            "splits": {
                "share_type": "exact",
                "splits": [
                    {"group_member_id": members[0]["id"], "share_amount": "30.00"},
                    {"group_member_id": members[1]["id"], "share_amount": "30.00"},
                ],
            },
        },
    )
    # ValueError from split_service -> 400 via FastAPI handler
    # (depends on the API layer's existing exception mapping; if it
    # surfaces as 500 that means the handler is missing — flag it).
    assert resp.status_code in (400, 422), resp.text


@pytest.mark.asyncio
async def test_create_rejects_percent_under_100(client, auth_headers, test_user):
    account = await _create_account(client, auth_headers)
    _, members = await _create_group_with_members(client, auth_headers, "Me", "A")

    resp = await client.post(
        "/api/transactions",
        headers=auth_headers,
        json={
            "account_id": account["id"],
            "description": "Bad-pct",
            "amount": 100,
            "date": "2026-04-28",
            "type": "debit",
            "currency": "USD",
            "splits": {
                "share_type": "percent",
                "splits": [
                    {"group_member_id": members[0]["id"], "share_pct": "60"},
                    {"group_member_id": members[1]["id"], "share_pct": "30"},
                ],
            },
        },
    )
    assert resp.status_code == 400, resp.text
    assert "100" in resp.json()["detail"]


@pytest.mark.asyncio
async def test_create_rejects_percent_over_100(client, auth_headers, test_user):
    account = await _create_account(client, auth_headers)
    _, members = await _create_group_with_members(client, auth_headers, "Me", "A")

    resp = await client.post(
        "/api/transactions",
        headers=auth_headers,
        json={
            "account_id": account["id"],
            "description": "Bad-pct-over",
            "amount": 100,
            "date": "2026-04-28",
            "type": "debit",
            "currency": "USD",
            "splits": {
                "share_type": "percent",
                "splits": [
                    {"group_member_id": members[0]["id"], "share_pct": "60"},
                    {"group_member_id": members[1]["id"], "share_pct": "50"},
                ],
            },
        },
    )
    assert resp.status_code == 400, resp.text


@pytest.mark.asyncio
async def test_create_rejects_exact_under_total(client, auth_headers, test_user):
    account = await _create_account(client, auth_headers)
    _, members = await _create_group_with_members(client, auth_headers, "Me", "A", "B")

    resp = await client.post(
        "/api/transactions",
        headers=auth_headers,
        json={
            "account_id": account["id"],
            "description": "Bad-exact",
            "amount": 90,
            "date": "2026-04-28",
            "type": "debit",
            "currency": "USD",
            "splits": {
                "share_type": "exact",
                "splits": [
                    {"group_member_id": members[0]["id"], "share_amount": "30.00"},
                    {"group_member_id": members[1]["id"], "share_amount": "30.00"},
                ],
            },
        },
    )
    assert resp.status_code == 400, resp.text


@pytest.mark.asyncio
async def test_update_rejects_invalid_splits_and_keeps_old(
    client, auth_headers, test_user
):
    """A failed split update must leave the transaction intact (no
    half-applied state) and keep the previous splits."""
    account = await _create_account(client, auth_headers)
    _, members = await _create_group_with_members(client, auth_headers, "Me", "A", "B")

    create = await client.post(
        "/api/transactions",
        headers=auth_headers,
        json={
            "account_id": account["id"],
            "description": "Initial",
            "amount": 90,
            "date": "2026-04-28",
            "type": "debit",
            "currency": "USD",
            "splits": {
                "share_type": "equal",
                "splits": [{"group_member_id": m["id"]} for m in members],
            },
        },
    )
    tx_id = create.json()["id"]
    original_splits = create.json()["splits"]

    bad = await client.patch(
        f"/api/transactions/{tx_id}",
        headers=auth_headers,
        json={
            "splits": {
                "share_type": "percent",
                "splits": [
                    {"group_member_id": members[0]["id"], "share_pct": "20"},
                    {"group_member_id": members[1]["id"], "share_pct": "30"},
                ],
            }
        },
    )
    assert bad.status_code == 400, bad.text

    after = await client.get(f"/api/transactions/{tx_id}", headers=auth_headers)
    assert after.status_code == 200
    assert len(after.json()["splits"]) == len(original_splits)


@pytest.mark.asyncio
async def test_balances_reflect_splits(client, auth_headers, test_user):
    account = await _create_account(client, auth_headers)
    group, members = await _create_group_with_members(client, auth_headers, "Me", "A", "B")
    me, a, b = members

    await client.post(
        "/api/transactions",
        headers=auth_headers,
        json={
            "account_id": account["id"],
            "description": "Drinks",
            "amount": 60,
            "date": "2026-04-28",
            "type": "debit",
            "currency": "USD",
            "splits": {
                "share_type": "equal",
                "splits": [
                    {"group_member_id": me["id"]},
                    {"group_member_id": a["id"]},
                    {"group_member_id": b["id"]},
                ],
            },
        },
    )

    resp = await client.get(f"/api/groups/{group['id']}/balances", headers=auth_headers)
    assert resp.status_code == 200
    body = resp.json()
    by_member = {ln["member_id"]: float(ln["amount"]) for ln in body["lines"]}
    # 60 / 3 = 20 each non-self share
    assert by_member.get(a["id"]) == 20.0
    assert by_member.get(b["id"]) == 20.0


async def _split_tx(client, auth_headers, account, members, amount, splits_payload):
    resp = await client.post(
        "/api/transactions",
        headers=auth_headers,
        json={
            "account_id": account["id"],
            "description": "Dinner",
            "amount": amount,
            "date": "2026-04-28",
            "type": "debit",
            "currency": "USD",
            "splits": splits_payload,
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _shares(body) -> dict[str, str]:
    return {s["group_member_id"]: s["share_amount"] for s in body["splits"]}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("new_amount", "expected"),
    [(30, ["15.00", "15.00"]), ("0.01", ["0.00", "0.01"]), ("45.01", ["22.50", "22.51"])],
)
async def test_amount_only_patch_redivides_equal_split(
    client, auth_headers, test_user, new_amount, expected
):
    """A PATCH with only a new amount divides an equal split again:
    the old shares used to stay, larger than the row itself."""
    account = await _create_account(client, auth_headers)
    _, members = await _create_group_with_members(client, auth_headers, "Me", "A")
    tx = await _split_tx(
        client, auth_headers, account, members, 90,
        {"share_type": "equal", "splits": [{"group_member_id": m["id"]} for m in members]},
    )

    resp = await client.patch(
        f"/api/transactions/{tx['id']}", headers=auth_headers, json={"amount": new_amount}
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    shares = _shares(body)
    assert sorted(shares.values()) == expected
    assert all(s["share_type"] == "equal" for s in body["splits"])
    # The list footer counts the owner's own share, never a negative expense.
    listing = (
        await client.get("/api/transactions", headers=auth_headers, params={"q": "Dinner"})
    ).json()
    assert listing["summary"]["expense"] == float(shares[members[0]["id"]])


@pytest.mark.asyncio
async def test_amount_only_patch_redivides_percent_split(client, auth_headers, test_user):
    account = await _create_account(client, auth_headers)
    _, members = await _create_group_with_members(client, auth_headers, "Me", "A")
    tx = await _split_tx(
        client, auth_headers, account, members, 100,
        {
            "share_type": "percent",
            "splits": [
                {"group_member_id": members[0]["id"], "share_pct": "25"},
                {"group_member_id": members[1]["id"], "share_pct": "75"},
            ],
        },
    )

    resp = await client.patch(
        f"/api/transactions/{tx['id']}", headers=auth_headers, json={"amount": 40}
    )
    assert resp.status_code == 200, resp.text
    shares = _shares(resp.json())
    assert shares[members[0]["id"]] == "10.00"
    assert shares[members[1]["id"]] == "30.00"


@pytest.mark.asyncio
@pytest.mark.parametrize("new_amount", [30, 100])
async def test_amount_only_patch_refuses_exact_split_that_no_longer_adds_up(
    client, auth_headers, test_user, new_amount
):
    """Typed shares can't be guessed for a new amount: the edit is refused
    and the row keeps its amount and its shares."""
    account = await _create_account(client, auth_headers)
    _, members = await _create_group_with_members(client, auth_headers, "Me", "A")
    tx = await _split_tx(
        client, auth_headers, account, members, 90,
        {
            "share_type": "exact",
            "splits": [
                {"group_member_id": members[0]["id"], "share_amount": "60.00"},
                {"group_member_id": members[1]["id"], "share_amount": "30.00"},
            ],
        },
    )

    resp = await client.patch(
        f"/api/transactions/{tx['id']}", headers=auth_headers, json={"amount": new_amount}
    )
    assert resp.status_code == 400, resp.text
    assert "sum to the transaction amount" in resp.json()["detail"]

    after = (
        await client.get(f"/api/transactions/{tx['id']}", headers=auth_headers)
    ).json()
    assert after["amount"] in ("90.00", "90", 90)
    assert _shares(after) == {members[0]["id"]: "60.00", members[1]["id"]: "30.00"}


@pytest.mark.asyncio
async def test_amount_patch_with_same_value_keeps_exact_split(client, auth_headers, test_user):
    account = await _create_account(client, auth_headers)
    _, members = await _create_group_with_members(client, auth_headers, "Me", "A")
    tx = await _split_tx(
        client, auth_headers, account, members, 90,
        {
            "share_type": "exact",
            "splits": [
                {"group_member_id": members[0]["id"], "share_amount": "60.00"},
                {"group_member_id": members[1]["id"], "share_amount": "30.00"},
            ],
        },
    )
    resp = await client.patch(
        f"/api/transactions/{tx['id']}", headers=auth_headers, json={"amount": 90, "notes": "x"}
    )
    assert resp.status_code == 200, resp.text
    assert _shares(resp.json()) == {members[0]["id"]: "60.00", members[1]["id"]: "30.00"}


@pytest.mark.asyncio
async def test_amount_patch_with_splits_uses_the_sent_splits(client, auth_headers, test_user):
    account = await _create_account(client, auth_headers)
    _, members = await _create_group_with_members(client, auth_headers, "Me", "A")
    tx = await _split_tx(
        client, auth_headers, account, members, 90,
        {"share_type": "equal", "splits": [{"group_member_id": m["id"]} for m in members]},
    )
    resp = await client.patch(
        f"/api/transactions/{tx['id']}",
        headers=auth_headers,
        json={
            "amount": 30,
            "splits": {
                "share_type": "exact",
                "splits": [
                    {"group_member_id": members[0]["id"], "share_amount": "10.00"},
                    {"group_member_id": members[1]["id"], "share_amount": "20.00"},
                ],
            },
        },
    )
    assert resp.status_code == 200, resp.text
    assert _shares(resp.json()) == {members[0]["id"]: "10.00", members[1]["id"]: "20.00"}


@pytest.mark.asyncio
async def test_amount_only_patch_redivides_percent_split_rounded_on_storage(
    client, auth_headers, test_user
):
    """Percentages are stored with two decimals, so 33.333/33.333/33.334
    comes back as 33.33 each. A new amount still divides them again
    instead of refusing them for not adding up to 100."""
    account = await _create_account(client, auth_headers)
    _, members = await _create_group_with_members(client, auth_headers, "Me", "A", "B")
    tx = await _split_tx(
        client, auth_headers, account, members, 90,
        {
            "share_type": "percent",
            "splits": [
                {"group_member_id": m["id"], "share_pct": pct}
                for m, pct in zip(members, ("33.333", "33.333", "33.334"))
            ],
        },
    )

    resp = await client.patch(
        f"/api/transactions/{tx['id']}", headers=auth_headers, json={"amount": 30}
    )
    assert resp.status_code == 200, resp.text
    assert sorted(_shares(resp.json()).values()) == ["10.00", "10.00", "10.00"]


@pytest.mark.asyncio
async def test_amount_only_patch_keeps_percent_shares_nonnegative(
    client, auth_headers, test_user
):
    """Four 25% shares of 0.02: the shares rounded up can't leave the last
    one owing a negative cent."""
    account = await _create_account(client, auth_headers)
    _, members = await _create_group_with_members(client, auth_headers, "Me", "A", "B", "C")
    tx = await _split_tx(
        client, auth_headers, account, members, 100,
        {
            "share_type": "percent",
            "splits": [{"group_member_id": m["id"], "share_pct": "25"} for m in members],
        },
    )

    resp = await client.patch(
        f"/api/transactions/{tx['id']}", headers=auth_headers, json={"amount": "0.02"}
    )
    assert resp.status_code == 200, resp.text
    shares = [float(v) for v in _shares(resp.json()).values()]
    assert all(share >= 0 for share in shares)
    assert round(sum(shares), 2) == 0.02


@pytest.mark.asyncio
async def test_refused_amount_edit_stores_nothing_when_a_rate_was_fetched(
    client, auth_headers, test_user, test_categories
):
    """A foreign row fetches a rate while it is stamped. That fetch used to
    commit the new amount before a later refusal, so the shares stayed on
    the old amount and a retry with the same amount no longer moved them."""
    account = await _create_account(client, auth_headers)
    _, members = await _create_group_with_members(client, auth_headers, "Me", "A")
    tx = await _split_tx(
        client, auth_headers, account, members, 90,
        {"share_type": "equal", "splits": [{"group_member_id": m["id"]} for m in members]},
    )

    # Category lines on a row split among people are refused after the
    # columns are written.
    resp = await client.patch(
        f"/api/transactions/{tx['id']}",
        headers=auth_headers,
        json={
            "amount": 30,
            "category_lines": {
                "share_type": "exact",
                "lines": [{"category_id": str(test_categories[0].id), "amount": "30"}],
            },
        },
    )
    assert resp.status_code == 400, resp.text
    after = (await client.get(f"/api/transactions/{tx['id']}", headers=auth_headers)).json()
    assert after["amount"] in ("90.00", "90", 90)
    assert sorted(_shares(after).values()) == ["45.00", "45.00"]

    resp = await client.patch(
        f"/api/transactions/{tx['id']}", headers=auth_headers, json={"amount": 30}
    )
    assert resp.status_code == 200, resp.text
    assert sorted(_shares(resp.json()).values()) == ["15.00", "15.00"]


async def _split_transfer(client, auth_headers, members, splits_payload):
    """A 90 transfer whose receiving leg is split among people."""
    source = await _create_account(client, auth_headers, "Checking")
    target = await _create_account(client, auth_headers, "Savings")
    resp = await client.post(
        "/api/transactions/transfer",
        headers=auth_headers,
        json={
            "from_account_id": source["id"],
            "to_account_id": target["id"],
            "amount": 90,
            "date": "2026-04-28",
            "description": "Move",
        },
    )
    assert resp.status_code == 201, resp.text
    debit, credit = resp.json()["debit"], resp.json()["credit"]
    resp = await client.patch(
        f"/api/transactions/{credit['id']}",
        headers=auth_headers,
        json={"splits": splits_payload},
    )
    assert resp.status_code == 200, resp.text
    return debit, credit


@pytest.mark.asyncio
async def test_amount_edit_redivides_the_other_transfer_legs_split(
    client, auth_headers, test_user
):
    _, members = await _create_group_with_members(client, auth_headers, "Me", "A")
    debit, credit = await _split_transfer(
        client, auth_headers, members,
        {"share_type": "equal", "splits": [{"group_member_id": m["id"]} for m in members]},
    )

    resp = await client.patch(
        f"/api/transactions/{debit['id']}",
        headers=auth_headers,
        json={"amount": 30, "apply_to_transfer_pair": True},
    )
    assert resp.status_code == 200, resp.text
    other = (await client.get(f"/api/transactions/{credit['id']}", headers=auth_headers)).json()
    assert other["amount"] in ("30.00", "30", 30)
    assert sorted(_shares(other).values()) == ["15.00", "15.00"]


@pytest.mark.asyncio
async def test_amount_edit_refuses_typed_split_on_the_other_transfer_leg(
    client, auth_headers, test_user
):
    _, members = await _create_group_with_members(client, auth_headers, "Me", "A")
    debit, credit = await _split_transfer(
        client, auth_headers, members,
        {
            "share_type": "exact",
            "splits": [
                {"group_member_id": members[0]["id"], "share_amount": "60.00"},
                {"group_member_id": members[1]["id"], "share_amount": "30.00"},
            ],
        },
    )

    resp = await client.patch(
        f"/api/transactions/{debit['id']}",
        headers=auth_headers,
        json={"amount": 30, "apply_to_transfer_pair": True},
    )
    assert resp.status_code == 400, resp.text
    assert "sum to the transaction amount" in resp.json()["detail"]
    for leg in (debit, credit):
        after = (await client.get(f"/api/transactions/{leg['id']}", headers=auth_headers)).json()
        assert after["amount"] in ("90.00", "90", 90)
    other = (await client.get(f"/api/transactions/{credit['id']}", headers=auth_headers)).json()
    assert _shares(other) == {members[0]["id"]: "60.00", members[1]["id"]: "30.00"}
