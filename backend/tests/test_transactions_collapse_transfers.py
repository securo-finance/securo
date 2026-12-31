"""`collapse_transfers=true` lists a linked transfer as one row (issue #2688).

The row is the outgoing leg, with the incoming one in `transfer_leg`; `total`
counts rows and `transaction_total` transactions. A pair collapses only when
both legs match every filter and they are exactly two rows of the workspace,
in different accounts, one debit and one credit.
"""

import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account
from app.models.group import Group, GroupMember
from app.models.transaction import Transaction
from app.models.transaction_attachment import TransactionAttachment
from app.models.transaction_split import TransactionSplit
from app.models.user import User
from app.models.workspace import Workspace
from tests.test_viewer_currency_shared_workspace import couple  # noqa: F401  (fixture)


@pytest_asyncio.fixture
async def accounts(session: AsyncSession, test_user: User, test_workspace) -> dict[str, Account]:
    made = {
        name: Account(
            id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name=name,
            type="checking", currency=currency, balance=Decimal("0"),
        )
        for name, currency in (("checking", "BRL"), ("savings", "USD"), ("third", "BRL"))
    }
    session.add_all(made.values())
    await session.commit()
    return made


def _row(account: Account, kind: str, day: int, pair=None, amount="10", **extra) -> Transaction:
    return Transaction(
        id=uuid.uuid4(), user_id=account.user_id, workspace_id=account.workspace_id,
        account_id=account.id, description=f"{kind} {day}", amount=Decimal(amount),
        currency=account.currency, type=kind, date=date(2026, 3, day), source="manual",
        transfer_pair_id=pair, created_at=datetime(2026, 3, 1, tzinfo=timezone.utc), **extra,
    )


def _transfer(accounts, day_out: int, day_in: int, amount="10", **credit_extra):
    """A transfer from checking to savings, which hold different currencies."""
    pair = uuid.uuid4()
    return (
        _row(accounts["checking"], "debit", day_out, pair, amount, amount_primary=Decimal(amount)),
        _row(accounts["savings"], "credit", day_in, pair, "2", amount_primary=Decimal(amount), **credit_extra),
    )


async def _list(client: AsyncClient, headers, **params) -> dict:
    response = await client.get("/api/transactions", headers=headers, params=params)
    assert response.status_code == 200, response.text
    return response.json()


def _by_id(body: dict) -> dict[str, dict]:
    return {item["id"]: item for item in body["items"]}


@pytest.mark.asyncio
async def test_a_linked_transfer_lists_as_one_row(
    client, auth_headers, session, test_user, test_workspace, accounts
):
    """Each leg reads as it does on its own row, and the totals don't move."""
    out, into = _transfer(accounts, 5, 7, notes="#savings", is_read=False)
    regular = _row(accounts["checking"], "debit", 6)
    group = Group(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="House",
        default_currency="BRL",
    )
    member = GroupMember(id=uuid.uuid4(), group_id=group.id, workspace_id=test_workspace.id, name="Me", is_self=True)
    session.add_all([out, into, regular, group, member])
    await session.flush()
    session.add_all([
        TransactionSplit(
            transaction_id=into.id, workspace_id=test_workspace.id, group_member_id=member.id,
            share_amount=Decimal("2"),
        ),
        TransactionAttachment(
            transaction_id=into.id, user_id=test_user.id, workspace_id=test_workspace.id,
            filename="receipt.pdf", storage_key="k", content_type="application/pdf", size=1,
        ),
    ])
    await session.commit()

    plain = await _list(client, auth_headers)
    collapsed = await _list(client, auth_headers, collapse_transfers="true")

    legs = _by_id(plain)
    assert plain["transaction_total"] is None
    assert [item["transfer_leg"] for item in plain["items"]] == [None] * 3
    assert [item["id"] for item in collapsed["items"]] == [str(regular.id), str(out.id)]
    row = collapsed["items"][1]
    assert row["transfer_leg"] == legs[str(into.id)]
    assert {**row, "transfer_leg": None} == legs[str(out.id)]
    leg = row["transfer_leg"]
    assert (leg["currency"], leg["date"], leg["attachment_count"], leg["is_read"]) == (
        "USD", "2026-03-07", 1, False,
    )
    assert leg["splits"] and leg["transfer_counterpart"]["account_name"] == "checking"
    assert (collapsed["total"], collapsed["transaction_total"]) == (2, 3)
    assert collapsed["summary"] == plain["summary"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "order",
    [{}, {"sort_dir": "asc", "sort_by": "date"}, {"sort_by": "amount", "sort_dir": "asc"}, {"workspace_only": "true"}],
    # The default scope is a union of two queries; `workspace_only` is one.
    ids=["newest", "oldest", "amount", "single-query"],
)
async def test_pages_count_a_pair_as_one_row(client, auth_headers, session, accounts, order):
    pairs = [_transfer(accounts, 4, 8, "30"), _transfer(accounts, 9, 3, "15")]
    others = [_row(accounts["checking"], "debit", day, amount=str(day * 4)) for day in (2, 5, 7, 10)]
    session.add_all([*others, *(leg for pair in pairs for leg in pair)])
    await session.commit()
    credits = {str(into.id): str(out.id) for out, into in pairs}
    # Where each row stands without collapsing, the credits taken out.
    expected = [
        item["id"] for item in (await _list(client, auth_headers, **order))["items"]
        if item["id"] not in credits
    ]

    seen, nested = [], {}
    for page in (1, 2, 3):
        body = await _list(
            client, auth_headers, collapse_transfers="true", page=page, limit=2, **order
        )
        assert (body["total"], body["transaction_total"]) == (6, 8)
        seen += [item["id"] for item in body["items"]]
        nested |= {
            item["transfer_leg"]["id"]: item["id"] for item in body["items"] if item["transfer_leg"]
        }

    assert seen == expected
    assert nested == credits


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "params,side",
    [
        ({"account_id": "checking"}, 0),
        ({"account_id": "savings"}, 1),
        ({"type": "credit"}, 1),
        ({"to": "2026-03-06"}, 0),
    ],
    ids=["account-out", "account-in", "type", "period"],
)
async def test_a_leg_the_filters_keep_alone_stays_alone(
    client, auth_headers, session, accounts, params, side
):
    pair = _transfer(accounts, 5, 7)
    session.add_all(pair)
    await session.commit()
    if "account_id" in params:
        params = {"account_id": str(accounts[params["account_id"]].id)}

    body = await _list(client, auth_headers, collapse_transfers="true", **params)

    assert [(item["id"], item["transfer_leg"]) for item in body["items"]] == [(str(pair[side].id), None)]
    assert (body["total"], body["transaction_total"]) == (1, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "legs",
    [
        # The third row is in an account the filter leaves out.
        [("checking", "debit"), ("savings", "credit"), ("third", "credit")],
        [("checking", "debit"), ("savings", "debit")],
        [("checking", "credit"), ("savings", "credit")],
        [("checking", "debit"), ("checking", "credit")],
    ],
    ids=["three-rows", "two-debits", "two-credits", "one-account"],
)
async def test_what_is_not_a_pair_keeps_a_row_per_leg(client, auth_headers, session, accounts, legs):
    pair = uuid.uuid4()
    rows = [_row(accounts[name], kind, day, pair) for day, (name, kind) in enumerate(legs, 1)]
    session.add_all(rows)
    await session.commit()
    listed = [row for row in rows if row.account_id != accounts["third"].id]

    body = await _list(
        client, auth_headers, collapse_transfers="true",
        account_ids=[str(accounts["checking"].id), str(accounts["savings"].id)],
    )

    assert set(_by_id(body)) == {str(row.id) for row in listed}
    assert all(item["transfer_leg"] is None for item in body["items"])
    assert (body["total"], body["transaction_total"]) == (len(listed), len(listed))


@pytest.mark.asyncio
async def test_rows_of_another_workspace_never_pair(
    client, auth_headers, session, test_user, accounts
):
    """A transfer shared from another workspace keeps both rows, and a row
    there holding one of our pair ids doesn't undo ours."""
    friend = User(id=uuid.uuid4(), email="friend@example.com", hashed_password="x", preferences={})
    session.add(friend)
    await session.flush()
    theirs = Workspace(id=uuid.uuid4(), name="Theirs", created_by_user_id=friend.id)
    session.add(theirs)
    await session.flush()
    their_accounts = [
        Account(
            id=uuid.uuid4(), user_id=friend.id, workspace_id=theirs.id, name=name, type="checking",
            currency="BRL", balance=Decimal("0"),
        )
        for name in ("their checking", "their savings")
    ]
    group = Group(id=uuid.uuid4(), user_id=friend.id, workspace_id=theirs.id, name="Shared", default_currency="BRL")
    member = GroupMember(
        id=uuid.uuid4(), group_id=group.id, workspace_id=theirs.id, name="Me",
        linked_user_id=test_user.id,
    )
    out, into = _transfer(accounts, 5, 7)
    their_pair = uuid.uuid4()
    shared = [
        _row(their_accounts[0], "debit", 6, their_pair),
        _row(their_accounts[1], "credit", 6, their_pair),
        _row(their_accounts[1], "credit", 8, out.transfer_pair_id),
    ]
    session.add_all([*their_accounts, group, member, out, into, *shared])
    await session.flush()
    session.add_all([
        TransactionSplit(
            transaction_id=row.id, workspace_id=theirs.id, group_member_id=member.id,
            share_amount=Decimal("5"),
        )
        for row in shared
    ])
    await session.commit()

    body = await _list(client, auth_headers, collapse_transfers="true")

    rows = _by_id(body)
    assert set(rows) == {str(row.id) for row in (out, *shared)}
    assert {key: item["transfer_leg"] and item["transfer_leg"]["id"] for key, item in rows.items()} == {
        str(out.id): str(into.id), **{str(row.id): None for row in shared},
    }
    assert (body["total"], body["transaction_total"]) == (4, 5)


@pytest.mark.asyncio
async def test_the_nested_leg_is_in_the_viewers_currency(client, couple):  # noqa: F811
    headers = couple["ana"]
    ids = []
    for name in ("From", "To"):
        response = await client.post(
            "/api/accounts", headers=headers,
            json={"name": name, "type": "checking", "balance": 0, "currency": "BRL"},
        )
        ids.append(response.json()["id"])
    response = await client.post(
        "/api/transactions/transfer", headers=headers,
        json={
            "from_account_id": ids[0], "to_account_id": ids[1], "amount": "100",
            "date": couple["month"].replace(day=5).isoformat(), "description": "Move",
        },
    )
    assert response.status_code == 201, response.text

    body = await _list(client, couple["bruno"], collapse_transfers="true")

    leg = next(item["transfer_leg"] for item in body["items"] if item["transfer_leg"])
    # R$ 100 at day 5's 0.20.
    assert (leg["currency"], leg["amount_primary"]) == ("BRL", 20.0)
