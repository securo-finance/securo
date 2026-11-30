"""The conversion to the viewer's currency does not list the instance's users (#699).

`viewer_currency()` used to read every user's preferences and put the id of
each one displaying another currency into every converted query, so its cost
grew with the number of hosted accounts. The owners are now found through
`users` inside the statement, and the totals stay what they were.
"""
import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.dialects import postgresql

from app.models.transaction import Transaction
from app.models.user import User
from app.services.viewer_currency import viewer_currency
from tests.test_viewer_currency_shared_workspace import (  # noqa: F401
    _budget_actual,
    _dashboard,
    _list,
    _report_expenses,
    couple,
)

pytestmark = pytest.mark.asyncio


def _strangers(count: int) -> list[User]:
    """Users of other workspaces, displaying currencies nobody here uses."""
    return [
        User(
            id=uuid.uuid4(),
            email=f"stranger-{uuid.uuid4().hex[:10]}@example.com",
            hashed_password="x",
            preferences={"currency_display": ("GBP", "JPY", "usd")[n % 3]},
        )
        for n in range(count)
    ]


def _compiled(viewer):
    return select(Transaction.id, viewer.amount()).compile(dialect=postgresql.dialect())


async def test_the_statement_does_not_grow_with_the_users(session, couple):  # noqa: F811
    before = _compiled(await viewer_currency(session, "EUR"))
    strangers = _strangers(30)
    session.add_all(strangers)
    await session.commit()
    after = _compiled(await viewer_currency(session, "EUR"))

    assert str(after) == str(before)
    assert after.params == before.params
    ids = {str(u.id) for u in strangers} | {u.id for u in strangers}
    assert not ids & set(map(str, after.params.values()))


async def test_users_elsewhere_change_no_total(client, session, couple):  # noqa: F811
    session.add_all(_strangers(30))
    await session.commit()
    month = couple["month"]

    assert await _report_expenses(client, couple["bruno"], month) == pytest.approx(300.0)
    assert await _budget_actual(
        client, couple["bruno"], month, couple["category_id"]
    ) == pytest.approx(300.0)
    assert (await _dashboard(client, couple["bruno"], month))[
        "monthly_expenses_primary"
    ] == pytest.approx(300.0)
    body = await _list(client, couple["bruno"], month)
    assert body["summary"]["expense"] == pytest.approx(300.0)
    assert sorted(abs(i["amount_primary"]) for i in body["items"]) == pytest.approx(
        [100.0, 200.0]
    )

    assert await _report_expenses(client, couple["ana"], month) == pytest.approx(1400.0)
    assert (await _list(client, couple["ana"], month))["summary"][
        "expense"
    ] == pytest.approx(1400.0)


async def test_one_currency_everywhere_reads_the_stored_column(session, test_user):
    viewer = await viewer_currency(session, test_user.primary_currency)

    assert not viewer.has_foreign_owners
    assert viewer.amount() is Transaction.amount_primary
    assert await viewer.stamp_currency(session, test_user.id) == viewer.currency


async def test_an_owner_who_is_gone_reads_as_stored(session, couple):  # noqa: F811
    viewer = await viewer_currency(session, "EUR")

    assert viewer.has_foreign_owners
    assert await viewer.stamp_currency(session, uuid.uuid4()) == "EUR"
    assert await viewer.stamp_currency(session, None) == "EUR"
