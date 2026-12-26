"""Global search reads its transaction scope as a UNION ALL (issue #2100).

The scope is this workspace's rows plus the viewer's shares of rows from other
workspaces. As one `OR` it hid the workspace_id index, so every search read the
whole table. Now it is two arms, like the transactions list (#2076): the hits
must stay the same, newest first, under row security on and off, from each
side of a share.
"""
from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import event

from app.core.config import get_settings
from app.models.transaction import Transaction
from app.services import search_service
from tests.test_row_security_postgres import stack  # noqa: F401  (fixture)
from tests.test_transactions_list_union_postgres import _seed, _session

pytestmark = pytest.mark.asyncio


def _hits(results):
    return [hit for hit in results if hit["type"] == "transaction"]


def _expected(data, viewer, term):
    """The rows the viewer may find: their own and the two shared to them."""
    me, other = data[viewer], data["b" if viewer == "a" else "a"]
    shared_in = [other["rows"][1], other["rows"][8]] if viewer == "a" else [
        other["rows"][2], other["rows"][-1],
    ]
    return [row for row in me["rows"] + shared_in if term in row.description]


@pytest.mark.parametrize("row_security_on", [True, False], ids=["rls-on", "rls-off"])
@pytest.mark.parametrize("viewer", ["a", "b"])
@pytest.mark.parametrize("term", ["debit", " 1"])
async def test_search_finds_own_and_shared_rows_newest_first(
    stack, monkeypatch, row_security_on, viewer, term,  # noqa: F811
):
    data = await _seed(stack)
    monkeypatch.setattr(get_settings(), "row_security_enabled", row_security_on)
    me = data[viewer]
    expected = _expected(data, viewer, term)
    assert len(expected) > 3

    async with _session(stack, row_security_on, me["ws"], me["user"]) as session:
        everything = _hits(await search_service.search_all(
            session, me["ws"].id, me["user"].id, term, per_type_limit=100,
        ))
        newest = _hits(await search_service.search_all(
            session, me["ws"].id, me["user"].id, term, per_type_limit=3,
        ))

    found = [hit["id"] for hit in everything]
    assert len(found) == len(set(found))
    assert set(found) == {str(row.id) for row in expected}
    # Nothing of C's, which nobody shared with the viewer.
    assert not set(found) & {str(row.id) for row in data["c"]["rows"]}
    dates = [hit["date"] for hit in everything]
    assert dates == sorted(dates, reverse=True)
    # The cut keeps the newest across both arms.
    top_dates = sorted((row.date.isoformat() for row in expected), reverse=True)[:3]
    assert [hit["date"] for hit in newest] == top_dates
    assert {hit["id"] for hit in newest} <= set(found)


async def test_search_reads_the_workspace_through_its_index(stack):  # noqa: F811
    """The workspace's rows come through ix_transactions_workspace_id, not a
    scan of every workspace's transactions."""
    data = await _seed(stack)
    me = data["a"]
    async with stack.owner() as session, session.begin():
        # Enough rows elsewhere that the scope has to be narrowed by workspace.
        today = me["rows"][0].date
        session.add_all([
            Transaction(
                user_id=data["c"]["user"].id, workspace_id=data["c"]["ws"].id,
                account_id=data["c"]["account"].id, description=f"c debit {i}",
                amount=Decimal("1"), currency="BRL", type="debit",
                date=today - timedelta(days=i % 300), effective_date=today, source="manual",
                status="posted",
            )
            for i in range(2000)
        ])

    statements: list[tuple[str, tuple]] = []
    async with stack.owner() as session, session.begin():
        conn = await session.connection()
        await conn.exec_driver_sql("ANALYZE transactions")
        await conn.exec_driver_sql("SET LOCAL enable_seqscan = off")

        def grab(_conn, _cursor, statement, parameters, _context, _many):
            if "ILIKE" in statement.upper() and "FROM transactions" in statement:
                statements.append((statement, parameters))

        event.listen(conn.sync_connection, "before_cursor_execute", grab)
        try:
            await search_service.search_all(session, me["ws"].id, me["user"].id, "debit")
        finally:
            event.remove(conn.sync_connection, "before_cursor_execute", grab)

        assert statements
        statement, parameters = statements[0]
        plan = "\n".join(
            row[0] for row in (await conn.exec_driver_sql("EXPLAIN " + statement, parameters)).all()
        )
    assert "ix_transactions_workspace_id" in plan, plan
