"""Tests for debt payoff goals (negative balance reaching 0, issue #1759)."""

import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.models.account import Account
from app.models.goal import Goal
from app.models.transaction import Transaction
from app.models.user import User
from app.models.workspace import Workspace
from app.schemas.goal import GoalUpdate
from app.services.goal_service import (
    _compute_monthly_contribution,
    _compute_on_track,
    _compute_percentage,
    _compute_remaining_amount,
    _is_debt_payoff_goal,
    update_goal,
)


# ---------------------------------------------------------------------------
# Pure helper tests
# ---------------------------------------------------------------------------


def test_debt_payoff_issue_example():
    """Starting -10,000, current -4,000, target 0 -> 60% progress, 4,000 remaining."""
    initial = Decimal("-10000")
    current = Decimal("-4000")
    target = Decimal("0")

    assert _is_debt_payoff_goal(initial, target) is True
    assert _compute_percentage(current, target, initial) == 60.0
    assert _compute_remaining_amount(current, target) == Decimal("4000")


def test_debt_payoff_progress_clamping_and_edge_cases():
    initial = Decimal("-10000")
    target = Decimal("0")

    # Debt grew deeper than starting balance -> clamped at 0%, remaining reflects full debt
    assert _compute_percentage(Decimal("-12000"), target, initial) == 0.0
    assert _compute_remaining_amount(Decimal("-12000"), target) == Decimal("12000")

    # Unchanged at start -> 0%
    assert _compute_percentage(Decimal("-10000"), target, initial) == 0.0
    assert _compute_remaining_amount(Decimal("-10000"), target) == Decimal("10000")

    # Paid off at exactly 0 -> 100%, 0 remaining
    assert _compute_percentage(Decimal("0"), target, initial) == 100.0
    assert _compute_remaining_amount(Decimal("0"), target) == Decimal("0.00")

    # Overpaid into positive balance -> clamped at 100%, 0 remaining
    assert _compute_percentage(Decimal("500"), target, initial) == 100.0
    assert _compute_remaining_amount(Decimal("500"), target) == Decimal("0.00")


def test_debt_payoff_partial_negative_target():
    """Paying down from -10,000 toward a milestone target of -2,000."""
    initial = Decimal("-10000")
    target = Decimal("-2000")

    assert _is_debt_payoff_goal(initial, target) is True
    assert _compute_percentage(Decimal("-6000"), target, initial) == 50.0
    assert _compute_remaining_amount(Decimal("-6000"), target) == Decimal("4000")
    assert _compute_percentage(Decimal("-2000"), target, initial) == 100.0
    assert _compute_remaining_amount(Decimal("-2000"), target) == Decimal("0.00")
    assert _compute_percentage(Decimal("-1000"), target, initial) == 100.0


def test_debt_payoff_monthly_contribution_and_on_track():
    today = app_today()
    start = today - timedelta(days=50)
    deadline = today + timedelta(days=50)
    initial = Decimal("-10000")
    target = Decimal("0")

    # Halfway through window: 60% paid is ahead (expected 50%, tolerance 5%, 2x = 10%)
    assert _compute_on_track(Decimal("-4000"), target, deadline, start, initial) == "ahead"
    # 50% paid halfway through -> on_track
    assert _compute_on_track(Decimal("-5000"), target, deadline, start, initial) == "on_track"
    # 20% paid halfway through -> behind
    assert _compute_on_track(Decimal("-8000"), target, deadline, start, initial) == "behind"
    # Reached 0 -> achieved
    assert _compute_on_track(Decimal("0"), target, deadline, start, initial) == "achieved"
    assert _compute_monthly_contribution(Decimal("0"), target, deadline) == 0.0
    assert _compute_monthly_contribution(Decimal("500"), target, deadline) == 0.0

    # Remaining 4,000 with future deadline needs positive monthly payoff
    monthly = _compute_monthly_contribution(Decimal("-4000"), target, deadline)
    assert monthly is not None and monthly > 0


def test_savings_goals_remain_unchanged():
    assert _is_debt_payoff_goal(Decimal("0"), Decimal("10000")) is False
    assert _is_debt_payoff_goal(Decimal("-5000"), Decimal("10000")) is False
    assert _compute_percentage(Decimal("2500"), Decimal("10000"), Decimal("0")) == 25.0
    assert _compute_percentage(Decimal("15000"), Decimal("10000"), Decimal("0")) == 150.0
    assert _compute_remaining_amount(Decimal("2500"), Decimal("10000")) == Decimal("7500")
    assert _compute_remaining_amount(Decimal("15000"), Decimal("10000")) == Decimal("0.00")


# ---------------------------------------------------------------------------
# API integration tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_account_tracked_debt_payoff_lifecycle(
    client: AsyncClient,
    session: AsyncSession,
    auth_headers: dict,
    test_user: User,
    test_workspace: Workspace,
):
    """Account-tracked loan goal auto-captures -10,000 and tracks payoff to 0."""
    today = app_today()
    loan = Account(
        id=uuid.uuid4(),
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Car Loan",
        type="loan",
        balance=Decimal("0"),
        currency="EUR",
    )
    session.add(loan)
    session.add(
        Transaction(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            account_id=loan.id,
            description="Loan principal",
            amount=Decimal("10000.00"),
            date=today - timedelta(days=30),
            type="debit",
            status="posted",
            source="manual",
            currency="EUR",
            created_at=datetime.now(timezone.utc),
        )
    )
    await session.commit()

    # Create goal with target_amount=0 and no explicit initial_amount
    create_resp = await client.post(
        "/api/goals",
        json={
            "name": "Pay off car loan",
            "target_amount": "0",
            "currency": "EUR",
            "tracking_type": "account",
            "account_id": str(loan.id),
            "target_date": (today + timedelta(days=365)).isoformat(),
        },
        headers=auth_headers,
    )
    assert create_resp.status_code == 201, create_resp.text
    created = create_resp.json()
    goal_id = created["id"]
    assert Decimal(created["initial_amount"]) == Decimal("-10000.00")
    assert Decimal(created["current_amount"]) == Decimal("-10000.00")
    assert Decimal(created["target_amount"]) == Decimal("0.00")
    assert Decimal(created["remaining_amount"]) == Decimal("10000.00")
    assert created["is_debt_payoff"] is True
    assert created["percentage"] == 0.0

    # Pay down 6,000 EUR -> current balance becomes -4,000 EUR (60% paid, 4,000 remaining)
    session.add(
        Transaction(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            account_id=loan.id,
            description="Loan repayment",
            amount=Decimal("6000.00"),
            date=today,
            type="credit",
            status="posted",
            source="manual",
            currency="EUR",
            created_at=datetime.now(timezone.utc),
        )
    )
    await session.commit()

    get_resp = await client.get(f"/api/goals/{goal_id}", headers=auth_headers)
    assert get_resp.status_code == 200
    data = get_resp.json()
    assert Decimal(data["current_amount"]) == Decimal("-4000.00")
    assert Decimal(data["remaining_amount"]) == Decimal("4000.00")
    assert data["percentage"] == 60.0
    assert data["is_debt_payoff"] is True
    assert data["monthly_contribution"] is not None and data["monthly_contribution"] > 0

    summary_resp = await client.get("/api/goals/summary?limit=5", headers=auth_headers)
    assert summary_resp.status_code == 200
    summary_item = next(item for item in summary_resp.json() if item["id"] == goal_id)
    assert summary_item["percentage"] == 60.0
    assert Decimal(summary_item["remaining_amount"]) == Decimal("4000.00")
    assert summary_item["is_debt_payoff"] is True

    # Pay off the remaining 4,000 EUR -> balance 0 (100% paid, achieved)
    session.add(
        Transaction(
            id=uuid.uuid4(),
            user_id=test_user.id,
            workspace_id=test_workspace.id,
            account_id=loan.id,
            description="Final loan payment",
            amount=Decimal("4000.00"),
            date=today,
            type="credit",
            status="posted",
            source="manual",
            currency="EUR",
            created_at=datetime.now(timezone.utc),
        )
    )
    await session.commit()

    paid_resp = await client.get(f"/api/goals/{goal_id}", headers=auth_headers)
    assert paid_resp.status_code == 200
    paid = paid_resp.json()
    assert Decimal(paid["current_amount"]) == Decimal("0.00")
    assert Decimal(paid["remaining_amount"]) == Decimal("0.00")
    assert paid["percentage"] == 100.0
    assert paid["on_track"] == "achieved"
    assert paid["monthly_contribution"] == 0.0


@pytest.mark.asyncio
async def test_manual_and_explicit_initial_debt_payoff_goal(
    client: AsyncClient, auth_headers: dict
):
    """Explicit initial_amount supports debts already partially paid down."""
    resp = await client.post(
        "/api/goals",
        json={
            "name": "Student Loan",
            "target_amount": "0",
            "initial_amount": "-10000.00",
            "current_amount": "-4000.00",
            "currency": "EUR",
            "tracking_type": "manual",
        },
        headers=auth_headers,
    )
    assert resp.status_code == 201, resp.text
    data = resp.json()
    goal_id = data["id"]
    assert data["is_debt_payoff"] is True
    assert data["percentage"] == 60.0
    assert Decimal(data["remaining_amount"]) == Decimal("4000.00")
    assert Decimal(data["initial_amount"]) == Decimal("-10000.00")

    # Debt grows deeper -> clamped at 0%
    deeper = await client.patch(
        f"/api/goals/{goal_id}",
        json={"current_amount": "-12000.00"},
        headers=auth_headers,
    )
    assert deeper.status_code == 200
    assert deeper.json()["percentage"] == 0.0
    assert Decimal(deeper.json()["remaining_amount"]) == Decimal("12000.00")

    # Overpaid into positive balance -> clamped at 100%, 0 remaining
    overpaid = await client.patch(
        f"/api/goals/{goal_id}",
        json={"current_amount": "500.00"},
        headers=auth_headers,
    )
    assert overpaid.status_code == 200
    assert overpaid.json()["percentage"] == 100.0
    assert Decimal(overpaid.json()["remaining_amount"]) == Decimal("0.00")


@pytest.mark.asyncio
async def test_partial_payoff_target_via_api(client: AsyncClient, auth_headers: dict):
    resp = await client.post(
        "/api/goals",
        json={
            "name": "Reduce debt to -2000",
            "target_amount": "-2000.00",
            "initial_amount": "-10000.00",
            "current_amount": "-6000.00",
            "currency": "EUR",
            "tracking_type": "manual",
        },
        headers=auth_headers,
    )
    assert resp.status_code == 201, resp.text
    data = resp.json()
    assert data["is_debt_payoff"] is True
    assert data["percentage"] == 50.0
    assert Decimal(data["remaining_amount"]) == Decimal("4000.00")


@pytest.mark.asyncio
async def test_invalid_zero_or_negative_targets_rejected(
    client: AsyncClient, auth_headers: dict, test_account: Account
):
    # Manual goal with initial=0, target=0 is invalid
    zero_manual = await client.post(
        "/api/goals",
        json={"name": "Nonsense", "target_amount": "0", "current_amount": "0", "tracking_type": "manual"},
        headers=auth_headers,
    )
    assert zero_manual.status_code == 400

    # Account goal on positive checking account (+1500) with target=0 is invalid
    positive_account = await client.post(
        "/api/goals",
        json={
            "name": "Positive checking to 0",
            "target_amount": "0",
            "currency": "BRL",
            "tracking_type": "account",
            "account_id": str(test_account.id),
        },
        headers=auth_headers,
    )
    assert positive_account.status_code == 400

    # Target more negative than starting balance is invalid
    worse_target = await client.post(
        "/api/goals",
        json={
            "name": "Worse debt",
            "target_amount": "-5000.00",
            "initial_amount": "-4000.00",
            "current_amount": "-4000.00",
            "tracking_type": "manual",
        },
        headers=auth_headers,
    )
    assert worse_target.status_code == 400

    # Updating an existing savings goal to target=0 without a negative baseline is rejected
    savings = await client.post(
        "/api/goals",
        json={"name": "Savings", "target_amount": "5000.00", "current_amount": "1000.00", "tracking_type": "manual"},
        headers=auth_headers,
    )
    assert savings.status_code == 201
    bad_patch = await client.patch(
        f"/api/goals/{savings.json()['id']}",
        json={"target_amount": "0"},
        headers=auth_headers,
    )
    assert bad_patch.status_code == 400

    # Non-finite target is rejected by schema
    nan_resp = await client.post(
        "/api/goals",
        json={"name": "NaN", "target_amount": "NaN", "tracking_type": "manual"},
        headers=auth_headers,
    )
    assert nan_resp.status_code == 422


@pytest.mark.asyncio
async def test_update_goal_locks_row_with_for_update_and_populate_existing():
    """update_goal locks the goal row and refreshes it from committed state."""
    mock_session = AsyncMock(spec=AsyncSession)
    result = MagicMock()
    result.scalar_one_or_none.return_value = None
    mock_session.execute.return_value = result

    updated = await update_goal(
        mock_session,
        uuid.uuid4(),
        uuid.uuid4(),
        uuid.uuid4(),
        GoalUpdate(target_amount=Decimal("-8000.00")),
    )

    assert updated is None
    statement = mock_session.execute.await_args.args[0]
    sql = str(statement.compile(dialect=postgresql.dialect()))
    assert sql.rstrip().endswith("FOR UPDATE")
    assert statement.get_execution_options().get("populate_existing") is True


@pytest.mark.asyncio
async def test_update_goal_reloads_committed_bounds_before_validation(
    session: AsyncSession,
    test_user: User,
    test_workspace: Workspace,
):
    """Stale identity-map bounds cannot bypass validation after another writer updates initial_amount."""
    goal_id = uuid.uuid4()
    goal = Goal(
        id=goal_id,
        user_id=test_user.id,
        workspace_id=test_workspace.id,
        name="Concurrent debt goal",
        target_amount=Decimal("0.00"),
        initial_amount=Decimal("-10000.00"),
        current_amount=Decimal("-4000.00"),
        currency="EUR",
        tracking_type="manual",
    )
    session.add(goal)
    await session.commit()

    # Keep the stale goal in the session identity map (initial_amount=-10000),
    # then simulate Request A updating initial_amount to -5000 in the database.
    loaded = (
        await session.execute(select(Goal).where(Goal.id == goal_id))
    ).scalar_one()
    assert loaded.initial_amount == Decimal("-10000.00")

    await session.execute(
        update(Goal)
        .where(Goal.id == goal_id)
        .values(initial_amount=Decimal("-5000.00"))
        .execution_options(synchronize_session=False)
    )
    assert loaded.initial_amount == Decimal("-10000.00")

    # Request B tries to set target_amount=-8000, which would pass against -10000
    # but violates initial_amount < target_amount against the committed -5000.
    with pytest.raises(ValueError, match="Target amount must be greater than zero"):
        await update_goal(
            session,
            goal_id,
            test_workspace.id,
            test_user.id,
            GoalUpdate(target_amount=Decimal("-8000.00")),
        )

    await session.rollback()
    stored = (
        await session.execute(
            select(Goal)
            .where(Goal.id == goal_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    assert stored.target_amount == Decimal("0.00")
