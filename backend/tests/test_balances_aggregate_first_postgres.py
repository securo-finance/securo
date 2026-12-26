"""The aggregate-first balances return what the joined ones return (issue #2055).

With row security on, the account balances and the dashboard's per-account
sums are summed before they meet `accounts`. Each total is compared with the
joined form on the same session, by `EXCEPT ALL` both ways: under the
restricted role bound to a workspace (flag on) and as the owner (flag off).

Neither form reads person splits or category lines: they sum whole rows. The
rows that carry them are here to show the rewrite keeps it that way.
"""
from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select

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
from app.services import account_service, dashboard_service
from tests.test_row_security_postgres import stack  # noqa: F401  (fixture)

pytestmark = pytest.mark.asyncio


def _built(monkeypatch, aggregate_first: bool, build):
    """Build a query in one form, whatever the session it will run on."""
    with monkeypatch.context() as patch:
        patch.setattr(row_security, "enabled", lambda: aggregate_first)
        return build()


async def _seed(stack):  # noqa: F811
    today = app_today()
    last_month = today.replace(day=1) - timedelta(days=5)
    data: dict = {}
    async with stack.owner() as session, session.begin():
        users = {}
        for name in ("a", "b"):
            user = User(id=uuid.uuid4(), email=f"{name}@example.com", hashed_password="x", preferences={})
            session.add(user)
            await session.flush()
            workspace = Workspace(id=uuid.uuid4(), name=name, created_by_user_id=user.id)
            session.add(workspace)
            users[name] = (user, workspace)
        await session.flush()
        (ua, a), (ub, b) = users["a"], users["b"]

        def account(owner, workspace, name, **extra):
            row = Account(
                id=uuid.uuid4(), user_id=owner.id, workspace_id=workspace.id, name=name,
                type=extra.pop("type", "checking"), currency=extra.pop("currency", "BRL"),
                balance=Decimal("0"), **extra,
            )
            session.add(row)
            return row

        brl = account(ua, a, "Checking BRL")
        usd = account(ua, a, "Checking USD", currency="USD")
        card = account(ua, a, "Card", type="credit_card", credit_limit=Decimal("5000"))
        empty = account(ua, a, "Empty")
        # A sync stores the provider's code as it comes.
        lower = account(ua, a, "Synced eur", currency="eur")
        b_checking = account(ub, b, "B checking")
        ignored = Category(id=uuid.uuid4(), user_id=ua.id, workspace_id=a.id, name="Ignored", is_ignored=True)
        food = Category(id=uuid.uuid4(), user_id=ua.id, workspace_id=a.id, name="Food")
        home = Category(id=uuid.uuid4(), user_id=ua.id, workspace_id=a.id, name="Home")
        session.add_all([ignored, food, home])
        await session.flush()

        def txn(owner, workspace, acc, amount, kind, when, **extra):
            row = Transaction(
                id=uuid.uuid4(), user_id=owner.id, workspace_id=workspace.id, account_id=acc.id,
                description=f"{kind} {amount}", amount=Decimal(amount),
                currency=extra.pop("currency", acc.currency), type=kind, date=when,
                effective_date=when, source=extra.pop("source", "manual"),
                status=extra.pop("status", "posted"), **extra,
            )
            session.add(row)
            return row

        txn(ua, a, brl, "1000", "credit", last_month)
        txn(ua, a, brl, "300", "debit", today)
        txn(ua, a, brl, "40", "debit", today, status="pending")
        txn(ua, a, brl, "70", "debit", today, category_id=ignored.id)
        txn(ua, a, brl, "55", "debit", today, is_ignored=True)
        txn(ua, a, brl, "12", "debit", today + timedelta(days=3))
        # Foreign rows: one converted into the account's currency, one not yet,
        # one naming the account's own currency in lower case.
        txn(ua, a, brl, "100", "debit", last_month, currency="USD", amount_account=Decimal("512.34"))
        txn(ua, a, brl, "100", "debit", last_month, currency="EUR")
        txn(ua, a, brl, "8", "credit", today, currency="brl")
        txn(ua, a, usd, "250", "credit", last_month)
        txn(ua, a, usd, "900", "debit", last_month, currency="BRL", amount_account=Decimal("170.10"))
        txn(ua, a, lower, "75", "credit", last_month, currency="EUR")
        txn(ua, a, lower, "20", "debit", today, currency="USD", amount_account=Decimal("18.40"))
        txn(ua, a, card, "400", "debit", last_month)
        txn(ua, a, card, "65", "debit", today, status="pending")
        txn(ua, a, card, "150", "debit", today + timedelta(days=40))
        txn(ua, a, card, "30", "credit", today + timedelta(days=40))

        # Person splits and category lines on three rows: BRL, USD and the card.
        group = Group(id=uuid.uuid4(), user_id=ua.id, workspace_id=a.id, name="Trip", default_currency="BRL")
        session.add(group)
        await session.flush()
        friend = GroupMember(id=uuid.uuid4(), group_id=group.id, workspace_id=a.id, name="Friend")
        me = GroupMember(id=uuid.uuid4(), group_id=group.id, workspace_id=a.id, name="Me", is_self=True)
        session.add_all([friend, me])
        await session.flush()
        for acc, amount in ((brl, "200"), (usd, "80"), (card, "120")):
            row = txn(ua, a, acc, amount, "debit", last_month, has_category_lines=True)
            await session.flush()
            half = Decimal(amount) / 2
            session.add_all([
                TransactionSplit(transaction_id=row.id, workspace_id=a.id, group_member_id=friend.id,
                                 share_amount=half),
                TransactionSplit(transaction_id=row.id, workspace_id=a.id, group_member_id=me.id,
                                 share_amount=half),
                TransactionCategoryLine(workspace_id=a.id, transaction_id=row.id, category_id=food.id,
                                        amount=half, position=0),
                TransactionCategoryLine(workspace_id=a.id, transaction_id=row.id, category_id=ignored.id,
                                        amount=half, position=1),
            ])

        # Shared both ways: a row of B's split with A's person, a row of A's
        # split with B's person, and a row B wrote into A's account.
        for owner, workspace, acc, other in ((ub, b, b_checking, ua), (ua, a, brl, ub)):
            shared_group = Group(id=uuid.uuid4(), user_id=owner.id, workspace_id=workspace.id, name="Shared")
            session.add(shared_group)
            await session.flush()
            member = GroupMember(
                id=uuid.uuid4(), group_id=shared_group.id, workspace_id=workspace.id, name="Other",
                linked_user_id=other.id,
            )
            session.add(member)
            row = txn(owner, workspace, acc, "60", "debit", last_month)
            await session.flush()
            session.add(TransactionSplit(
                transaction_id=row.id, workspace_id=workspace.id, group_member_id=member.id,
                share_amount=Decimal("30"),
            ))
        txn(ub, b, brl, "25", "debit", today)
        data.update(a=a, b=b, ua=ua, ub=ub, empty=empty, brl=brl, usd=usd, card=card, lower=lower)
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


async def _same(session, joined, first):
    """`EXCEPT ALL` both ways, per account id and in total."""
    for left, right in ((joined, first), (first, joined)):
        account_id, total = list(left.c)[:2]
        other_id, other_total = list(right.c)[:2]
        extra = (await session.execute(
            select(account_id, total).except_all(select(other_id, other_total))
        )).all()
        assert extra == [], extra
    totals = [(await session.execute(select(func.sum(list(sq.c)[1])))).scalar() for sq in (joined, first)]
    assert totals[0] == totals[1]
    return {row[0]: row[1] for row in (await session.execute(select(*list(joined.c)[:2]))).all()}


@pytest.mark.parametrize("row_security_on", [True, False], ids=["rls-on", "rls-off"])
@pytest.mark.parametrize("viewer", ["a", "b"])
async def test_balances_match_the_joined_queries(stack, monkeypatch, row_security_on, viewer):  # noqa: F811
    data = await _seed(stack)
    monkeypatch.setattr(get_settings(), "row_security_enabled", row_security_on)
    workspace, user = data[viewer], data["u" + viewer]
    today = app_today()
    async with _session(stack, row_security_on, workspace, user) as session:
        ids = await account_service._account_ids_in_scope(session, workspace.id)
        assert ids
        joined = _built(monkeypatch, False, lambda: account_service._balance_subqueries(today, ids))
        first = _built(monkeypatch, True, lambda: account_service._balance_subqueries(today, ids))
        read = [await _same(session, j, f) for j, f in zip(joined[:3], first[:3])]

        rows = {}
        for aggregate_first in (False, True):
            query = _built(
                monkeypatch, aggregate_first,
                lambda: account_service._accounts_with_balances_query(workspace.id, ids, today),
            )
            rows[aggregate_first] = (await session.execute(query.order_by(Account.name))).all()
        assert [tuple(r)[2:] for r in rows[False]] == [tuple(r)[2:] for r in rows[True]]

        if viewer == "a":
            current, previous, future = read
            # The comparison is not over empty sets: the account with no rows is
            # only on the LEFT JOIN arm, and the others hold real totals.
            assert data["empty"].id in ids and data["empty"].id not in current
            assert current[data["card"].id] == Decimal("-585")
            assert current[data["lower"].id] == Decimal("75") - Decimal("18.40")
            assert future[data["card"].id] == Decimal("150")
            assert previous[data["usd"].id] == Decimal("250") - Decimal("170.10") - Decimal("80")
            by_name = {r[0].name: r for r in rows[True]}
            assert by_name["Empty"][2] == 0


DASHBOARD_FILTERS = {
    "manual": lambda today: (Transaction.date <= today, Transaction.status == "posted"),
    "manual with pending": lambda today: (Transaction.date <= today,),
    "connected delta": lambda today: (
        Transaction.date > today - timedelta(days=60), Transaction.date <= today,
        Transaction.status == "posted",
    ),
    "connected pending": lambda today: (Transaction.date <= today, Transaction.status == "pending"),
}


@pytest.mark.parametrize("row_security_on", [True, False], ids=["rls-on", "rls-off"])
@pytest.mark.parametrize("filters", list(DASHBOARD_FILTERS))
async def test_dashboard_sums_match_the_joined_query(stack, monkeypatch, row_security_on, filters):  # noqa: F811
    data = await _seed(stack)
    monkeypatch.setattr(get_settings(), "row_security_enabled", row_security_on)
    today = app_today()
    ids = [data[name].id for name in ("brl", "usd", "card", "empty", "lower")]
    where = DASHBOARD_FILTERS[filters](today)
    async with _session(stack, row_security_on, data["a"], data["ua"]) as session:
        joined, first = (
            _built(monkeypatch, form, lambda: dashboard_service._account_totals_query(ids, *where)).subquery()
            for form in (False, True)
        )
        sums = await _same(session, joined, first)
        assert data["empty"].id not in sums
        if filters != "connected pending":
            assert sums[data["brl"].id] != 0

        totals = {}
        for aggregate_first in (False, True):
            with monkeypatch.context() as patch:
                patch.setattr(row_security, "enabled", lambda: aggregate_first)
                totals[aggregate_first] = await dashboard_service._total_balance_by_currency(
                    session, data["a"].id, today
                )
        assert totals[False] == totals[True] and totals[False]
