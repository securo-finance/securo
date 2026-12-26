"""Deleting a category and handing what it held over to another one.

Any category can be deleted now, including the ones Securo seeds. What made
that safe to allow is this: nothing a category holds is thrown away, and
nothing is left pointing at an id that stopped existing.
"""

import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import TypeVar

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.budget import Budget
from app.models.category import Category
from app.models.fx_rate import FxRate
from app.models.recurring_transaction import RecurringTransaction
from app.models.rule import Rule
from app.models.transaction import Transaction
from app.models.account import Account
from app.models.user import User
from app.services import budget_service, category_service


Row = TypeVar("Row")


async def _reload(session: AsyncSession, model: type[Row], row_id: uuid.UUID) -> Row:
    """Read a row back after the request that changed it, and say so if it is gone."""
    row = await session.get(model, row_id)
    assert row is not None, f"{model.__name__} {row_id} no longer exists"
    return row


def _recurring(user: User, workspace, category_id: uuid.UUID) -> RecurringTransaction:
    return RecurringTransaction(
        user_id=user.id,
        workspace_id=workspace.id,
        category_id=category_id,
        description="Assinatura",
        amount=Decimal("39.90"),
        type="debit",
        frequency="monthly",
        start_date=date.today(),
        next_occurrence=date.today(),
    )


async def _make_rule(
    session: AsyncSession,
    user: User,
    workspace,
    category_id: uuid.UUID,
    *,
    name: str = "Rule",
    is_active: bool = True,
) -> Rule:
    rule = Rule(
        user_id=user.id,
        workspace_id=workspace.id,
        name=name,
        conditions=[{"field": "description", "op": "contains", "value": "X"}],
        actions=[
            {"op": "set_category", "value": str(category_id)},
            {"op": "append_notes", "value": "kept"},
        ],
        is_active=is_active,
    )
    session.add(rule)
    await session.commit()
    await session.refresh(rule)
    return rule


async def _make_budget(
    session: AsyncSession,
    user: User,
    workspace,
    category_id: uuid.UUID,
    *,
    amount: str,
    month: date,
    is_recurring: bool = False,
    currency: str = "USD",
) -> Budget:
    budget = Budget(
        user_id=user.id,
        workspace_id=workspace.id,
        category_id=category_id,
        amount=Decimal(amount),
        currency=currency,
        month=month,
        is_recurring=is_recurring,
    )
    session.add(budget)
    await session.commit()
    await session.refresh(budget)
    return budget


@pytest.mark.asyncio
async def test_usage_lists_every_kind_of_reference(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace,
    test_categories: list[Category],
    test_transactions: list[Transaction],
):
    category = test_categories[0]
    await _make_budget(
        session, test_user, test_workspace, category.id,
        amount="300.00", month=date.today().replace(day=1),
    )
    session.add(_recurring(test_user, test_workspace, category.id))
    await session.commit()
    await _make_rule(session, test_user, test_workspace, category.id, name="Files food")

    response = await client.get(
        f"/api/categories/{category.id}/usage", headers=auth_headers
    )

    assert response.status_code == 200
    usage = response.json()
    assert usage["transactions"] == 1
    assert usage["budgets"] == 1
    assert usage["recurring_transactions"] == 1
    assert [rule["name"] for rule in usage["rules"]] == ["Files food"]


@pytest.mark.asyncio
async def test_usage_of_an_untouched_category_is_all_zeros(
    client: AsyncClient, auth_headers, test_categories: list[Category]
):
    response = await client.get(
        f"/api/categories/{test_categories[2].id}/usage", headers=auth_headers
    )

    assert response.status_code == 200
    assert response.json() == {
        "transactions": 0,
        "budgets": 0,
        "recurring_transactions": 0,
        "rules": [],
    }


@pytest.mark.asyncio
async def test_delete_without_a_destination_is_refused_while_in_use(
    client: AsyncClient,
    auth_headers,
    test_categories: list[Category],
    test_transactions: list[Transaction],
):
    """The refusal comes from the count, not from a foreign key blowing up.

    SQLite does not enforce foreign keys, so a check that relied on the
    database would pass here and only fail in production on Postgres.
    """
    response = await client.delete(
        f"/api/categories/{test_categories[0].id}", headers=auth_headers
    )

    assert response.status_code == 409
    assert "Choose another category" in response.json()["detail"]


@pytest.mark.asyncio
async def test_delete_without_a_destination_is_refused_for_a_rule_alone(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace,
    test_categories: list[Category],
):
    """A rule is the reference no foreign key protects.

    It keeps the category id inside a JSON action, so deleting the category
    used to succeed and leave the rule naming an id that was gone.
    """
    category = test_categories[0]
    await _make_rule(session, test_user, test_workspace, category.id)

    response = await client.delete(
        f"/api/categories/{category.id}", headers=auth_headers
    )

    assert response.status_code == 409
    remaining = await session.get(Category, category.id)
    assert remaining is not None


@pytest.mark.asyncio
async def test_delete_with_a_destination_moves_everything(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace,
    test_categories: list[Category],
    test_transactions: list[Transaction],
):
    source, destination = test_categories[0], test_categories[1]
    budget = await _make_budget(
        session, test_user, test_workspace, source.id,
        amount="300.00", month=date.today().replace(day=1),
    )
    recurring = _recurring(test_user, test_workspace, source.id)
    session.add(recurring)
    await session.commit()
    rule = await _make_rule(session, test_user, test_workspace, source.id)
    source_id, destination_id = source.id, destination.id
    budget_id, recurring_id, rule_id = budget.id, recurring.id, rule.id

    response = await client.delete(
        f"/api/categories/{source_id}",
        headers=auth_headers,
        params={"transfer_to_category_id": str(destination_id)},
    )

    assert response.status_code == 204
    session.expire_all()
    assert await session.get(Category, source_id) is None

    moved = (
        await session.execute(
            select(Transaction).where(Transaction.category_id == destination_id)
        )
    ).scalars().all()
    assert len(moved) == 2  # its own transaction plus the one moved over

    assert (await _reload(session, Budget, budget_id)).category_id == destination_id
    moved_recurring = await _reload(session, RecurringTransaction, recurring_id)
    assert moved_recurring.category_id == destination_id

    reloaded = await _reload(session, Rule, rule_id)
    assert reloaded.actions[0] == {"op": "set_category", "value": str(destination_id)}
    # The rule keeps doing everything else it did.
    assert reloaded.actions[1] == {"op": "append_notes", "value": "kept"}


@pytest.mark.asyncio
async def test_delete_repoints_rules_that_are_switched_off(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace,
    test_categories: list[Category],
):
    """An inactive rule has to move too, or turning it back on breaks it."""
    source, destination = test_categories[0], test_categories[1]
    rule = await _make_rule(
        session, test_user, test_workspace, source.id, is_active=False
    )
    destination_id, rule_id = destination.id, rule.id

    response = await client.delete(
        f"/api/categories/{source.id}",
        headers=auth_headers,
        params={"transfer_to_category_id": str(destination_id)},
    )

    assert response.status_code == 204
    session.expire_all()
    reloaded = await _reload(session, Rule, rule_id)
    assert reloaded.actions[0]["value"] == str(destination_id)
    assert reloaded.is_active is False


@pytest.mark.asyncio
async def test_budgets_for_the_same_month_are_added_up(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace,
    test_categories: list[Category],
):
    """Two budgets cannot share a month and a category, so they become one.

    Keeping only one of the two would quietly lower the ceiling the user set.
    """
    source, destination = test_categories[0], test_categories[1]
    month = date.today().replace(day=1)
    source_budget = await _make_budget(
        session, test_user, test_workspace, source.id, amount="300.00", month=month
    )
    destination_budget = await _make_budget(
        session, test_user, test_workspace, destination.id, amount="500.00", month=month
    )
    source_budget_id, destination_budget_id = source_budget.id, destination_budget.id

    response = await client.delete(
        f"/api/categories/{source.id}",
        headers=auth_headers,
        params={"transfer_to_category_id": str(destination.id)},
    )

    assert response.status_code == 204
    session.expire_all()
    assert await session.get(Budget, source_budget_id) is None
    assert (await _reload(session, Budget, destination_budget_id)).amount == Decimal("800.00")


@pytest.mark.asyncio
async def test_a_recurring_budget_does_not_absorb_a_one_off_one(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace,
    test_categories: list[Category],
):
    """The one-off includes both limits without changing the recurring default."""
    source, destination = test_categories[0], test_categories[1]
    month = date.today().replace(day=1)
    moving = await _make_budget(
        session, test_user, test_workspace, source.id,
        amount="300.00", month=month, is_recurring=True,
    )
    standing = await _make_budget(
        session, test_user, test_workspace, destination.id,
        amount="500.00", month=month, is_recurring=False,
    )
    destination_id, moving_id, standing_id = destination.id, moving.id, standing.id

    response = await client.delete(
        f"/api/categories/{source.id}",
        headers=auth_headers,
        params={"transfer_to_category_id": str(destination_id)},
    )

    assert response.status_code == 204
    session.expire_all()
    assert (await _reload(session, Budget, moving_id)).category_id == destination_id
    assert (await _reload(session, Budget, moving_id)).amount == Decimal("300.00")
    assert (await _reload(session, Budget, standing_id)).amount == Decimal("800.00")


@pytest.mark.asyncio
@pytest.mark.parametrize("different_authors", [False, True], ids=["one-author", "two-authors"])
@pytest.mark.parametrize(
    ("source_rows", "destination_rows", "expected"),
    [
        pytest.param(
            [(1, "100", True)], [(3, "200", True)],
            [(1, "100", True), (2, "100", True), (3, "300", True), (4, "300", True)],
            id="source-starts-first",
        ),
        pytest.param(
            [(3, "100", True)], [(1, "200", True)],
            [(1, "200", True), (2, "200", True), (3, "300", True), (4, "300", True)],
            id="destination-starts-first",
        ),
        pytest.param(
            [(1, "100", True)], [(1, "200", True)],
            [(1, "300", True), (2, "300", True)],
            id="same-start-month",
        ),
        pytest.param(
            [(1, "100", True), (2, "50", False)], [(1, "200", True)],
            [(1, "300", True), (2, "250", False), (3, "300", True)],
            id="source-monthly-override",
        ),
        pytest.param(
            [(1, "100", True)], [(1, "200", True), (2, "50", False)],
            [(1, "300", True), (2, "150", False), (3, "300", True)],
            id="destination-monthly-override",
        ),
        pytest.param(
            [(1, "100", True), (2, "50", False)],
            [(1, "200", True), (2, "80", False)],
            [(1, "300", True), (2, "130", False), (3, "300", True)],
            id="both-monthly-overrides",
        ),
        pytest.param(
            [(1, "100", True), (7, "150", True)],
            [(3, "200", True), (9, "300", True)],
            [
                (1, "100", True), (3, "300", True), (6, "300", True),
                (7, "350", True), (9, "450", True), (10, "450", True),
            ],
            id="future-changes-on-both-sides",
        ),
    ],
)
async def test_category_transfer_preserves_effective_budget_schedule(
    session: AsyncSession,
    test_user: User,
    test_workspace,
    test_categories: list[Category],
    source_rows: list[tuple[int, str, bool]],
    destination_rows: list[tuple[int, str, bool]],
    expected: list[tuple[int, str, bool]],
    different_authors: bool,
):
    source, destination = test_categories[:2]
    destination_author = test_user
    if different_authors:
        destination_author = User(
            id=uuid.uuid4(), email="budget-author@example.com", hashed_password="synthetic",
        )
        session.add(destination_author)
        await session.commit()
    destination_budget_ids: list[uuid.UUID] = []
    for category, rows in ((source, source_rows), (destination, destination_rows)):
        for month, amount, recurring in rows:
            budget = await _make_budget(
                session, destination_author if category is destination else test_user,
                test_workspace, category.id,
                amount=amount, month=date(2025, month, 1), is_recurring=recurring,
            )
            if category is destination:
                destination_budget_ids.append(budget.id)

    assert await category_service.delete_category(
        session, source.id, test_workspace.id, transfer_to_id=destination.id
    )

    for month, amount, recurring in expected:
        budgets = await budget_service.get_budgets(
            session, test_workspace.id, month=date(2025, month, 1)
        )
        if not different_authors:
            assert [(b.category_id, b.amount, b.is_recurring) for b in budgets] == [
                (destination.id, Decimal(amount), recurring)
            ]
            continue
        # Two authors on the same slot keep a row each, so compare the total.
        assert {(b.category_id, b.is_recurring) for b in budgets} == {
            (destination.id, recurring)
        }
        assert sum(b.amount for b in budgets) == Decimal(amount)
    for budget_id in destination_budget_ids:
        assert (await _reload(session, Budget, budget_id)).user_id == destination_author.id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source_rows", "destination_rows", "expected"),
    [
        pytest.param(
            [("first", 1, "100", True), ("second", 1, "200", True)], [],
            [(1, True, {"first": "100", "second": "200"})],
            id="both-members-on-source",
        ),
        pytest.param(
            [("first", 1, "50", True)],
            [("first", 1, "100", True), ("second", 1, "200", True)],
            [(1, True, {"first": "150", "second": "200"})],
            id="both-members-on-destination",
        ),
        pytest.param(
            [("first", 2, "100", False), ("second", 2, "200", False)],
            [("first", 1, "300", True)],
            [(1, True, {"first": "300"}), (2, False, {"first": "400", "second": "200"})],
            id="both-members-monthly-override",
        ),
    ],
)
async def test_category_transfer_keeps_each_members_budget_on_a_shared_slot(
    session: AsyncSession,
    test_user: User,
    test_workspace,
    test_categories: list[Category],
    source_rows: list[tuple[str, int, str, bool]],
    destination_rows: list[tuple[str, int, str, bool]],
    expected: list[tuple[int, bool, dict[str, str]]],
):
    source, destination = test_categories[:2]
    second = User(id=uuid.uuid4(), email="second-member@example.com", hashed_password="synthetic")
    session.add(second)
    await session.commit()
    members = {"first": test_user, "second": second}
    names = {user.id: name for name, user in members.items()}
    workspace_id, destination_id = test_workspace.id, destination.id
    for category, rows in ((source, source_rows), (destination, destination_rows)):
        for member, month, amount, recurring in rows:
            await _make_budget(
                session, members[member], test_workspace, category.id,
                amount=amount, month=date(2025, month, 1), is_recurring=recurring,
            )

    assert await category_service.delete_category(
        session, source.id, workspace_id, transfer_to_id=destination_id
    )

    session.expire_all()
    remaining = (
        await session.execute(select(Budget).where(Budget.workspace_id == workspace_id))
    ).scalars().all()
    assert {b.category_id for b in remaining} == {destination_id}
    for month, recurring, amounts in expected:
        assert {
            names[b.user_id]: b.amount
            for b in remaining
            if b.month == date(2025, month, 1) and b.is_recurring == recurring
        } == {member: Decimal(amount) for member, amount in amounts.items()}
    assert len(remaining) == sum(len(amounts) for _, _, amounts in expected)


@pytest.mark.asyncio
async def test_a_newer_slot_by_another_member_still_replaces_the_older_one(
    session: AsyncSession,
    test_user: User,
    test_workspace,
    test_categories: list[Category],
):
    """The destination read 100, then 200 once the second member's row began.

    Merging must keep that: from month 3 the limit is 200 plus the source's 50,
    not the first member's superseded 100 on top.
    """
    source, destination = test_categories[:2]
    second = User(id=uuid.uuid4(), email="second-member@example.com", hashed_password="synthetic")
    session.add(second)
    await session.commit()
    workspace_id, destination_id = test_workspace.id, destination.id
    for user, category, month, amount in (
        (test_user, destination, 1, "100"),
        (second, destination, 3, "200"),
        (test_user, source, 1, "50"),
    ):
        await _make_budget(
            session, user, test_workspace, category.id,
            amount=amount, month=date(2025, month, 1), is_recurring=True,
        )

    assert await category_service.delete_category(
        session, source.id, workspace_id, transfer_to_id=destination_id
    )

    session.expire_all()
    for month, limit in ((1, "150"), (2, "150"), (3, "250"), (4, "250")):
        budgets = await budget_service.get_budgets(
            session, workspace_id, month=date(2025, month, 1)
        )
        assert {b.category_id for b in budgets} == {destination_id}
        assert sum(b.amount for b in budgets) == Decimal(limit)


@pytest.mark.asyncio
async def test_a_category_cannot_be_transferred_into_itself(
    client: AsyncClient, auth_headers, test_categories: list[Category]
):
    category = test_categories[0]
    response = await client.delete(
        f"/api/categories/{category.id}",
        headers=auth_headers,
        params={"transfer_to_category_id": str(category.id)},
    )

    assert response.status_code == 400
    assert "into itself" in response.json()["detail"]


@pytest.mark.asyncio
async def test_destination_has_to_exist(
    client: AsyncClient, auth_headers, test_categories: list[Category]
):
    response = await client.delete(
        f"/api/categories/{test_categories[0].id}",
        headers=auth_headers,
        params={"transfer_to_category_id": str(uuid.uuid4())},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == "Destination category not found."


@pytest.mark.asyncio
async def test_a_destination_in_another_workspace_is_not_accepted(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_categories: list[Category],
):
    """The lookup is scoped, so a real id from elsewhere reads as not found."""
    from app.models.workspace import Workspace

    other = Workspace(name="Other", kind="personal", created_by_user_id=test_user.id)
    session.add(other)
    await session.commit()
    outsider = Category(
        user_id=test_user.id, workspace_id=other.id, name="Elsewhere"
    )
    session.add(outsider)
    await session.commit()

    response = await client.delete(
        f"/api/categories/{test_categories[0].id}",
        headers=auth_headers,
        params={"transfer_to_category_id": str(outsider.id)},
    )

    assert response.status_code == 400


@pytest.mark.asyncio
async def test_an_unused_category_still_goes_without_a_destination(
    client: AsyncClient, auth_headers, test_categories: list[Category]
):
    response = await client.delete(
        f"/api/categories/{test_categories[0].id}", headers=auth_headers
    )
    assert response.status_code == 204


@pytest.mark.asyncio
async def test_transfer_is_one_transaction(
    session: AsyncSession,
    test_user: User,
    test_workspace,
    test_account: Account,
    test_categories: list[Category],
    monkeypatch,
):
    """A delete that fails leaves the references where they were.

    The transactions are repointed before the category goes, so a failure
    between the two would otherwise move the history into a category the user
    never chose and keep the old one around.
    """
    source, destination = test_categories[0], test_categories[1]
    transaction = Transaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=test_account.id,
        category_id=source.id,
        description="UBER TRIP",
        amount=Decimal("25.50"),
        date=date.today(),
        type="debit",
        source="manual",
        created_at=datetime.now(timezone.utc),
    )
    session.add(transaction)
    await session.commit()
    source_id, destination_id = source.id, destination.id
    transaction_id = transaction.id

    async def fail_commit():
        raise RuntimeError("commit blew up")

    monkeypatch.setattr(session, "commit", fail_commit)
    with pytest.raises(RuntimeError):
        await category_service.delete_category(
            session, source_id, test_workspace.id, transfer_to_id=destination_id
        )
    monkeypatch.undo()
    await session.rollback()

    assert (await _reload(session, Transaction, transaction_id)).category_id == source_id
    assert await session.get(Category, source_id) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("destination_amount", "destination_currency", "expected"),
    [
        pytest.param("1000", "BRL", ("1500.00", "BRL"), id="kept-row-in-brl"),
        pytest.param("50", "USD", ("150.00", "USD"), id="kept-row-in-usd"),
    ],
)
async def test_category_transfer_converts_a_limit_into_the_kept_rows_currency(
    session: AsyncSession,
    test_user: User,
    test_workspace,
    test_categories: list[Category],
    destination_amount: str,
    destination_currency: str,
    expected: tuple[str, str],
):
    """US$ 100 moved onto R$ 1,000 at 5 BRL per USD is R$ 1,500, not 1,100."""
    source, destination = test_categories[:2]
    month = date(2025, 3, 1)
    session.add(FxRate(
        base_currency="USD", quote_currency="BRL", date=month, rate=Decimal("5"), source="test",
    ))
    await session.commit()
    await _make_budget(
        session, test_user, test_workspace, source.id,
        amount="100", month=month, is_recurring=True, currency="USD",
    )
    await _make_budget(
        session, test_user, test_workspace, destination.id,
        amount=destination_amount, month=month, is_recurring=True,
        currency=destination_currency,
    )
    workspace_id, destination_id = test_workspace.id, destination.id

    assert await category_service.delete_category(
        session, source.id, workspace_id, transfer_to_id=destination_id
    )

    session.expire_all()
    remaining = (
        await session.execute(select(Budget).where(Budget.workspace_id == workspace_id))
    ).scalars().all()
    assert [(b.category_id, b.amount, b.currency) for b in remaining] == [
        (destination_id, Decimal(expected[0]), expected[1])
    ]


@pytest.mark.asyncio
async def test_category_transfer_refuses_limits_in_two_currencies_without_a_rate(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace,
    test_categories: list[Category],
):
    """With no USD/BRL rate, US$ 100 onto R$ 1,000 is refused, not stored as 1,100."""
    source, destination = test_categories[:2]
    month = date(2025, 3, 1)
    await _make_budget(
        session, test_user, test_workspace, source.id,
        amount="100", month=month, is_recurring=True, currency="USD",
    )
    await _make_budget(
        session, test_user, test_workspace, destination.id,
        amount="1000", month=month, is_recurring=True, currency="BRL",
    )
    workspace_id, source_id, destination_id = test_workspace.id, source.id, destination.id

    response = await client.delete(
        f"/api/categories/{source_id}",
        headers=auth_headers,
        params={"transfer_to_category_id": str(destination_id)},
    )

    assert response.status_code == 400
    assert "exchange rate" in response.json()["detail"]
    session.expire_all()
    remaining = (
        await session.execute(select(Budget).where(Budget.workspace_id == workspace_id))
    ).scalars().all()
    assert sorted((b.category_id == source_id, b.amount, b.currency) for b in remaining) == [
        (False, Decimal("1000.00"), "BRL"),
        (True, Decimal("100.00"), "USD"),
    ]
    assert await session.get(Category, source_id) is not None


@pytest.mark.asyncio
async def test_category_transfer_does_not_commit_halfway_while_looking_up_a_rate(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace,
    test_account: Account,
    test_categories: list[Category],
    monkeypatch,
):
    """A provider that answers without the BRL rate must not commit the moves made so far.

    The on-demand sync commits the session it is given. Called in the middle of
    a transfer, it would store the repointed transactions, and the refusal that
    follows would leave them in the destination with the source still there.
    """
    source, destination = test_categories[:2]
    month = date(2025, 3, 1)
    transaction = Transaction(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        account_id=test_account.id,
        category_id=source.id,
        description="UBER TRIP",
        amount=Decimal("25.50"),
        date=month,
        type="debit",
        source="manual",
        created_at=datetime.now(timezone.utc),
    )
    session.add(transaction)
    await session.commit()
    await _make_budget(
        session, test_user, test_workspace, source.id,
        amount="100", month=month, is_recurring=True, currency="USD",
    )
    await _make_budget(
        session, test_user, test_workspace, destination.id,
        amount="1000", month=month, is_recurring=True, currency="BRL",
    )
    source_id, destination_id, transaction_id = source.id, destination.id, transaction.id

    async def provider_without_brl(sync_session, *_args, **_kwargs):
        await sync_session.commit()
        return 1

    monkeypatch.setattr("app.services.fx_rate_service.sync_rates", provider_without_brl)

    response = await client.delete(
        f"/api/categories/{source_id}",
        headers=auth_headers,
        params={"transfer_to_category_id": str(destination_id)},
    )

    assert response.status_code == 400
    session.expire_all()
    assert (await _reload(session, Transaction, transaction_id)).category_id == source_id
    assert await session.get(Category, source_id) is not None


@pytest.mark.asyncio
async def test_usage_and_delete_refusal_for_category_id_rule_conditions(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace,
    test_categories: list[Category],
):
    """Rules matching a category in `conditions` (top-level or nested, active or
    inactive) count as usage and block deletion without a destination, without
    being falsely treated as `set_category` rules when hiding."""
    source = test_categories[0]
    top_rule = Rule(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Top-level category cond",
        conditions_op="and",
        conditions=[
            {"field": "category_id", "op": "equals", "value": f" {str(source.id).upper()} "}
        ],
        actions=[{"op": "append_notes", "value": "#top"}],
        priority=1,
        is_active=True,
    )
    nested_inactive_rule = Rule(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Nested inactive category cond",
        conditions_op="and",
        conditions=[
            {
                "op": "or",
                "conditions": [
                    {"field": "category_id", "op": "not_equals", "value": str(source.id)}
                ],
            }
        ],
        actions=[{"op": "append_notes", "value": "#nested"}],
        priority=2,
        is_active=False,
    )
    session.add_all([top_rule, nested_inactive_rule])
    await session.commit()

    # Hide-time rule check only surfaces `set_category` rules.
    assigning_resp = await client.get(
        f"/api/categories/{source.id}/rule-usage", headers=auth_headers
    )
    assert assigning_resp.status_code == 200
    assert assigning_resp.json()["rules"] == []

    # Delete-time usage check includes condition-only rules (active + inactive).
    usage_resp = await client.get(
        f"/api/categories/{source.id}/usage", headers=auth_headers
    )
    assert usage_resp.status_code == 200
    usage = usage_resp.json()
    assert len(usage["rules"]) == 2
    assert {r["name"] for r in usage["rules"]} == {
        "Top-level category cond",
        "Nested inactive category cond",
    }

    # Deleting without a transfer destination must be refused with 409.
    delete_resp = await client.delete(
        f"/api/categories/{source.id}", headers=auth_headers
    )
    assert delete_resp.status_code == 409
    assert await session.get(Category, source.id) is not None


@pytest.mark.asyncio
async def test_delete_transfer_repoints_category_id_conditions_and_preserves_edit_and_backup(
    client: AsyncClient,
    auth_headers,
    session: AsyncSession,
    test_user: User,
    test_workspace,
    test_categories: list[Category],
):
    """Transferring a deleted category repoints top-level and nested `category_id`
    conditions (including inactive rules), so later rule edits and workspace
    backup restores keep succeeding."""
    from app.services import backup_service

    source, destination = test_categories[0], test_categories[1]
    top_rule = Rule(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Top-level category cond",
        conditions_op="and",
        conditions=[
            {"field": "category_id", "op": "equals", "value": str(source.id).upper()},
            {"field": "description", "op": "contains", "value": "RENT"},
        ],
        actions=[{"op": "append_notes", "value": "#rent"}],
        priority=1,
        is_active=True,
    )
    nested_inactive_rule = Rule(
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Nested inactive category cond",
        conditions_op="and",
        conditions=[
            {
                "op": "or",
                "conditions": [
                    {"field": "category_id", "op": "equals", "value": str(source.id)},
                ],
            }
        ],
        actions=[
            {"op": "set_category", "value": str(source.id)},
            {"op": "append_notes", "value": "#nested"},
        ],
        priority=2,
        is_active=False,
    )
    session.add_all([top_rule, nested_inactive_rule])
    await session.commit()

    source_id, destination_id = source.id, destination.id
    top_rule_id, nested_rule_id = top_rule.id, nested_inactive_rule.id
    user_id = test_user.id

    delete_resp = await client.delete(
        f"/api/categories/{source_id}",
        headers=auth_headers,
        params={"transfer_to_category_id": str(destination_id)},
    )
    assert delete_resp.status_code == 204

    session.expire_all()
    assert await session.get(Category, source_id) is None

    reloaded_top = await _reload(session, Rule, top_rule_id)
    assert reloaded_top.conditions[0] == {
        "field": "category_id",
        "op": "equals",
        "value": str(destination_id),
    }
    assert reloaded_top.conditions[1] == {
        "field": "description",
        "op": "contains",
        "value": "RENT",
    }

    reloaded_nested = await _reload(session, Rule, nested_rule_id)
    assert reloaded_nested.conditions[0]["conditions"][0] == {
        "field": "category_id",
        "op": "equals",
        "value": str(destination_id),
    }
    assert reloaded_nested.actions[0] == {
        "op": "set_category",
        "value": str(destination_id),
    }

    # Editing the rule without re-sending conditions (e.g. toggling is_active) must succeed.
    patch_resp = await client.patch(
        f"/api/rules/{top_rule_id}",
        json={"is_active": False},
        headers=auth_headers,
    )
    assert patch_resp.status_code == 200
    assert patch_resp.json()["is_active"] is False

    # Workspace backup + restore into a new workspace must succeed without "Category not found".
    await session.refresh(test_workspace)
    archive = await backup_service.build_backup_zip(
        session,
        test_workspace,
        content=backup_service.BackupContent.both,
    )
    restored = await backup_service.restore_backup_bytes(
        session,
        data=archive,
        target_user_id=user_id,
        current_workspace=test_workspace,
        content=backup_service.BackupContent.both,
        mode=backup_service.BackupRestoreMode.new_workspace,
    )
    assert restored.restored_counts["rules"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error_msg",
    [
        "Transaction account changed; retry this operation",
        "Transaction transfer changed; retry this operation",
    ],
)
async def test_lock_category_transfer_scope_retries_transient_lock_race(
    monkeypatch,
    session: AsyncSession,
    test_workspace,
    test_categories: list[Category],
    test_transactions: list[Transaction],
    error_msg: str,
):
    from app.services import category_service, transaction_service

    source, destination = test_categories[0], test_categories[1]
    orig_lock = transaction_service._lock_mutated_transactions
    calls = 0

    async def flaky_lock(db, workspace_id, rows, new_account_id=None):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ValueError(error_msg)
        return await orig_lock(db, workspace_id, rows, new_account_id=new_account_id)

    monkeypatch.setattr(transaction_service, "_lock_mutated_transactions", flaky_lock)

    locked_source, locked_dest, locked_txs = (
        await category_service._lock_category_transfer_scope(
            session, test_workspace.id, source.id, destination.id
        )
    )
    assert calls == 2
    assert locked_source.id == source.id
    assert locked_dest.id == destination.id
    assert locked_txs


@pytest.mark.asyncio
async def test_lock_category_transfer_scope_reraises_when_lock_race_exhausts_retries(
    monkeypatch,
    session: AsyncSession,
    test_workspace,
    test_categories: list[Category],
    test_transactions: list[Transaction],
):
    from app.services import category_service, transaction_service

    source, destination = test_categories[0], test_categories[1]
    calls = 0

    async def always_racing_lock(db, workspace_id, rows, new_account_id=None):
        nonlocal calls
        calls += 1
        raise ValueError("Transaction account changed; retry this operation")

    monkeypatch.setattr(
        transaction_service, "_lock_mutated_transactions", always_racing_lock
    )

    with pytest.raises(ValueError, match="Transaction account changed; retry this operation"):
        await category_service._lock_category_transfer_scope(
            session, test_workspace.id, source.id, destination.id
        )
    assert calls == 3
