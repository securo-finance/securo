"""End-to-end tests for the 'shared transactions become first-class
in the linked member's ledger' design:

  - Shared rows show up in /api/transactions for the linked member.
  - The viewer sees their share, not the parent's full amount.
  - Settlement-created debits are excluded from spending reports.
  - Owner doesn't see duplicates (they own the parent).
"""

import uuid

import pytest
from httpx import AsyncClient

from app.models.transaction import Transaction


async def _register(client: AsyncClient, email: str, password: str) -> dict:
    resp = await client.post(
        "/api/auth/register",
        json={"email": email, "password": password},
    )
    assert resp.status_code in (200, 201), resp.text
    return resp.json()


async def _login(client: AsyncClient, email: str, password: str) -> dict:
    resp = await client.post(
        "/api/auth/login",
        data={"username": email, "password": password},
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


async def _create_account(client, headers, name="Wallet", balance=0):
    resp = await client.post(
        "/api/accounts",
        headers=headers,
        json={
            "name": name,
            "type": "checking",
            "balance": balance,
            "currency": "USD",
        },
    )
    assert resp.status_code in (200, 201), resp.text
    return resp.json()


async def _create_group_with_self_and_friend(
    client, owner_headers, friend_email
):
    g = (
        await client.post(
            "/api/groups",
            headers=owner_headers,
            json={"name": "Trip", "kind": "social", "default_currency": "USD"},
        )
    ).json()
    me = (
        await client.post(
            f"/api/groups/{g['id']}/members",
            headers=owner_headers,
            json={"name": "Me", "is_self": True},
        )
    ).json()
    friend = (
        await client.post(
            f"/api/groups/{g['id']}/members",
            headers=owner_headers,
            json={"name": "Friend", "email": friend_email},
        )
    ).json()
    return g, me, friend


@pytest.mark.asyncio
async def test_linked_member_sees_shared_transaction_in_their_list(
    client, auth_headers, test_user
):
    # Owner = the existing test_user.
    # Friend = a freshly registered user we'll link.
    friend_email = "shared-tx-friend@example.com"
    await _register(client, friend_email, "friendpassword12")
    friend_headers = await _login(client, friend_email, "friendpassword12")

    account = await _create_account(client, auth_headers, balance=100)
    group, me_member, friend_member = await _create_group_with_self_and_friend(
        client, auth_headers, friend_email
    )
    pocket = await client.post(
        "/api/goals",
        headers=auth_headers,
        json={
            "name": "Concert fund",
            "target_amount": 100,
            "tracking_type": "pocket",
            "account_id": account["id"],
            "initial_allocation": 50,
        },
    )
    assert pocket.status_code == 201, pocket.text

    # Owner creates a $90 expense split equally with the friend.
    resp = await client.post(
        "/api/transactions",
        headers=auth_headers,
        json={
            "account_id": account["id"],
            "description": "Concert Tickets",
            "amount": 90,
            "date": "2026-04-28",
            "type": "debit",
            "currency": "USD",
            "goal_allocations": [
                {"goal_id": pocket.json()["id"], "amount": 25}
            ],
            "splits": {
                "share_type": "equal",
                "splits": [
                    {"group_member_id": me_member["id"]},
                    {"group_member_id": friend_member["id"]},
                ],
            },
        },
    )
    assert resp.status_code == 201
    assert len(resp.json()["goal_allocations"]) == 1

    # Friend's list should now include the shared transaction with
    # viewer_share = 45 and is_shared = True.
    list_resp = await client.get("/api/transactions", headers=friend_headers)
    assert list_resp.status_code == 200
    items = list_resp.json()["items"]
    shared = [t for t in items if t.get("is_shared")]
    assert len(shared) == 1
    assert shared[0]["description"] == "Concert Tickets"
    assert float(shared[0]["viewer_share"]) == 45.0
    assert shared[0]["group_id"] == group["id"]
    assert shared[0]["goal_allocations"] == []

    # The group's own transaction list must redact the owner's Pocket too,
    # while the owner still sees their allocation there.
    friend_group = await client.get(
        f"/api/groups/{group['id']}/transactions", headers=friend_headers
    )
    assert friend_group.status_code == 200, friend_group.text
    [friend_row] = friend_group.json()
    assert friend_row["is_shared"] is True
    assert friend_row["goal_allocations"] == []
    owner_group = await client.get(
        f"/api/groups/{group['id']}/transactions", headers=auth_headers
    )
    [owner_row] = owner_group.json()
    assert owner_row["is_shared"] is False
    assert len(owner_row["goal_allocations"]) == 1


@pytest.mark.asyncio
async def test_linked_member_of_source_workspace_sees_pocket_assignments(
    client, auth_headers, session, test_workspace
):
    """A split member who also belongs to the workspace keeps its Pocket badges."""
    import uuid

    from app.models.workspace import WorkspaceMember

    friend_email = "shared-tx-coworker@example.com"
    friend = await _register(client, friend_email, "friendpassword12")
    friend_headers = await _login(client, friend_email, "friendpassword12")
    session.add(
        WorkspaceMember(
            workspace_id=test_workspace.id, user_id=uuid.UUID(friend["id"]), role="viewer"
        )
    )
    await session.commit()

    account = await _create_account(client, auth_headers, balance=100)
    _, me_member, friend_member = await _create_group_with_self_and_friend(
        client, auth_headers, friend_email
    )
    pocket = await client.post(
        "/api/goals",
        headers=auth_headers,
        json={
            "name": "Concert fund",
            "target_amount": 100,
            "tracking_type": "pocket",
            "account_id": account["id"],
            "initial_allocation": 50,
        },
    )
    assert pocket.status_code == 201, pocket.text
    resp = await client.post(
        "/api/transactions",
        headers=auth_headers,
        json={
            "account_id": account["id"],
            "description": "Concert Tickets",
            "amount": 90,
            "date": "2026-04-28",
            "type": "debit",
            "currency": "USD",
            "goal_allocations": [{"goal_id": pocket.json()["id"], "amount": 25}],
            "splits": {
                "share_type": "equal",
                "splits": [
                    {"group_member_id": me_member["id"]},
                    {"group_member_id": friend_member["id"]},
                ],
            },
        },
    )
    assert resp.status_code == 201, resp.text

    in_source = await client.get(
        "/api/transactions",
        headers={**friend_headers, "X-Workspace-Id": str(test_workspace.id)},
    )
    assert in_source.status_code == 200, in_source.text
    [row] = [t for t in in_source.json()["items"] if t["description"] == "Concert Tickets"]
    assert row["is_shared"] is True
    assert [a["goal_id"] for a in row["goal_allocations"]] == [pocket.json()["id"]]


@pytest.mark.asyncio
async def test_owner_does_not_see_shared_duplicate(client, auth_headers, test_user):
    """Owners see their own transaction once, never tagged as shared."""
    friend_email = "shared-tx-owner-test@example.com"
    await _register(client, friend_email, "friendpassword12")

    account = await _create_account(client, auth_headers)
    _, me, friend = await _create_group_with_self_and_friend(
        client, auth_headers, friend_email
    )

    await client.post(
        "/api/transactions",
        headers=auth_headers,
        json={
            "account_id": account["id"],
            "description": "Dinner",
            "amount": 60,
            "date": "2026-04-28",
            "type": "debit",
            "currency": "USD",
            "splits": {
                "share_type": "equal",
                "splits": [
                    {"group_member_id": me["id"]},
                    {"group_member_id": friend["id"]},
                ],
            },
        },
    )

    list_resp = await client.get("/api/transactions", headers=auth_headers)
    rows = list_resp.json()["items"]
    dinner_rows = [r for r in rows if r["description"] == "Dinner"]
    assert len(dinner_rows) == 1
    assert dinner_rows[0]["is_shared"] is False
    # viewer_share is also populated for the owner (= their own split
    # share), so the UI can render "your share" alongside the full
    # parent amount. is_shared stays False — no duplicate row.
    assert float(dinner_rows[0]["viewer_share"]) == 30.0


@pytest.mark.asyncio
async def test_owner_viewer_share_null_when_owner_not_in_splits(
    client, auth_headers, test_user
):
    """If the owner paid for others without including themselves in the
    split (e.g. covering a friend's expense), viewer_share stays None
    so the UI doesn't render a misleading 'your share: $0' line."""
    friend_email = "owner-not-in-splits@example.com"
    await _register(client, friend_email, "friendpassword12")

    account = await _create_account(client, auth_headers)
    _, _me, friend = await _create_group_with_self_and_friend(
        client, auth_headers, friend_email
    )

    await client.post(
        "/api/transactions",
        headers=auth_headers,
        json={
            "account_id": account["id"],
            "description": "Gift",
            "amount": 40,
            "date": "2026-04-28",
            "type": "debit",
            "currency": "USD",
            # Owner pays but only the friend is in the split (owner is
            # covering the friend's whole share — common gift / loan case).
            "splits": {
                "share_type": "equal",
                "splits": [{"group_member_id": friend["id"]}],
            },
        },
    )

    list_resp = await client.get("/api/transactions", headers=auth_headers)
    rows = list_resp.json()["items"]
    gift_rows = [r for r in rows if r["description"] == "Gift"]
    assert len(gift_rows) == 1
    assert gift_rows[0]["is_shared"] is False
    assert gift_rows[0]["viewer_share"] is None


@pytest.mark.asyncio
async def test_settlement_with_account_id_creates_settlement_source_tx(
    client, auth_headers, test_user
):
    """When the payer settles via account_id, the auto-created tx is
    tagged source='settlement' so reports don't double-count it."""
    friend_email = "settlement-source-test@example.com"
    await _register(client, friend_email, "friendpassword12")
    friend_headers = await _login(client, friend_email, "friendpassword12")

    account = await _create_account(client, auth_headers)
    group, me, friend = await _create_group_with_self_and_friend(
        client, auth_headers, friend_email
    )

    # Owner pays $100, splits equally — friend ends up owing $50.
    await client.post(
        "/api/transactions",
        headers=auth_headers,
        json={
            "account_id": account["id"],
            "description": "Show",
            "amount": 100,
            "date": "2026-04-28",
            "type": "debit",
            "currency": "USD",
            "splits": {
                "share_type": "equal",
                "splits": [
                    {"group_member_id": me["id"]},
                    {"group_member_id": friend["id"]},
                ],
            },
        },
    )

    # Friend creates their own account and settles their $50 debt with
    # the optional account_id flow → backend creates a debit tx in
    # their account, tagged source='settlement'.
    friend_account = await _create_account(client, friend_headers, name="Friend's wallet")
    settle_resp = await client.post(
        f"/api/groups/{group['id']}/settlements",
        headers=friend_headers,
        json={
            "from_member_id": friend["id"],
            "to_member_id": me["id"],
            "amount": "50.00",
            "currency": "USD",
            "date": "2026-04-29",
            "account_id": friend_account["id"],
        },
    )
    assert settle_resp.status_code == 201, settle_resp.text
    settlement = settle_resp.json()
    assert settlement["transaction_id"] is not None

    # Friend's transaction list now has TWO rows: the shared $50
    # share (Show) and the settlement debit ($50). Total spending
    # reports must NOT count both — settlement.source filters it out.
    list_resp = await client.get("/api/transactions", headers=friend_headers)
    rows = list_resp.json()["items"]
    settlement_rows = [r for r in rows if r["id"] == settlement["transaction_id"]]
    assert len(settlement_rows) == 1
    assert settlement_rows[0]["source"] == "settlement"

    # The shared row is still present with viewer_share = 50.
    shared_rows = [r for r in rows if r.get("is_shared")]
    assert len(shared_rows) == 1
    assert float(shared_rows[0]["viewer_share"]) == 50.0


@pytest.mark.asyncio
async def test_group_filter_still_works_for_linked_member(
    client, auth_headers, test_user
):
    """Sanity: the group_id filter on /transactions still scopes to
    the group's transactions for a linked member."""
    friend_email = "group-filter-shared@example.com"
    await _register(client, friend_email, "friendpassword12")
    friend_headers = await _login(client, friend_email, "friendpassword12")

    account = await _create_account(client, auth_headers)
    group, me, friend = await _create_group_with_self_and_friend(
        client, auth_headers, friend_email
    )
    await client.post(
        "/api/transactions",
        headers=auth_headers,
        json={
            "account_id": account["id"],
            "description": "Brunch",
            "amount": 40,
            "date": "2026-04-28",
            "type": "debit",
            "currency": "USD",
            "splits": {
                "share_type": "equal",
                "splits": [
                    {"group_member_id": me["id"]},
                    {"group_member_id": friend["id"]},
                ],
            },
        },
    )

    resp = await client.get(
        "/api/transactions",
        headers=friend_headers,
        params={"group_id": group["id"]},
    )
    assert resp.status_code == 200
    rows = resp.json()["items"]
    assert {r["description"] for r in rows} == {"Brunch"}


@pytest.mark.asyncio
async def test_linked_member_does_not_see_owner_card_ending(
    client, auth_headers, test_user, session
):
    friend_email = "shared-card-friend@example.com"
    await _register(client, friend_email, "friendpassword12")
    friend_headers = await _login(client, friend_email, "friendpassword12")

    account = await _create_account(client, auth_headers)
    _, me_member, friend_member = await _create_group_with_self_and_friend(
        client, auth_headers, friend_email
    )
    resp = await client.post(
        "/api/transactions",
        headers=auth_headers,
        json={
            "account_id": account["id"],
            "description": "Dinner",
            "amount": 60,
            "date": "2026-04-28",
            "type": "debit",
            "currency": "USD",
            "splits": {
                "share_type": "equal",
                "splits": [
                    {"group_member_id": me_member["id"]},
                    {"group_member_id": friend_member["id"]},
                ],
            },
        },
    )
    assert resp.status_code == 201
    tx_id = uuid.UUID(resp.json()["id"])
    tx = await session.get(Transaction, tx_id)
    assert tx is not None
    tx.card_masked_number = "8172"
    await session.commit()

    friend_items = (await client.get("/api/transactions", headers=friend_headers)).json()["items"]
    shared = [t for t in friend_items if t.get("is_shared")]
    assert len(shared) == 1
    assert shared[0]["card_masked_number"] is None

    # Hiding it from the friend never touches the owner's row.
    owner_items = (await client.get("/api/transactions", headers=auth_headers)).json()["items"]
    owner_row = next(t for t in owner_items if t["id"] == str(tx_id))
    assert owner_row["card_masked_number"] == "8172"


@pytest.mark.asyncio
async def test_linked_member_does_not_see_or_filter_by_owner_flag(
    client, auth_headers, test_user, session
):
    """A flag and its reminder note belong to the workspace that set them."""
    friend_email = "shared-flag-friend@example.com"
    await _register(client, friend_email, "friendpassword12")
    friend_headers = await _login(client, friend_email, "friendpassword12")

    account = await _create_account(client, auth_headers)
    _, me_member, friend_member = await _create_group_with_self_and_friend(
        client, auth_headers, friend_email
    )
    resp = await client.post(
        "/api/transactions",
        headers=auth_headers,
        json={
            "account_id": account["id"],
            "description": "Dinner",
            "amount": 60,
            "date": "2026-04-28",
            "type": "debit",
            "currency": "USD",
            "splits": {
                "share_type": "equal",
                "splits": [
                    {"group_member_id": me_member["id"]},
                    {"group_member_id": friend_member["id"]},
                ],
            },
        },
    )
    assert resp.status_code == 201
    tx_id = resp.json()["id"]
    flagged = await client.patch(
        f"/api/transactions/{tx_id}",
        headers=auth_headers,
        json={"is_flagged": True, "flag_note": "ask for the receipt", "flag_due_date": "2026-05-05"},
    )
    assert flagged.json()["is_flagged"] is True

    friend_items = (await client.get("/api/transactions", headers=friend_headers)).json()["items"]
    shared = [t for t in friend_items if t.get("is_shared")]
    assert len(shared) == 1
    assert shared[0]["is_flagged"] is False
    assert shared[0]["flag_note"] is None
    assert shared[0]["flag_due_date"] is None

    friend_flagged = await client.get("/api/transactions?flagged=true", headers=friend_headers)
    assert friend_flagged.json()["total"] == 0
    summary = await client.get("/api/transactions/flagged-summary", headers=friend_headers)
    assert summary.json()["flagged"] == 0

    owner_items = (await client.get("/api/transactions", headers=auth_headers)).json()["items"]
    owner_row = next(t for t in owner_items if t["id"] == tx_id)
    assert owner_row["flag_note"] == "ask for the receipt"


@pytest.mark.asyncio
async def test_owner_hiding_a_shared_row_keeps_it_on_the_members_dashboard(
    client, auth_headers, test_user, session
):
    """Hide from dashboard belongs to the workspace that set it (#2056)."""
    friend_email = "shared-hide-friend@example.com"
    await _register(client, friend_email, "friendpassword12")
    friend_headers = await _login(client, friend_email, "friendpassword12")

    account = await _create_account(client, auth_headers)
    _, me_member, friend_member = await _create_group_with_self_and_friend(
        client, auth_headers, friend_email
    )
    resp = await client.post(
        "/api/transactions",
        headers=auth_headers,
        json={
            "account_id": account["id"],
            "description": "Dinner",
            "amount": 60,
            "date": "2026-04-28",
            "type": "debit",
            "currency": "USD",
            "splits": {
                "share_type": "equal",
                "splits": [
                    {"group_member_id": me_member["id"]},
                    {"group_member_id": friend_member["id"]},
                ],
            },
        },
    )
    assert resp.status_code == 201
    tx_id = resp.json()["id"]
    hidden = await client.patch(
        f"/api/transactions/{tx_id}", headers=auth_headers, json={"hide_from_dashboard": True}
    )
    assert hidden.json()["hide_from_dashboard"] is True

    dashboard_list = {"exclude_hidden_from_dashboard": True}
    owner = await client.get("/api/transactions", headers=auth_headers, params=dashboard_list)
    assert tx_id not in {t["id"] for t in owner.json()["items"]}

    friend = await client.get("/api/transactions", headers=friend_headers, params=dashboard_list)
    shared = [t for t in friend.json()["items"] if t["id"] == tx_id]
    assert len(shared) == 1
    assert shared[0]["hide_from_dashboard"] is False
