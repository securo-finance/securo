"""Rules that add a matching expense to a group (#2009): split like the bulk
"Add to group", on arrival and on a re-apply, and never failing on a group
that went stale."""

import uuid

import pytest

from tests.test_transactions_bulk_add_to_group import (
    _create_account,
    _create_group_with_members,
)


async def _rule(client, auth_headers, share: dict, *more_actions):
    return await client.post("/api/rules", headers=auth_headers, json={
        "name": "Family plan",
        "conditions": [{"field": "description", "op": "contains", "value": "SPOTIFY"}],
        "actions": [{"op": "add_to_group", "value": share}, *more_actions],
        "apply_to_existing": False,
    })


async def _arrive(client, auth_headers, account_id, **fields) -> dict:
    resp = await client.post("/api/transactions", headers=auth_headers, json={
        "account_id": account_id, "description": "SPOTIFY FAMILY", "amount": "45.01",
        "date": "2026-11-28", "type": "debit", "currency": "USD", **fields,
    })
    assert resp.status_code == 201, resp.text
    return (await client.get(f"/api/transactions/{resp.json()['id']}", headers=auth_headers)).json()


def _shares(tx: dict) -> dict[str, float]:
    return {s["group_member_id"]: float(s["share_amount"]) for s in tx["splits"]}


@pytest.mark.parametrize("share_type", ["equal", "percent"])
async def test_rule_shares_a_matching_expense_on_arrival(client, auth_headers, share_type):
    account = await _create_account(client, auth_headers)
    group, (me, ana, _bea) = await _create_group_with_members(
        client, auth_headers, "Me", "Ana", "Bea"
    )
    pcts = {"equal": (None, None), "percent": ("70", "30")}[share_type]
    resp = await _rule(client, auth_headers, {
        "group_id": group["id"],
        "share_type": share_type,
        "member_splits": [
            {"group_member_id": m["id"], "share_pct": pct} for m, pct in zip((me, ana), pcts)
        ],
    })
    assert resp.status_code == 201, resp.text

    tx = await _arrive(client, auth_headers, account["id"])

    expected = {"equal": (22.50, 22.51), "percent": (31.51, 13.50)}[share_type]
    assert _shares(tx) == dict(zip((me["id"], ana["id"]), expected))


async def test_rule_leaves_alone_what_the_bulk_action_skips(client, auth_headers):
    """Income, a pending row, a transfer, a row split across categories and
    one the user shares themselves."""
    account = await _create_account(client, auth_headers)
    savings = await _create_account(client, auth_headers, "Savings")
    group, _members = await _create_group_with_members(client, auth_headers, "Me", "Ana")
    _other, (_me, cy) = await _create_group_with_members(client, auth_headers, "Me too", "Cy")
    food, fun = [
        (await client.post("/api/categories", headers=auth_headers, json={"name": n})).json()
        for n in ("Food", "Fun")
    ]
    assert (await _rule(client, auth_headers, {"group_id": group["id"]})).status_code == 201
    lines = [{"category_id": c["id"], "share_pct": "50"} for c in (food, fun)]
    by_hand = {"share_type": "equal", "splits": [{"group_member_id": cy["id"]}]}

    rows = [
        await _arrive(client, auth_headers, account["id"], **fields)
        for fields in (
            {"type": "credit"},
            {"status": "pending"},
            {"category_lines": {"share_type": "percent", "lines": lines}},
            {"splits": by_hand},
        )
    ]
    transfer = await client.post("/api/transactions/transfer", headers=auth_headers, json={
        "from_account_id": account["id"], "to_account_id": savings["id"],
        "amount": "45.01", "date": "2026-11-28", "description": "SPOTIFY SAVINGS",
    })

    assert [_shares(tx) for tx in rows] == [{}, {}, {}, {cy["id"]: 45.01}]
    assert transfer.json()["debit"]["splits"] == []


@pytest.mark.parametrize("stale", ["deleted", "archived"])
async def test_rule_with_a_stale_group_still_runs_its_other_actions(
    client, auth_headers, stale
):
    account = await _create_account(client, auth_headers)
    group, _members = await _create_group_with_members(client, auth_headers, "Me", "Ana")
    note = {"op": "append_notes", "value": "#family"}
    assert (await _rule(client, auth_headers, {"group_id": group["id"]}, note)).status_code == 201
    if stale == "deleted":
        await client.delete(f"/api/groups/{group['id']}", headers=auth_headers)
    else:
        await client.patch(
            f"/api/groups/{group['id']}", headers=auth_headers, json={"is_archived": True}
        )

    tx = await _arrive(client, auth_headers, account["id"])

    assert (tx["splits"], tx["notes"]) == ([], "#family")


async def test_reapply_all_shares_matching_rows_already_there(client, auth_headers):
    account = await _create_account(client, auth_headers)
    group, (me, ana) = await _create_group_with_members(client, auth_headers, "Me", "Ana")
    _other, (_me, cy) = await _create_group_with_members(client, auth_headers, "Me too", "Cy")
    earlier = await _arrive(client, auth_headers, account["id"])
    by_hand = await _arrive(client, auth_headers, account["id"], splits={
        "share_type": "equal", "splits": [{"group_member_id": cy["id"]}],
    })
    assert (await _rule(client, auth_headers, {"group_id": group["id"]})).status_code == 201

    assert (await client.post("/api/rules/apply-all", headers=auth_headers)).status_code == 200

    shares = [
        _shares((await client.get(f"/api/transactions/{tx['id']}", headers=auth_headers)).json())
        for tx in (earlier, by_hand)
    ]
    assert shares == [{me["id"]: 22.50, ana["id"]: 22.51}, {cy["id"]: 45.01}]


async def test_rule_refuses_a_group_action_it_could_not_run(client, auth_headers):
    group, (me, ana) = await _create_group_with_members(client, auth_headers, "Me", "Ana")
    archived, _members = await _create_group_with_members(client, auth_headers, "Old")
    _other, (_me, cy) = await _create_group_with_members(client, auth_headers, "Me too", "Cy")
    await client.patch(
        f"/api/groups/{archived['id']}", headers=auth_headers, json={"is_archived": True}
    )
    percent = [{"group_member_id": m["id"], "share_pct": "40"} for m in (me, ana)]

    for share, detail in [
        ({"group_id": str(uuid.uuid4())}, "Group not found"),
        ({"group_id": archived["id"]}, "Group not found"),
        ({"group_id": group["id"], "member_splits": [{"group_member_id": cy["id"]}]},
         "split members not found"),
        ({"group_id": group["id"], "share_type": "percent", "member_splits": percent},
         "sum to 100"),
        ({"group_id": group["id"], "share_type": "percent", "member_splits": [
            {"group_member_id": me["id"], "share_pct": "100"}, {"group_member_id": ana["id"]},
        ]}, "share_pct is required"),
        ({"group_id": group["id"], "member_splits": [{"group_member_id": me["id"]}] * 2},
         "at most once"),
    ]:
        resp = await _rule(client, auth_headers, share)
        assert resp.status_code == 400 and detail in resp.json()["detail"], (share, resp.text)


async def test_rule_shares_an_expense_whose_category_was_picked(client, auth_headers):
    """A category chosen by hand skips the rules pass, but not the share; the
    rule's other actions leave the row as it was entered."""
    account = await _create_account(client, auth_headers)
    group, (me, ana) = await _create_group_with_members(client, auth_headers, "Me", "Ana")
    food = (await client.post("/api/categories", headers=auth_headers, json={"name": "Food"})).json()
    resp = await _rule(client, auth_headers, {"group_id": group["id"]},
                       {"op": "set_description", "value": "Renamed"})
    assert resp.status_code == 201, resp.text

    tx = await _arrive(client, auth_headers, account["id"], category_id=food["id"])

    assert _shares(tx) == {me["id"]: 22.50, ana["id"]: 22.51}
    assert (tx["category_id"], tx["description"]) == (food["id"], "SPOTIFY FAMILY")


async def test_rule_leaves_an_expense_that_pairs_as_a_transfer(client, auth_headers):
    """The other leg is already in the books: the new debit is paired first,
    so the rule never shares it, whether typed in or imported."""
    group, _members = await _create_group_with_members(client, auth_headers, "Me", "Ana")
    assert (await _rule(client, auth_headers, {"group_id": group["id"]})).status_code == 201

    for path in ("manual", "import"):
        checking = await _create_account(client, auth_headers, f"Checking {path}")
        savings = await _create_account(client, auth_headers, f"Savings {path}")
        await client.post("/api/transactions", headers=auth_headers, json={
            "account_id": savings["id"], "description": "From checking", "amount": "45.01",
            "date": "2026-11-28", "type": "credit", "currency": "USD",
        })
        if path == "manual":
            tx = await _arrive(client, auth_headers, checking["id"])
        else:
            resp = await client.post("/api/transactions/import", headers=auth_headers, json={
                "account_id": checking["id"], "transactions": [{
                    "description": "SPOTIFY FAMILY", "amount": "45.01",
                    "date": "2026-11-28", "type": "debit",
                }],
            })
            assert resp.status_code == 201, resp.text
            listed = (await client.get(
                "/api/transactions", headers=auth_headers, params={"account_id": checking["id"]},
            )).json()
            tx = (await client.get(
                f"/api/transactions/{listed['items'][0]['id']}", headers=auth_headers,
            )).json()

        assert tx["transfer_pair_id"] is not None, path
        assert tx["splits"] == [], path


async def test_preview_says_which_matches_would_be_shared(client, auth_headers):
    """What saving would share, and what it leaves: income, a pending row, a
    transfer and a row shared already."""
    account = await _create_account(client, auth_headers)
    savings = await _create_account(client, auth_headers, "Savings")
    group, _members = await _create_group_with_members(client, auth_headers, "Me", "Ana")
    _other, (_me, cy) = await _create_group_with_members(client, auth_headers, "Me too", "Cy")
    rows = [
        await _arrive(client, auth_headers, account["id"], **fields)
        for fields in (
            {},
            {"type": "credit"},
            {"status": "pending"},
            {"splits": {"share_type": "equal", "splits": [{"group_member_id": cy["id"]}]}},
        )
    ]
    transfer = (await client.post("/api/transactions/transfer", headers=auth_headers, json={
        "from_account_id": account["id"], "to_account_id": savings["id"],
        "amount": "45.01", "date": "2026-11-28", "description": "SPOTIFY SAVINGS",
    })).json()

    resp = await client.post("/api/rules/preview", headers=auth_headers, json={
        "conditions": [{"field": "description", "op": "contains", "value": "SPOTIFY"}],
        "actions": [{"op": "add_to_group", "value": {"group_id": group["id"]}}],
    })

    assert resp.status_code == 200, resp.text
    body = resp.json()
    flags = {item["id"]: (item["will_share"], item["will_change"]) for item in body["sample"]}
    assert flags[rows[0]["id"]] == (True, True)
    for row in (*rows[1:], transfer["debit"], transfer["credit"]):
        assert flags[row["id"]] == (False, False), row["description"]
    assert (body["will_share"], body["will_change"]) == (1, 1)

    # An archived group shares nothing on save, so the preview promises nothing.
    await client.patch(f"/api/groups/{group['id']}", headers=auth_headers, json={"is_archived": True})
    resp = await client.post("/api/rules/preview", headers=auth_headers, json={
        "conditions": [{"field": "description", "op": "contains", "value": "SPOTIFY"}],
        "actions": [{"op": "add_to_group", "value": {"group_id": group["id"]}}],
    })
    assert resp.status_code == 200, resp.text
    assert resp.json()["will_share"] == 0
    assert not any(item["will_share"] for item in resp.json()["sample"])


async def test_export_and_import_carry_the_action(client, auth_headers):
    """Back into the same workspace, the rule keeps its group; a group that is
    not there makes the import skip the rule, as any rule it cannot check."""
    group, (me, ana) = await _create_group_with_members(client, auth_headers, "Me", "Ana")
    share = {"group_id": group["id"], "share_type": "percent", "member_splits": [
        {"group_member_id": me["id"], "share_pct": "70"}, {"group_member_id": ana["id"], "share_pct": "30"},
    ]}
    original = await _rule(client, auth_headers, share)
    assert original.status_code == 201, original.text
    payload = (await client.get("/api/rules/export", headers=auth_headers)).json()
    (exported,) = [r for r in payload["rules"] if r["name"] == "Family plan"]
    assert exported["actions"][0]["op"] == "add_to_group"

    resp = await client.post("/api/rules/import", headers=auth_headers,
                             json={"payload": payload, "overwrite": True})
    assert resp.status_code == 200, resp.text
    assert resp.json()["imported"] == 1, resp.text
    (rule,) = [r for r in (await client.get("/api/rules", headers=auth_headers)).json()
               if r["name"] == "Family plan"]
    # The imported copy, not the original left in place.
    assert rule["id"] != original.json()["id"]
    assert rule["actions"][0]["value"]["group_id"] == group["id"]

    exported["actions"][0]["value"]["group_id"] = str(uuid.uuid4())
    resp = await client.post("/api/rules/import", headers=auth_headers, json={
        "payload": {**payload, "rules": [exported]}, "overwrite": True,
    })
    assert resp.status_code == 200, resp.text
    assert resp.json()["skipped"] == 1


async def test_an_import_tells_the_group_once(client, auth_headers, session):
    """Three matching rows in one file reach a linked member as one stored
    notification carrying the three, as the bulk action tells, not three."""
    from sqlalchemy import select
    from app.models.notification import Notification
    from tests.test_notifications import _person

    await _person(session, "ana@example.com")
    account = await _create_account(client, auth_headers)
    group = (await client.post("/api/groups", headers=auth_headers,
                               json={"name": "Family", "default_currency": "USD"})).json()
    for name, extra in (("Me", {"is_self": True}), ("Ana", {"email": "ana@example.com"})):
        await client.post(f"/api/groups/{group['id']}/members", headers=auth_headers, json={"name": name, **extra})
    assert (await _rule(client, auth_headers, {"group_id": group["id"]})).status_code == 201

    resp = await client.post("/api/transactions/import", headers=auth_headers, json={
        "account_id": account["id"], "transactions": [
            {"description": "SPOTIFY FAMILY", "amount": "45.01", "date": f"2026-{m:02d}-28", "type": "debit"}
            for m in (9, 10, 11)
        ],
    })

    assert resp.status_code == 201, resp.text
    told = (await session.execute(
        select(Notification).where(Notification.kind == "group_expense")
        .execution_options(populate_existing=True)
    )).scalars().all()
    assert [row.data.get("count") for row in told] == [3]


async def test_an_installment_that_pairs_as_a_transfer_is_not_shared(client, auth_headers):
    """As for a single entry, the series is checked for a transfer leg first."""
    checking = await _create_account(client, auth_headers, "Checking")
    savings = await _create_account(client, auth_headers, "Savings")
    group, _members = await _create_group_with_members(client, auth_headers, "Me", "Ana")
    assert (await _rule(client, auth_headers, {"group_id": group["id"]})).status_code == 201
    await client.post("/api/transactions", headers=auth_headers, json={
        "account_id": savings["id"], "description": "From checking", "amount": "45.01",
        "date": "2026-11-28", "type": "credit", "currency": "USD",
    })

    resp = await client.post("/api/transactions/installments", headers=auth_headers, json={
        "installments": 2, "base": {
            "account_id": checking["id"], "description": "SPOTIFY FAMILY", "amount": "45.01",
            "date": "2026-11-28", "type": "debit",
        },
    })

    assert resp.status_code == 201, resp.text
    first = (await client.get(f"/api/transactions/{resp.json()[0]['id']}", headers=auth_headers)).json()
    assert first["transfer_pair_id"] is not None
    assert first["splits"] == []


async def test_no_share_without_the_split_groups_module(
    client, auth_headers, session, test_user, monkeypatch,
):
    """Like the bulk route, a rule writes no split when the workspace lacks
    Split Groups, and a new one cannot be saved to."""
    from app.core.config import get_settings
    from app.services import module_limit_service
    from app.services.module_service import ModuleId

    account = await _create_account(client, auth_headers)
    group, _members = await _create_group_with_members(client, auth_headers, "Me", "Ana")
    assert (await _rule(client, auth_headers, {"group_id": group["id"]})).status_code == 201

    monkeypatch.setattr(get_settings(), "managed_instance", True)
    user_id = test_user.id
    await module_limit_service.set_limit(
        session, user_id, [m.value for m in ModuleId if m is not ModuleId.SPLIT_GROUPS],
    )
    await session.commit()
    session.expire_all()

    tx = await _arrive(client, auth_headers, account["id"])
    assert tx["splits"] == []
    resp = await client.post("/api/rules", headers=auth_headers, json={
        "name": "Another plan",
        "conditions": [{"field": "description", "op": "contains", "value": "NETFLIX"}],
        "actions": [{"op": "add_to_group", "value": {"group_id": group["id"]}}],
    })
    assert resp.status_code == 400 and "Split groups" in resp.json()["detail"], resp.text


async def test_a_settled_row_waits_for_the_sync_to_share_it(client, auth_headers, session):
    """A pending row that posts is not shared where it settles: it waits for
    the sync's `settle_rows_by_rule`, which runs after transfer detection."""
    from sqlalchemy import select
    from app.models.transaction import Transaction
    from app.models.transaction_split import TransactionSplit
    from app.services import rule_service

    account = await _create_account(client, auth_headers)
    group, _members = await _create_group_with_members(client, auth_headers, "Me", "Ana")
    assert (await _rule(client, auth_headers, {"group_id": group["id"]})).status_code == 201
    pending = await _arrive(client, auth_headers, account["id"], status="pending")
    row = await session.get(Transaction, uuid.UUID(pending["id"]))
    row.status = "posted"

    await rule_service.apply_rules_to_settled_transaction(
        session, row.user_id, row, manual_description=False,
    )
    splits = select(TransactionSplit).where(TransactionSplit.transaction_id == row.id)
    assert (await session.scalars(splits)).all() == []

    await rule_service.settle_rows_by_rule(session, [])
    assert len((await session.scalars(splits)).all()) == 2


async def test_an_editor_cannot_point_a_rule_at_a_group_they_cannot_use(
    client, auth_headers, session, test_workspace,
):
    """Editing someone else's rule, the "Add to group" action is checked for
    the person editing too, as creating their own rule would be."""
    from tests.invitation_helpers import join
    from tests.test_workspace_invitations import _account, _headers

    group, _members = await _create_group_with_members(client, auth_headers, "Me", "Ana")
    rule = await client.post("/api/rules", headers=auth_headers, json={
        "name": "Owner's rule",
        "conditions": [{"field": "description", "op": "contains", "value": "SPOTIFY"}],
        "actions": [{"op": "append_notes", "value": "music"}],
    })
    assert rule.status_code == 201, rule.text
    editor = await _account(session, "editor@example.com")
    await join(client, auth_headers, test_workspace.id, editor.email, "editor", as_user=editor)
    editor_headers = {**await _headers(editor), "X-Workspace-Id": str(test_workspace.id)}
    share = [{"op": "add_to_group", "value": {"group_id": group["id"]}}]

    own = await client.post("/api/rules", headers=editor_headers, json={
        "name": "Editor's rule",
        "conditions": [{"field": "description", "op": "contains", "value": "SPOTIFY"}],
        "actions": share,
    })
    edited = await client.patch(f"/api/rules/{rule.json()['id']}", headers=editor_headers,
                                json={"actions": share})
    renamed = await client.patch(f"/api/rules/{rule.json()['id']}", headers=editor_headers,
                                 json={"name": "Renamed"})
    by_owner = await client.patch(f"/api/rules/{rule.json()['id']}", headers=auth_headers,
                                  json={"actions": share})

    assert own.status_code == 400 and "Group not found" in own.text
    assert edited.status_code == 400 and "Group not found" in edited.text
    assert renamed.status_code == 200, renamed.text
    assert by_owner.status_code == 200, by_owner.text
    # An edit that keeps the owner's group action as it is goes through.
    kept = await client.patch(f"/api/rules/{rule.json()['id']}", headers=editor_headers,
                              json={"actions": [*share, {"op": "append_notes", "value": "fam"}]})
    assert kept.status_code == 200, kept.text
