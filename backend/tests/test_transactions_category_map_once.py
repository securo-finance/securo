"""Internal QA task 663: the transactions list resolves the categories of
rows shared from another workspace onto the viewer's once per request.

Since #1931 the "Uncategorized" drill-down (with shared parts) and the
category filter read the viewer's categories and the shared rows' foreign
categories again at every step: once to find the mapped ones, again inside
the matcher, again for a direct drill-down and again to remap the page.
On a 36-month range that took the list from 1.3 s to over 2 s. The answers
must stay the same; only the reads go.
"""

from datetime import date, timedelta

import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.transaction_service import get_transactions
from tests.test_cross_workspace_group_shares import (
    _make_category,
    _record_split_expense,
    _trip_group,
)


def _category_map_reads(statements: list[str]) -> tuple[int, int]:
    """(reads of the viewer's categories, reads of categories by id) issued
    by the mapping, leaving out the ORM's eager loads of a row's category."""
    standalone = [
        s for s in statements
        if s.lstrip().startswith("SELECT categories.")
        and "FROM categories" in s
        and "JOIN" not in s
        and " AS categories_" not in s
    ]
    viewer = [s for s in standalone if "categories.workspace_id = " in s]
    by_id = [s for s in standalone if "categories.workspace_id = " not in s]
    return len(viewer), len(by_id)


async def _scenario(session, test_user, test_workspace):
    _group, me, friend, guest, guest_ws = await _trip_group(
        session, test_user, test_workspace, linked_self=False
    )
    viewer_food = await _make_category(
        session, test_user, test_workspace, "Food & Dining", "#F97316"
    )
    guest_food_pt = await _make_category(session, guest, guest_ws, "Alimentação", "#10B981")
    guest_only = await _make_category(session, guest, guest_ws, "Guest-Only Tag", "#6366F1")
    await _record_split_expense(
        session, test_user, test_workspace, [me, friend], "80.00", "Own dinner",
        category=viewer_food,
    )
    await _record_split_expense(
        session, guest, guest_ws, [me, friend], "100.00", "Shared lunch",
        category=guest_food_pt,
    )
    await _record_split_expense(
        session, guest, guest_ws, [me, friend], "60.00", "Shared misc",
        category=guest_only,
    )
    return viewer_food, guest_only


async def _list(session, test_workspace, test_user, **filters):
    month = date.today().replace(day=1)
    month_end = (month + timedelta(days=32)).replace(day=1) - timedelta(days=1)
    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    engine = session.bind.sync_engine
    event.listen(engine, "before_cursor_execute", record)
    try:
        rows, total, summary = await get_transactions(
            session,
            test_workspace.id,
            test_user.id,
            from_date=month,
            to_date=month_end,
            include_summary=True,
            **filters,
        )
    finally:
        event.remove(engine, "before_cursor_execute", record)
    return rows, total, summary, _category_map_reads(statements)


@pytest.mark.asyncio
async def test_uncategorized_with_shared_parts_maps_categories_once(
    session: AsyncSession, test_user, test_workspace
):
    await _scenario(session, test_user, test_workspace)

    rows, total, summary, (viewer_reads, by_id_reads) = await _list(
        session, test_workspace, test_user,
        uncategorized=True, shared_as_uncategorized=True,
    )

    assert total == 1
    assert [r.description for r in rows] == ["Shared misc"]
    assert float(summary["expense"]) == pytest.approx(30.0)
    assert (viewer_reads, by_id_reads) == (1, 1)


@pytest.mark.asyncio
async def test_category_filter_maps_categories_once(
    session: AsyncSession, test_user, test_workspace
):
    viewer_food, guest_only = await _scenario(session, test_user, test_workspace)

    rows, total, summary, (viewer_reads, by_id_reads) = await _list(
        session, test_workspace, test_user, category_ids=[viewer_food.id, guest_only.id],
    )

    assert total == 3
    by_desc = {r.description: r for r in rows}
    # The mapped share lands on the viewer's category; the unmapped one keeps
    # its own, as the drill-down from a report slice expects.
    assert by_desc["Shared lunch"].category_id == viewer_food.id
    assert by_desc["Shared misc"].category_id == guest_only.id
    assert float(summary["expense"]) == pytest.approx(40.0 + 50.0 + 30.0)
    assert (viewer_reads, by_id_reads) == (1, 1)
