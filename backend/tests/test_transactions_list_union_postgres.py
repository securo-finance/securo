"""The transactions list reads its scope as a UNION ALL (issue #2076).

The default scope is this workspace's rows plus the viewer's shares of rows
from other workspaces. It used to be one `OR`, which hides the workspace_id
index; now it is two arms. Rows, count and summary must come out the same in
both forms, page by page, under the restricted role bound to a workspace
(row security on) and as the owner (off), for each side of a share.
"""
from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import update

from app.core import row_security
from app.core.app_clock import app_today
from app.core.config import get_settings
from app.models.account import Account
from app.models.category import Category
from app.models.group import Group, GroupMember
from app.models.payee import Payee
from app.models.transaction import Transaction
from app.models.transaction_category_line import TransactionCategoryLine
from app.models.transaction_split import TransactionSplit
from app.models.user import User
from app.models.workspace import Workspace
from app.services import transaction_service
from tests.test_row_security_postgres import stack  # noqa: F401  (fixture)

pytestmark = pytest.mark.asyncio

PAGE = 3


async def _seed(stack):  # noqa: F811
    today = app_today()
    data: dict = {}
    async with stack.owner() as session, session.begin():
        people: dict[str, dict[str, Any]] = {}
        for name in ("a", "b", "c"):
            user = User(id=uuid.uuid4(), email=f"{name}@example.com", hashed_password="x", preferences={})
            session.add(user)
            await session.flush()
            workspace = Workspace(id=uuid.uuid4(), name=name, created_by_user_id=user.id)
            session.add(workspace)
            await session.flush()
            account = Account(
                id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, name=f"{name} checking",
                type="checking", currency="BRL", balance=Decimal("0"),
            )
            card = Account(
                id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, name=f"{name} card",
                type="credit_card", currency="BRL", balance=Decimal("0"), credit_limit=Decimal("5000"),
            )
            food = Category(id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, name="Food")
            home = Category(id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, name="Home")
            payee = Payee(id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id, name=f"Shop {name}")
            session.add_all([account, card, food, home, payee])
            people[name] = dict(user=user, ws=workspace, account=account, card=card, food=food, home=home,
                                payee=payee, rows=[])
        await session.flush()

        def txn(who, amount, kind, days_ago, **extra):
            p = people[who]
            when = today - timedelta(days=days_ago)
            row = Transaction(
                id=uuid.uuid4(), user_id=p["user"].id, workspace_id=p["ws"].id,
                account_id=extra.pop("account", p["account"]).id,
                description=f"{who} {kind} {amount}", amount=Decimal(amount),
                currency=extra.pop("currency", "BRL"), type=kind, date=when, effective_date=when,
                source="manual", status=extra.pop("status", "posted"), **extra,
            )
            session.add(row)
            p["rows"].append(row)
            return row

        for who in ("a", "b", "c"):
            p = people[who]
            for i in range(7):
                txn(who, str(10 + i), "debit" if i % 3 else "credit", i,
                    category_id=(p["food"] if i % 2 else p["home"]).id,
                    payee_id=p["payee"].id if i % 2 else None)
            # Same date and amount as another row: the tie-breakers decide.
            txn(who, "11", "debit", 1, category_id=p["food"].id)
            txn(who, "90", "debit", 2, currency="USD", amount_primary=Decimal("480"), account=p["card"],
                is_flagged=True, flag_due_date=today + timedelta(days=3))
            txn(who, "5", "debit", 0, status="pending", is_flagged=True)
        await session.flush()

        # A row with ADR-0017 category lines.
        a_lines = txn("a", "100", "debit", 3, has_category_lines=True)
        await session.flush()
        session.add_all([
            TransactionCategoryLine(workspace_id=people["a"]["ws"].id, transaction_id=a_lines.id,
                                    category_id=people["a"]["food"].id, amount=Decimal("60"), position=0),
            TransactionCategoryLine(workspace_id=people["a"]["ws"].id, transaction_id=a_lines.id,
                                    category_id=people["a"]["home"].id, amount=Decimal("40"), position=1),
        ])

        def share(owner, other, rows):
            """`owner` splits `rows` with `other`'s user through a group of theirs."""
            p = people[owner]
            group = Group(id=uuid.uuid4(), user_id=p["user"].id, workspace_id=p["ws"].id, name="Shared",
                          default_currency="BRL")
            session.add(group)
            member = GroupMember(id=uuid.uuid4(), group_id=group.id, workspace_id=p["ws"].id, name="Other",
                                 linked_user_id=people[other]["user"].id)
            me = GroupMember(id=uuid.uuid4(), group_id=group.id, workspace_id=p["ws"].id, name="Me",
                             is_self=True)
            session.add_all([member, me])
            for row in rows:
                half = row.amount / 2
                session.add_all([
                    TransactionSplit(transaction_id=row.id, workspace_id=p["ws"].id, group_member_id=member.id,
                                     share_amount=half),
                    TransactionSplit(transaction_id=row.id, workspace_id=p["ws"].id, group_member_id=me.id,
                                     share_amount=half),
                ])

        await session.flush()
        # B shares two of its rows with A (one in USD on the card); A shares
        # two of its own rows with B, the split one included. Both are read
        # from A and from B. C's rows are split among C only: no one else sees them.
        share("b", "a", [people["b"]["rows"][1], people["b"]["rows"][8]])
        share("a", "b", [people["a"]["rows"][2], a_lines])
        share("c", "c", [people["c"]["rows"][1]])
        data.update(people)
    return data


@asynccontextmanager
async def _session(stack, row_security_on: bool, workspace, user):  # noqa: F811
    if row_security_on:
        async with stack.app() as session, session.begin():
            await row_security.bind_workspace(session, workspace.id, user.id)
            yield session
    else:
        async with stack.owner() as session, session.begin():
            yield session


async def _read(session, monkeypatch, union: bool, viewer, **kwargs):
    with monkeypatch.context() as patch:
        patch.setattr(transaction_service, "_scope_as_union", lambda: union)
        rows, total, summary = await transaction_service.get_transactions(
            session, viewer["ws"].id, viewer["user"].id, limit=PAGE, include_summary=True,
            primary_currency="BRL", **kwargs,
        )
    return [row.id for row in rows], total, summary


SORTS = {
    "default": {},
    "amount": {"sort_by": "amount", "sort_dir": "asc"},
    "payee": {"sort_by": "payee", "sort_dir": "desc"},
    "category": {"sort_by": "category", "sort_dir": "asc"},
    # Descending, where NULLS LAST is not Postgres's default.
    "flag_due_date": {"sort_by": "flag_due_date", "sort_dir": "desc"},
}


@pytest.mark.parametrize("row_security_on", [True, False], ids=["rls-on", "rls-off"])
@pytest.mark.parametrize("viewer", ["a", "b"])
@pytest.mark.parametrize("sort", list(SORTS))
async def test_union_reads_what_the_or_read(stack, monkeypatch, row_security_on, viewer, sort):  # noqa: F811
    data = await _seed(stack)
    monkeypatch.setattr(get_settings(), "row_security_enabled", row_security_on)
    me, other = data[viewer], data["b" if viewer == "a" else "a"]
    async with _session(stack, row_security_on, me["ws"], me["user"]) as session:
        _, total, _ = await _read(session, monkeypatch, True, me, **SORTS[sort])
        last = -(-total // PAGE)
        assert last >= 3
        seen = []
        for page in sorted({1, last // 2 + 1, last}):
            old = await _read(session, monkeypatch, False, me, page=page, **SORTS[sort])
            new = await _read(session, monkeypatch, True, me, page=page, **SORTS[sort])
            assert new == old, (page, old, new)
        for page in range(1, last + 1):
            seen += (await _read(session, monkeypatch, True, me, page=page, **SORTS[sort]))[0]

    # Every row once: own rows (the ones shared out included), the two shared
    # in, nothing of C's.
    own = {row.id for row in me["rows"]}
    shared_in = {other["rows"][1].id, other["rows"][8].id} if viewer == "a" else {
        other["rows"][2].id, other["rows"][-1].id,
    }
    assert len(seen) == len(set(seen)) == total
    assert set(seen) == own | shared_in
    assert not set(seen) & {row.id for row in data["c"]["rows"]}


@pytest.mark.parametrize("row_security_on", [True, False], ids=["rls-on", "rls-off"])
@pytest.mark.parametrize("filters", ["debit", "search", "category", "flagged", "everything"])
async def test_union_keeps_the_filters(stack, monkeypatch, row_security_on, filters):  # noqa: F811
    data = await _seed(stack)
    monkeypatch.setattr(get_settings(), "row_security_enabled", row_security_on)
    me = data["a"]
    kwargs = {
        "debit": {"txn_type": "debit"},
        "search": {"search": "shop"},
        "category": {"category_ids": [me["food"].id]},
        "flagged": {"flagged_only": True},
        "everything": {"skip_pagination": True},
    }[filters]
    async with _session(stack, row_security_on, me["ws"], me["user"]) as session:
        old = await _read(session, monkeypatch, False, me, **kwargs)
        new = await _read(session, monkeypatch, True, me, **kwargs)
    assert new == old
    assert old[1] > 0 and old[0]


@pytest.mark.parametrize("row_security_on", [True, False], ids=["rls-on", "rls-off"])
async def test_union_collapses_the_transfers_the_or_collapses(stack, monkeypatch, row_security_on):  # noqa: F811
    data = await _seed(stack)
    monkeypatch.setattr(get_settings(), "row_security_enabled", row_security_on)
    me, other = data["a"], data["b"]
    async with stack.owner() as session, session.begin():
        # Two transfers of A's own, and two rows B shares with A paired with
        # each other, which stay apart.
        pairs = []
        for days_ago in (1, 4):
            pair_id = uuid.uuid4()
            legs = [
                Transaction(
                    id=uuid.uuid4(), user_id=me["user"].id, workspace_id=me["ws"].id,
                    account_id=me[account].id, description=f"move {kind}", amount=Decimal("25"),
                    currency="BRL", type=kind, date=app_today() - timedelta(days=days_ago),
                    effective_date=app_today() - timedelta(days=days_ago), source="transfer",
                    status="posted", transfer_pair_id=pair_id,
                )
                for account, kind in (("account", "debit"), ("card", "credit"))
            ]
            session.add_all(legs)
            pairs.append(legs)
        await session.execute(
            update(Transaction)
            .where(Transaction.id.in_([other["rows"][1].id, other["rows"][8].id]))
            .values(transfer_pair_id=uuid.uuid4())
        )

    async def walk(session, union):
        pages, page, more = [], 1, True
        while more:
            collapsed = transaction_service.CollapsedTransfers()
            rows, total, summary = await _read(
                session, monkeypatch, union, me, page=page, collapse_transfers=collapsed
            )
            nested = {debit: leg.id for debit, leg in collapsed.legs.items()}
            pages.append((rows, total, summary, nested, collapsed.transaction_total))
            page, more = page + 1, page * PAGE < total
        return pages

    async with _session(stack, row_security_on, me["ws"], me["user"]) as session:
        old = await walk(session, False)
        new = await walk(session, True)

    assert new == old
    _, total, _, _, transaction_total = new[0]
    assert (total, transaction_total) == (len(me["rows"]) + 2 + 2, len(me["rows"]) + 4 + 2)
    seen = [row for page in new for row in page[0]]
    assert len(seen) == len(set(seen)) == total
    nested = {debit: leg for page in new for debit, leg in page[3].items()}
    assert nested == {debit.id: credit.id for debit, credit in pairs}


def _transfer(me) -> list[Transaction]:
    pair_id = uuid.uuid4()
    return [
        Transaction(
            id=uuid.uuid4(), user_id=me["user"].id, workspace_id=me["ws"].id,
            account_id=me[account].id, description=f"move {kind}", amount=Decimal("25"),
            currency="BRL", type=kind, date=app_today(), effective_date=app_today(),
            source="transfer", status="posted", transfer_pair_id=pair_id,
        )
        for account, kind in (("account", "debit"), ("card", "credit"))
    ]


@pytest.mark.parametrize("union", [True, False], ids=["union", "or"])
async def test_collapsed_leg_survives_an_unlink_after_the_page(stack, monkeypatch, union):  # noqa: F811
    data = await _seed(stack)
    monkeypatch.setattr(get_settings(), "row_security_enabled", True)
    me = data["a"]
    debit, credit = _transfer(me)
    pair_id = debit.transfer_pair_id
    async with stack.owner() as session, session.begin():
        session.add_all([debit, credit])

    async with _session(stack, True, me["ws"], me["user"]) as session:
        read_legs = session.scalars

        async def unlink_then_read(*args, **kwargs):
            # Committed by another session once the page has left the credit out.
            async with stack.owner() as other, other.begin():
                await other.execute(
                    update(Transaction)
                    .where(Transaction.transfer_pair_id == pair_id)
                    .values(transfer_pair_id=None)
                )
            return await read_legs(*args, **kwargs)

        monkeypatch.setattr(session, "scalars", unlink_then_read)
        collapsed = transaction_service.CollapsedTransfers()
        rows, _, _ = await _read(
            session, monkeypatch, union, me, skip_pagination=True, collapse_transfers=collapsed
        )

    assert debit.id in rows and credit.id not in rows
    assert {key: leg.id for key, leg in collapsed.legs.items()} == {debit.id: credit.id}


async def test_collapsed_totals_ignore_a_transfer_made_after_the_count(stack, monkeypatch):  # noqa: F811
    data = await _seed(stack)
    monkeypatch.setattr(get_settings(), "row_security_enabled", True)
    me = data["a"]
    async with _session(stack, True, me["ws"], me["user"]) as session:
        _, before, _ = await _read(session, monkeypatch, True, me)
        new_transfer = _transfer(me)

        def then_commit_a_transfer(read):
            async def run(statement, *args, **kwargs):
                result = await read(statement, *args, **kwargs)
                if new_transfer and str(statement).startswith("SELECT") and "count(*)" in str(statement):
                    async with stack.owner() as other, other.begin():
                        other.add_all(new_transfer)
                    new_transfer.clear()
                return result
            return run

        monkeypatch.setattr(session, "scalar", then_commit_a_transfer(session.scalar))
        monkeypatch.setattr(session, "execute", then_commit_a_transfer(session.execute))
        collapsed = transaction_service.CollapsedTransfers()
        _, total, _ = await _read(session, monkeypatch, True, me, collapse_transfers=collapsed)

    assert not new_transfer
    assert (total, collapsed.transaction_total) == (before, before)
