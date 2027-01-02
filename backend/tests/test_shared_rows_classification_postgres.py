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
from typing import cast

import pytest
from sqlalchemy import func, insert, literal, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.sql.expression import ClauseElement, Executable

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
from app.services import report_service, transaction_service
from app.services._query_filters import (
    account_counts_in_reports,
    counts_as_pnl,
    counts_as_user_pnl_row,
    is_money_back,
    is_transfer_row,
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
        # A's second workspace: A owns the rows shared from "a", and none of
        # them is in this workspace's list, nor in its totals.
        a = people["a"]
        a2 = Workspace(id=uuid.uuid4(), name="a2", created_by_user_id=a["user"].id)
        session.add(a2)
        await session.flush()
        a2_account = Account(
            id=uuid.uuid4(), user_id=a["user"].id, workspace_id=a2.id, name="a2 checking",
            type="checking", currency="BRL", balance=Decimal("0"),
        )
        a2_food = Category(id=uuid.uuid4(), user_id=a["user"].id, workspace_id=a2.id, name="a2 Food")
        session.add_all([a2_account, a2_food])
        people["a2"] = dict(user=a["user"], ws=a2, account=a2_account, cats={"food": a2_food}, rows={})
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
        split_out = txn("b", "split_out", "90", has_category_lines=True)
        txn("b", "food", "40", "food")
        txn("b", "refund", "30", "food", kind="credit")
        # A's own rows, two of them shared to a group of A's with B.
        txn("a", "own_food", "60", "food")
        txn("a", "own_transfer", "80", "transfer")
        own_split = txn("a", "own_split", "100", has_category_lines=True)
        txn("a2", "a2_food", "10", "food")
        await session.flush()

        def lines(who, row, *parts):
            p = people[who]
            session.add_all([
                TransactionCategoryLine(workspace_id=p["ws"].id, transaction_id=row.id,
                                        category_id=p["cats"][category].id, amount=Decimal(amount),
                                        position=position)
                for position, (category, amount) in enumerate(parts)
            ])

        # Partly out of P/L, and wholly out by two different lines.
        lines("b", split, ("food", "70"), ("transfer", "130"))
        lines("b", split_out, ("transfer", "50"), ("ignored", "40"))
        lines("a", own_split, ("food", "40"), ("transfer", "60"))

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
        share("b", "a", ["transfer", "ignored", "split", "split_out", "food", "refund"])
        share("a", "b", ["own_food", "own_split"])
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


async def _list(stack, monkeypatch, row_security_on, viewer, **filters):  # noqa: F811
    monkeypatch.setattr(get_settings(), "row_security_enabled", row_security_on)
    async with _session(stack, row_security_on, viewer) as session:
        rows, total, summary = await transaction_service.get_transactions(
            session, viewer["ws"].id, viewer["user"].id, limit=50, include_summary=True,
            primary_currency="BRL", **filters,
        )
    return sorted(row.description for row in rows), total, summary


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


FILTERS = {
    "none": {},
    "transfer": {"txn_type": "transfer"},
    "income": {"txn_type": "income"},
    "expense": {"txn_type": "expense"},
    "user_pnl_only": {"user_pnl_only": True},
    "exclude_ignored": {"exclude_ignored": True},
}


# "a2" is A in another workspace of A's: A owns the split rows shared from
# "a", which are readable there under row security but not in its list.
@pytest.mark.parametrize("filter_name", FILTERS)
@pytest.mark.parametrize("viewer_name", ["a", "b", "a2"])
async def test_list_is_the_same_in_both_modes(stack, monkeypatch, viewer_name, filter_name):  # noqa: F811
    people, _ = await _seed(stack)
    viewer = people[viewer_name]
    off = await _list(stack, monkeypatch, False, viewer, **FILTERS[filter_name])
    on = await _list(stack, monkeypatch, True, viewer, **FILTERS[filter_name])

    assert on == off


async def test_owner_in_another_workspace_counts_only_what_its_list_shows(stack, monkeypatch):  # noqa: F811
    """A's own shared split row stays out of a2's totals in both modes."""
    people, _ = await _seed(stack)
    for row_security_on in (False, True):
        rows, total, summary = await _list(stack, monkeypatch, row_security_on, people["a2"])
        assert "a own_split" not in rows
        assert total == 7  # a2's own row and B's six shared rows
        assert summary == {
            "income": Decimal("0"),
            "expense": Decimal("10") + Decimal("20") + Decimal("35") - Decimal("15"),
            "net": -Decimal("50"),
            "excluded": Decimal("50") + Decimal("25") + Decimal("65") + Decimal("45"),
        }, row_security_on


async def test_reference_leaves_foreign_transfer_and_ignored_money_out(stack, monkeypatch):  # noqa: F811
    """Pins the reference itself, so a fix cannot match a wrong one."""
    people, when = await _seed(stack)
    start, end = _month(when)
    _, summary, shared = await _totals(stack, monkeypatch, False, people["a"], start, end)

    # A's halves of B's rows: transfer 50, ignored 25, split 100 (35 food +
    # 65 transfer), split_out 45 (25 transfer + 20 ignored), food 20, refund
    # 15; A's own food and split rows are split with B, so A's halves count
    # (30, and 20 food + 30 transfer); A's own transfer counts whole as
    # excluded.
    assert summary["income"] == Decimal("0")
    # The refund is filed in food, so it comes off spending (#1177).
    assert summary["expense"] == (
        Decimal("30") + Decimal("20") + Decimal("35") + Decimal("20") - Decimal("15")
    )
    assert summary["excluded"] == (
        Decimal("80") + Decimal("50") + Decimal("25") + Decimal("65") + Decimal("45") + Decimal("30")
    )
    # The shared projections read the row's own category (they do not split
    # by lines): the split rows have none, so their halves count as expenses.
    assert shared["pnl_nominal"] == (0.0, 20.0 + 100.0 + 45.0 - 15.0)
    assert shared["by_category_nominal"] == {
        people["b"]["cats"]["food"].id: 5.0,
        None: 145.0,
    }


async def test_reference_filters(stack, monkeypatch):  # noqa: F811
    """Pins what each filter keeps for A, with row security off."""
    people, _ = await _seed(stack)
    a = people["a"]

    rows, total, summary = await _list(stack, monkeypatch, False, a, txn_type="transfer")
    assert rows == ["a own_split", "a own_transfer", "b split", "b split_out", "b transfer"]
    assert summary["income"] == summary["expense"] == Decimal("0")
    # Only the transfer-like parts: 30 + 80, and B's 65 + 25 + 50.
    assert summary["excluded"] == Decimal("250")

    rows, total, summary = await _list(stack, monkeypatch, False, a, user_pnl_only=True)
    assert rows == ["a own_food", "a own_split", "b food", "b refund", "b split"]
    assert (summary["income"], summary["expense"], summary["excluded"]) == (
        Decimal("0"), Decimal("90"), Decimal("30") + Decimal("65"),
    )

    rows, total, _ = await _list(stack, monkeypatch, False, a, exclude_ignored=True)
    assert "b ignored" not in rows
    assert total == 8


async def test_shared_totals_are_the_same_in_both_modes(stack, monkeypatch):  # noqa: F811
    people, when = await _seed(stack)
    viewer = people["a"]
    start, end = _month(when)
    _, _, off_shared = await _totals(stack, monkeypatch, False, viewer, start, end)
    _, _, on_shared = await _totals(stack, monkeypatch, True, viewer, start, end)

    assert on_shared == off_shared


async def test_restricted_account_filter_uses_shared_classification(monkeypatch):
    monkeypatch.setattr(get_settings(), "row_security_enabled", True)
    implicit = str(select(Transaction.id).where(account_counts_in_reports()))
    assert "securo_shared_classification()" in implicit
    assert ".account_excluded" in implicit
    for ids in ([], [uuid.uuid4()]):
        assert "securo_shared" not in str(select(Transaction.id).where(account_counts_in_reports(ids)))


async def test_hidden_parent_exclusion_preserves_shared_rows(stack, monkeypatch):  # noqa: F811
    people, when = await _seed(stack)
    viewer, owner = people["a2"], people["b"]
    start, end = _month(when)
    async with stack.owner() as session, session.begin():
        user = await session.merge(viewer["user"])
        user.preferences = {"currency_display": "BRL"}

    async def expenses():
        monkeypatch.setattr(get_settings(), "row_security_enabled", True)
        async with _session(stack, True, viewer) as session:
            assert await session.scalar(select(Account.id).where(Account.id == owner["account"].id)) is None
            report = await report_service.get_income_expenses_report(
                session, viewer["ws"].id, viewer["user"].id, currency="BRL", start_date=start, end_date=when,
            )
            return next(b.value for b in report.summary.breakdowns if b.key == "expenses")

    before, _, _ = await _list(stack, monkeypatch, True, viewer)
    assert "b food" in before and "b split" in before
    assert await expenses() > 10
    async with stack.owner() as session, session.begin():
        account = await session.merge(owner["account"])
        account.exclude_from_reports = True

    assert await expenses() == 10
    off = await _totals(stack, monkeypatch, False, viewer, start, end)
    on = await _totals(stack, monkeypatch, True, viewer, start, end)
    assert on == off
    assert on[1]["expense"] == 10
    assert on[2] == {
        "pnl_nominal": (0, 0), "pnl_primary": (0, 0),
        "by_category_nominal": {}, "by_category_primary": {},
    }
    after, _, _ = await _list(stack, monkeypatch, True, viewer)
    assert after == before
    counting, _, _ = await _list(stack, monkeypatch, True, viewer, user_pnl_only=True)
    assert counting == ["a2 a2_food"]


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
        # The function answers flags and amounts per row, nothing else, and
        # only for the rows of another workspace shared with the viewer.
        result = await session.execute(text("SELECT * FROM securo_shared_classification()"))
        assert list(result.keys()) == [
            "transaction_id", "transfer", "ignored", "lines_counting", "transfer_amount", "outside_amount",
            "money_back", "money_back_amount", "account_excluded",
        ]
        rows = {row[0]: tuple(row[1:]) for row in result}
    assert names == []
    assert lines == []
    by_key = {b["rows"][k].id: k for k in b["rows"]}
    # A's own split row in "a" is shared to a group of A's, but it is A's
    # workspace that is bound here, so it is not answered.
    assert {by_key[i]: flags for i, flags in rows.items()} == {
        "transfer": (True, False, None, None, None, False, None, False),
        "ignored": (False, True, None, None, None, False, None, False),
        "split": (False, False, True, Decimal("130"), Decimal("130"), False, None, False),
        "split_out": (False, False, False, Decimal("50"), Decimal("90"), False, None, False),
        "refund": (False, False, None, None, None, True, None, False),
    }
    # Without a person (an access token's request), nothing is shared.
    async with stack.app() as session, session.begin():
        await row_security.bind_workspace(session, a["ws"].id)
        assert (await session.execute(text("SELECT * FROM securo_shared_classification()"))).all() == []
    async with stack.owner() as session:
        public = await session.scalar(text(
            "SELECT has_function_privilege('public', 'securo_shared_classification()', 'EXECUTE')"
        ))
        assert public is False


async def test_a_split_shared_credit_is_read_line_by_line_in_both_modes(stack, monkeypatch):  # noqa: F811
    """Part pay, part refund, part transfer: each line of a credit shared from
    another workspace goes to its own total, lines hidden or not (#1177)."""
    people, _ = await _seed(stack)
    b = people["b"]
    async with stack.owner() as session, session.begin():
        pay = Category(id=uuid.uuid4(), user_id=b["user"].id, workspace_id=b["ws"].id,
                       name="b Pay", is_income=True)
        session.add(pay)
        row = await session.get(Transaction, b["rows"]["refund"].id)
        row.category_id = None
        row.has_category_lines = True
        await session.flush()
        for position, (category_id, amount) in enumerate(
            ((pay.id, "10"), (b["cats"]["food"].id, "14"), (b["cats"]["transfer"].id, "6"))
        ):
            session.add(TransactionCategoryLine(
                workspace_id=b["ws"].id, transaction_id=row.id, category_id=category_id,
                amount=Decimal(amount), position=position,
            ))
    off = await _list(stack, monkeypatch, False, people["a"])
    on = await _list(stack, monkeypatch, True, people["a"])
    assert on == off
    # A's halves: 5 of income, 7 off the 105 spent, 3 more set aside.
    assert (on[2]["income"], on[2]["expense"], on[2]["excluded"]) == (
        Decimal("5"), Decimal("98"), Decimal("298"),
    )


class _Explain(Executable, ClauseElement):
    inherit_cache = False

    def __init__(self, statement):
        self.statement = statement


@compiles(_Explain, "postgresql")
def _compile_explain(element, compiler, **kw):
    return "EXPLAIN (FORMAT JSON) " + compiler.process(element.statement, **kw)


def _scans(node):
    yield node
    for child in node.get("Plans", []):
        yield from _scans(child)


async def test_lines_correction_reads_the_shared_rows_by_key(stack, monkeypatch):  # noqa: F811
    """The summary's split correction finds its few shared rows through the
    primary key, not by scanning every transaction the database holds (#753)."""
    people, _ = await _seed(stack)
    table = Transaction.__table__
    async with stack.owner() as session, session.begin():
        # A long history of the viewer's own: none of it is shared, so none
        # of it is what the correction looks for.
        source = people["a"]["rows"]["own_food"].id
        n = func.generate_series(1, 20000).table_valued("n")
        await session.execute(insert(Transaction).from_select(
            [c.name for c in table.columns],
            select(*(func.gen_random_uuid() if c.name == "id" else c for c in table.columns))
            .select_from(table)
            .join(n, literal(True))
            .where(table.c.id == source),
        ))
    async with stack.owner() as session, session.begin():
        # Only this test's schema: a bare ANALYZE walks every schema in the
        # database and can deadlock with another worker's DROP SCHEMA teardown.
        tables = (await session.execute(text(
            "SELECT quote_ident(tablename) FROM pg_tables WHERE schemaname = current_schema()"
        ))).scalars().all()
        await session.execute(text("ANALYZE " + ", ".join(tables)))

    plans = []
    original = transaction_service._shared_lines_share

    class Explaining:
        def __init__(self, session):
            self.session = session

        async def execute(self, statement):
            plans.append((await self.session.execute(_Explain(statement))).scalar_one()[0]["Plan"])
            return await self.session.execute(statement)

    async def explained(session, *args, **kwargs):
        return await original(cast(AsyncSession, Explaining(session)), *args, **kwargs)

    for name in ("none", "transfer"):
        off = await _list(stack, monkeypatch, False, people["a"], **FILTERS[name])
        with monkeypatch.context() as patched:
            patched.setattr(transaction_service, "_shared_lines_share", explained)
            on = await _list(stack, monkeypatch, True, people["a"], **FILTERS[name])
        # Same total and summary as row security off (the page differs: the
        # long history is ordered by date only).
        assert on[1:] == off[1:], name

    assert len(plans) == 2
    for plan in plans:
        full = [
            node for node in _scans(plan)
            if node.get("Relation Name") == "transactions" and node["Node Type"] == "Seq Scan"
        ]
        assert full == [], full


async def test_off_calls_neither_function(monkeypatch):
    monkeypatch.setattr(get_settings(), "row_security_enabled", False)
    for clause in (
        counts_as_pnl(Transaction.category_id),
        counts_as_pnl(line_category_id()),
        counts_as_user_pnl_row(),
        is_transfer_row(),
        is_money_back(Transaction.category_id),
    ):
        assert "securo_shared" not in str(select(Transaction.id).where(clause))
