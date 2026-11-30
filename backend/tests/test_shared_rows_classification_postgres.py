"""Shared rows keep their owner's classification under row security (#2080).

A row shared from another workspace counts as income or expense, or is left
out, by its own category and category lines, the way its owner's totals see
it. With row security on, `categories` and `transaction_category_lines` only
show the bound workspace, so a foreign transfer-like or ignored category
fell out of the `NOT IN` test and a foreign split row lost its lines: the
money moved from "excluded" into income and expense. Row security off is the
reference; each total must come out the same in both modes, and nothing but
the classification of the foreign rows may become readable.
"""
from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select, text

from app.core import row_security
from app.core.app_clock import app_today
from app.core.config import get_settings
from app.models.account import Account
from app.models.category import Category
from app.models.group import Group, GroupMember
from app.models.transaction import Transaction
from app.models.transaction_category_line import TransactionCategoryLine
from app.models.transaction_split import TransactionSplit
from app.models.user import User
from app.models.workspace import Workspace
from app.services import transaction_service
from app.services._query_filters import (
    counts_as_pnl,
    line_category_id,
    viewer_shared_pnl,
    viewer_shared_spending_by_category,
)
from tests.test_row_security_postgres import stack  # noqa: F401  (fixture)

pytestmark = pytest.mark.asyncio


async def _seed(stack):  # noqa: F811
    today = app_today()
    when = today.replace(day=1) if today.day > 1 else today
    people: dict = {}
    async with stack.owner() as session, session.begin():
        for name in ("a", "b"):
            user = User(id=uuid.uuid4(), email=f"{name}@example.com", hashed_password="x", preferences={})
            session.add(user)
            await session.flush()
            ws = Workspace(id=uuid.uuid4(), name=name, created_by_user_id=user.id)
            session.add(ws)
            await session.flush()
            account = Account(
                id=uuid.uuid4(), user_id=user.id, workspace_id=ws.id, name=f"{name} checking",
                type="checking", currency="BRL", balance=Decimal("0"),
            )
            cats = {
                "food": Category(id=uuid.uuid4(), user_id=user.id, workspace_id=ws.id, name=f"{name} Food"),
                "transfer": Category(id=uuid.uuid4(), user_id=user.id, workspace_id=ws.id,
                                     name=f"{name} Investments", treat_as_transfer=True),
                "ignored": Category(id=uuid.uuid4(), user_id=user.id, workspace_id=ws.id,
                                    name=f"{name} Ignored", is_ignored=True),
            }
            session.add(account)
            session.add_all(cats.values())
            people[name] = dict(user=user, ws=ws, account=account, cats=cats, rows={})
        await session.flush()

        def txn(who, key, amount, category=None, kind="debit", **extra):
            p = people[who]
            row = Transaction(
                id=uuid.uuid4(), user_id=p["user"].id, workspace_id=p["ws"].id, account_id=p["account"].id,
                description=f"{who} {key}", amount=Decimal(amount), currency="BRL",
                amount_primary=Decimal(amount), type=kind, date=when, effective_date=when,
                source="manual", status="posted",
                category_id=p["cats"][category].id if category else None, **extra,
            )
            session.add(row)
            p["rows"][key] = row
            return row

        # B's rows that A receives a share of: one per way of leaving P/L,
        # a split row with a transfer-like line, and a plain expense and income.
        txn("b", "transfer", "100", "transfer")
        txn("b", "ignored", "50", "ignored")
        split = txn("b", "split", "200", has_category_lines=True)
        txn("b", "food", "40", "food")
        txn("b", "refund", "30", "food", kind="credit")
        # A's own rows, one of them shared to a group of A's with B.
        txn("a", "own_food", "60", "food")
        txn("a", "own_transfer", "80", "transfer")
        await session.flush()
        session.add_all([
            TransactionCategoryLine(workspace_id=people["b"]["ws"].id, transaction_id=split.id,
                                    category_id=people["b"]["cats"]["food"].id, amount=Decimal("70"),
                                    position=0),
            TransactionCategoryLine(workspace_id=people["b"]["ws"].id, transaction_id=split.id,
                                    category_id=people["b"]["cats"]["transfer"].id, amount=Decimal("130"),
                                    position=1),
        ])

        def share(owner, other, keys):
            p = people[owner]
            group = Group(id=uuid.uuid4(), user_id=p["user"].id, workspace_id=p["ws"].id, name="Shared",
                          default_currency="BRL")
            session.add(group)
            member = GroupMember(id=uuid.uuid4(), group_id=group.id, workspace_id=p["ws"].id, name="Other",
                                 linked_user_id=people[other]["user"].id)
            me = GroupMember(id=uuid.uuid4(), group_id=group.id, workspace_id=p["ws"].id, name="Me",
                             is_self=True)
            session.add_all([member, me])
            for key in keys:
                row = p["rows"][key]
                half = row.amount / 2
                session.add_all([
                    TransactionSplit(transaction_id=row.id, workspace_id=p["ws"].id, group_member_id=member.id,
                                     share_amount=half),
                    TransactionSplit(transaction_id=row.id, workspace_id=p["ws"].id, group_member_id=me.id,
                                     share_amount=half),
                ])

        await session.flush()
        share("b", "a", ["transfer", "ignored", "split", "food", "refund"])
        share("a", "b", ["own_food"])
    return people, when


@asynccontextmanager
async def _session(stack, row_security_on: bool, viewer):  # noqa: F811
    if row_security_on:
        async with stack.app() as session, session.begin():
            await row_security.bind_workspace(session, viewer["ws"].id, viewer["user"].id)
            yield session
    else:
        async with stack.owner() as session, session.begin():
            yield session


async def _totals(stack, monkeypatch, row_security_on, viewer, month_start, month_end):  # noqa: F811
    monkeypatch.setattr(get_settings(), "row_security_enabled", row_security_on)
    async with _session(stack, row_security_on, viewer) as session:
        _, total, summary = await transaction_service.get_transactions(
            session, viewer["ws"].id, viewer["user"].id, limit=50, include_summary=True,
            primary_currency="BRL",
        )
        args = (session, viewer["user"].id, month_start, month_end)
        common = dict(exclude_workspace_id=viewer["ws"].id)
        shared = {
            "pnl_nominal": await viewer_shared_pnl(*args, **common),
            "pnl_primary": await viewer_shared_pnl(*args, primary_currency="BRL", **common),
            "by_category_nominal": await viewer_shared_spending_by_category(*args, **common),
            "by_category_primary": await viewer_shared_spending_by_category(
                *args, primary_currency="BRL", **common
            ),
        }
    return total, summary, shared


def _month(when):
    start = when.replace(day=1)
    end = (start + timedelta(days=32)).replace(day=1)
    return start, end


@pytest.mark.parametrize("viewer_name", ["a", "b"])
async def test_summary_is_the_same_in_both_modes(stack, monkeypatch, viewer_name):  # noqa: F811
    people, when = await _seed(stack)
    viewer = people[viewer_name]
    start, end = _month(when)
    off_total, off_summary, _ = await _totals(stack, monkeypatch, False, viewer, start, end)
    on_total, on_summary, _ = await _totals(stack, monkeypatch, True, viewer, start, end)

    assert on_total == off_total
    assert on_summary == off_summary


async def test_reference_leaves_foreign_transfer_and_ignored_money_out(stack, monkeypatch):  # noqa: F811
    """Pins the reference itself, so a fix cannot match a wrong one."""
    people, when = await _seed(stack)
    start, end = _month(when)
    _, summary, shared = await _totals(stack, monkeypatch, False, people["a"], start, end)

    # A's halves of B's rows: transfer 50, ignored 25, split 100 (35 food +
    # 65 transfer), food 20, refund 15; A's own food row is split with B, so
    # A's half (30) counts; A's own transfer counts whole as excluded.
    assert summary["income"] == Decimal("15")
    assert summary["expense"] == Decimal("30") + Decimal("20") + Decimal("35")
    assert summary["excluded"] == Decimal("80") + Decimal("50") + Decimal("25") + Decimal("65")
    # The shared projections read the row's own category (they do not split
    # by lines): the split row has none, so its half counts as an expense.
    assert shared["pnl_nominal"] == (15.0, 20.0 + 100.0)
    assert shared["by_category_nominal"] == {
        people["b"]["cats"]["food"].id: 20.0,
        None: 100.0,
    }


async def test_shared_totals_are_the_same_in_both_modes(stack, monkeypatch):  # noqa: F811
    people, when = await _seed(stack)
    viewer = people["a"]
    start, end = _month(when)
    _, _, off_shared = await _totals(stack, monkeypatch, False, viewer, start, end)
    _, _, on_shared = await _totals(stack, monkeypatch, True, viewer, start, end)

    assert on_shared == off_shared


async def test_foreign_categories_stay_unreadable(stack, monkeypatch):  # noqa: F811
    """The fix may answer how a shared row is classified, nothing more."""
    people, _ = await _seed(stack)
    a, b = people["a"], people["b"]
    async with _session(stack, True, a) as session:
        names = (await session.execute(
            select(Category.name).where(Category.workspace_id == b["ws"].id)
        )).scalars().all()
        lines = (await session.execute(
            select(TransactionCategoryLine.id).where(TransactionCategoryLine.workspace_id == b["ws"].id)
        )).scalars().all()
        # The functions answer with ids and an amount out of P/L, nothing else.
        outside = await session.execute(text("SELECT * FROM securo_shared_outside_pnl(true)"))
        assert list(outside.keys()) == ["securo_shared_outside_pnl"]
        assert {row[0] for row in outside} == {b["rows"][k].id for k in ("transfer", "ignored")}
        split = await session.execute(text("SELECT * FROM securo_shared_split_outside()"))
        assert list(split.keys()) == ["transaction_id", "outside"]
        assert split.all() == [(b["rows"]["split"].id, Decimal("130"))]
    assert names == []
    assert lines == []
    # Without a person (an access token's request), nothing is shared.
    async with stack.app() as session, session.begin():
        await row_security.bind_workspace(session, a["ws"].id)
        for function in ("securo_shared_outside_pnl(true)", "securo_shared_split_outside()"):
            assert (await session.execute(text(f"SELECT * FROM {function}"))).all() == []
    async with stack.owner() as session:
        for signature in ("securo_shared_outside_pnl(boolean)", "securo_shared_split_outside()"):
            public = await session.scalar(text(
                f"SELECT has_function_privilege('public', '{signature}', 'EXECUTE')"
            ))
            assert public is False, signature


async def test_off_calls_neither_function(monkeypatch):
    monkeypatch.setattr(get_settings(), "row_security_enabled", False)
    for category in (Transaction.category_id, line_category_id()):
        assert "securo_shared" not in str(select(Transaction.id).where(counts_as_pnl(category)))
