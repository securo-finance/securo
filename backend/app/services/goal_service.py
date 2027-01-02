import uuid
from datetime import date
from decimal import Decimal
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.core.config import get_settings
from app.models.account import Account
from app.models.asset import Asset
from app.models.asset_group import AssetGroup
from app.models.goal import Goal
from app.models.user import User
from app.schemas.goal import GoalCreate, GoalRead, GoalSummary, GoalUpdate
from app.services.asset_service import _compute_current_value, _get_value_as_of, get_asset_values_at
from app.services.dashboard_service import _account_balance_at, _get_open_accounts
from app.services.account_service import get_account_name, get_account_with_balances
from app.services.fx_rate_service import convert


async def _get_primary_currency(session: AsyncSession, user_id: uuid.UUID) -> str:
    user = await session.get(User, user_id)
    return user.primary_currency if user else get_settings().default_currency


async def _convert_amount(
    session: AsyncSession, amount: Decimal, from_currency: str, to_currency: str
) -> Decimal:
    if from_currency == to_currency:
        return amount
    converted, _ = await convert(session, amount, from_currency, to_currency)
    return converted


async def _sum_native_totals_in_currency(
    session: AsyncSession, totals_by_currency: dict[str, float], target_currency: str
) -> Decimal:
    total = Decimal("0")
    for currency, amount in totals_by_currency.items():
        total += await _convert_amount(session, Decimal(str(amount)), currency, target_currency)
    return total


async def _linked_name(session: AsyncSession, model: type, item_id: uuid.UUID | None) -> Optional[str]:
    if not item_id:
        return None
    item = await session.get(model, item_id)
    if not item:
        return None
    if isinstance(item, Account):
        return get_account_name(item)
    if isinstance(item, Asset):
        return item.display_label
    # Callers pass Asset / AssetGroup, both of which have `.name`. Stay
    # tolerant rather than raising: a goal whose link we can't name should
    # render without one, not 500 the whole goals list.
    return getattr(item, "name", None)


async def _resolve_current_amount(
    session: AsyncSession, goal: Goal, user_id: uuid.UUID
) -> Decimal:
    """Resolve the current_amount based on tracking_type.

    Returns the amount in the goal's currency.
    """
    goal_currency = goal.currency
    # Asset/account/net_worth lookups need the goal's workspace scope.
    workspace_id = goal.workspace_id

    if goal.tracking_type == "account" and goal.account_id:
        account = await session.get(Account, goal.account_id)
        if account:
            # The balance the Accounts screen shows for this account, so a card
            # goal reads the debt with its liability sign and pending card rows
            # included (#640). A closed account is not listed there; fall back
            # to the posted balance for it.
            listed = await get_account_with_balances(session, account.id, workspace_id)
            if listed is not None:
                bal = Decimal(str(listed["current_balance"]))
            else:
                bal = Decimal(str(await _account_balance_at(session, account, app_today())))
            return await _convert_amount(session, bal, account.currency, goal_currency)
        return goal.current_amount
    elif goal.tracking_type == "asset" and goal.asset_id:
        asset = await session.get(Asset, goal.asset_id)
        if asset:
            # A valuation dated after today has not happened yet (#640).
            latest = await _get_value_as_of(session, asset.id, app_today())
            value = _compute_current_value(asset, latest)
            if value is not None:
                return await _convert_amount(session, Decimal(str(value)), asset.currency, goal_currency)
        return goal.current_amount
    elif goal.tracking_type == "asset_group" and goal.asset_group_id:
        group = await session.get(AssetGroup, goal.asset_group_id)
        if group:
            # Valued at today, like the dashboard and the net worth report:
            # a valuation dated in the future does not count yet (#640).
            assets_by_currency, _ = await get_asset_values_at(
                session, workspace_id, as_of_date=app_today(), by_workspace=True,
                group_ids=[group.id],
            )
            return await _sum_native_totals_in_currency(session, assets_by_currency, goal_currency)
        return goal.current_amount
    elif goal.tracking_type == "net_worth":
        # Reuse dashboard's account query and balance logic so manual accounts
        # (whose balance is computed from transactions) are handled correctly.
        accounts = await _get_open_accounts(session, workspace_id)
        today = app_today()
        total = Decimal("0")
        seen_shared: set[str] = set()
        for acc in accounts:
            # Cards on one consolidated credit line each carry the whole
            # line's debt; count it once.
            if acc.shared_balance_group and acc.type == "credit_card":
                if acc.shared_balance_group in seen_shared:
                    continue
                seen_shared.add(acc.shared_balance_group)
            bal = Decimal(str(await _account_balance_at(session, acc, today)))
            total += await _convert_amount(session, bal, acc.currency, goal_currency)

        # Add asset values (scoped by the goal's workspace), at today like the
        # dashboard's net worth, so a future-dated valuation stays out (#640).
        assets_by_currency, _ = await get_asset_values_at(
            session, workspace_id, as_of_date=today, by_workspace=True
        )
        total += await _sum_native_totals_in_currency(session, assets_by_currency, goal_currency)

        return total
    else:
        return goal.current_amount


async def _ensure_goal_link_scope(
    session: AsyncSession, workspace_id: uuid.UUID, data: GoalCreate | GoalUpdate
) -> None:
    """Validate linked tracking targets stay inside the current workspace."""
    checks = [
        (data.account_id, Account, "Linked account not found"),
        (data.asset_id, Asset, "Linked asset not found"),
        (data.asset_group_id, AssetGroup, "Linked wallet not found"),
    ]
    for item_id, model, error in checks:
        if not item_id:
            continue
        item = await session.get(model, item_id)
        if not item or item.workspace_id != workspace_id:
            raise ValueError(error)


def _clear_inactive_tracking_links(goal: Goal) -> None:
    """Keep only the link field used by the selected tracking type."""
    if goal.tracking_type != "account":
        goal.account_id = None
    if goal.tracking_type != "asset":
        goal.asset_id = None
    if goal.tracking_type != "asset_group":
        goal.asset_group_id = None


def _is_debt_payoff_goal(initial: Decimal, target: Decimal) -> bool:
    """Whether a goal pays down a negative starting balance toward a target <= 0."""
    return initial < target <= Decimal("0")


def _validate_goal_amounts(initial: Decimal, target: Decimal) -> None:
    """Allow positive targets (savings) or negative-to-<=0 debt payoff targets."""
    if target > Decimal("0") or _is_debt_payoff_goal(initial, target):
        return
    raise ValueError(
        "Target amount must be greater than zero, or greater than a negative starting balance for debt payoff goals"
    )


def _compute_remaining_amount(current: Decimal, target: Decimal) -> Decimal:
    remaining = target - current
    return remaining if remaining > Decimal("0") else Decimal("0.00")


def _compute_percentage(
    current: Decimal, target: Decimal, initial: Decimal = Decimal("0")
) -> float:
    if _is_debt_payoff_goal(initial, target):
        if current >= target:
            return 100.0
        if current <= initial:
            return 0.0
        span = target - initial
        return round(float((current - initial) / span * Decimal("100")), 1)
    if target <= 0:
        return 100.0 if current > 0 else 0.0
    return round(float(current / target * Decimal("100")), 1)


def _compute_monthly_contribution(
    current: Decimal, target: Decimal, target_date: Optional[date]
) -> Optional[float]:
    if not target_date:
        return None
    today = app_today()
    if today >= target_date:
        return 0.0
    remaining = target - current
    if remaining <= 0:
        return 0.0
    # Calculate months remaining (approximate)
    months = (target_date.year - today.year) * 12 + (target_date.month - today.month)
    if months <= 0:
        months = 1
    return round(float(remaining / months), 2)


def _compute_on_track(
    current: Decimal, target: Decimal, target_date: Optional[date],
    created_at: Optional[date] = None, initial_amount: Decimal = Decimal("0"),
) -> Optional[str]:
    if not target_date:
        return None
    if current >= target:
        return "achieved"
    today = app_today()
    if today > target_date:
        return "overdue"

    # Use created_at as start date; fall back to today (no progress expected yet)
    start = created_at if created_at else today
    total_days = (target_date - start).days
    if total_days <= 0:
        return "on_track"

    # Measure progress relative to the starting baseline, not from zero.
    # total_needed = how much needs to be saved from initial to target
    # actual_progress = how much has been saved since creation
    total_needed = target - initial_amount
    if total_needed <= 0:
        # The baseline was already at or past the target but the current amount
        # is below it (a card balance recorded as positive debt before it was
        # read with its liability sign): the goal has fallen behind, not been met.
        return "behind"

    elapsed_days = (today - start).days
    expected_progress = total_needed * Decimal(str(elapsed_days / total_days))
    actual_progress = current - initial_amount

    diff = actual_progress - expected_progress
    # Express tolerance as percentage of total_needed
    tolerance = total_needed * Decimal("0.05")

    if diff >= tolerance * 2:
        return "ahead"
    if diff >= -tolerance:
        return "on_track"
    return "behind"


async def _enrich_goal(
    session: AsyncSession, goal: Goal, user_id: uuid.UUID
) -> GoalRead:
    """Enrich a goal with computed fields."""
    current = await _resolve_current_amount(session, goal, user_id)
    is_debt_payoff = _is_debt_payoff_goal(goal.initial_amount, goal.target_amount)
    percentage = _compute_percentage(current, goal.target_amount, goal.initial_amount)
    remaining = _compute_remaining_amount(current, goal.target_amount)
    monthly = _compute_monthly_contribution(current, goal.target_amount, goal.target_date)
    goal_start = goal.created_at.date() if goal.created_at else None
    on_track = _compute_on_track(
        current, goal.target_amount, goal.target_date, goal_start, goal.initial_amount
    )

    account_name = await _linked_name(session, Account, goal.account_id)
    asset_name = await _linked_name(session, Asset, goal.asset_id)
    asset_group_name = await _linked_name(session, AssetGroup, goal.asset_group_id)

    # Convert to primary currency if needed
    primary_currency = await _get_primary_currency(session, user_id)
    target_primary = None
    current_primary = None
    if goal.currency != primary_currency:
        target_primary = await _convert_amount(session, goal.target_amount, goal.currency, primary_currency)
        current_primary = await _convert_amount(session, current, goal.currency, primary_currency)

    return GoalRead(
        id=goal.id,
        user_id=goal.user_id,
        name=goal.name,
        target_amount=goal.target_amount,
        current_amount=current,
        initial_amount=goal.initial_amount,
        currency=goal.currency,
        target_amount_primary=target_primary,
        current_amount_primary=current_primary,
        target_date=goal.target_date,
        tracking_type=goal.tracking_type,
        account_id=goal.account_id,
        asset_id=goal.asset_id,
        asset_group_id=goal.asset_group_id,
        status=goal.status,
        icon=goal.icon,
        color=goal.color,
        position=goal.position,
        metadata_json=goal.metadata_json,
        created_at=goal.created_at,
        updated_at=goal.updated_at,
        percentage=percentage,
        remaining_amount=remaining,
        is_debt_payoff=is_debt_payoff,
        monthly_contribution=monthly,
        on_track=on_track,
        account_name=account_name,
        asset_name=asset_name,
        asset_group_name=asset_group_name,
    )


async def get_goals(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    status: Optional[str] = None,
) -> list[GoalRead]:
    query = select(Goal).where(Goal.workspace_id == workspace_id).order_by(Goal.position, Goal.created_at)
    if status:
        query = query.where(Goal.status == status)
    result = await session.execute(query)
    goals = list(result.scalars().all())
    return [await _enrich_goal(session, g, user_id) for g in goals]


async def get_goal(
    session: AsyncSession,
    goal_id: uuid.UUID,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
) -> Optional[GoalRead]:
    result = await session.execute(
        select(Goal).where(Goal.id == goal_id, Goal.workspace_id == workspace_id)
    )
    goal = result.scalar_one_or_none()
    if not goal:
        return None
    return await _enrich_goal(session, goal, user_id)


async def create_goal(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    data: GoalCreate,
) -> GoalRead:
    await _ensure_goal_link_scope(session, workspace_id, data)
    goal = Goal(
        user_id=user_id,
        workspace_id=workspace_id,
        name=data.name,
        target_amount=data.target_amount,
        current_amount=data.current_amount,
        currency=data.currency,
        target_date=data.target_date,
        tracking_type=data.tracking_type,
        account_id=data.account_id,
        asset_id=data.asset_id,
        asset_group_id=data.asset_group_id,
        icon=data.icon,
        color=data.color,
        metadata_json=data.metadata_json,
    )
    _clear_inactive_tracking_links(goal)
    # Capture the starting balance so progress and on-track logic measure from
    # baseline; accept an explicit initial_amount when tracking an already
    # partially paid-down debt (issue #1759).
    if data.initial_amount is not None:
        goal.initial_amount = data.initial_amount
    else:
        goal.initial_amount = await _resolve_current_amount(session, goal, user_id)
    _validate_goal_amounts(goal.initial_amount, goal.target_amount)
    session.add(goal)
    await session.commit()
    await session.refresh(goal)
    return await _enrich_goal(session, goal, user_id)


async def update_goal(
    session: AsyncSession,
    goal_id: uuid.UUID,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    data: GoalUpdate,
) -> Optional[GoalRead]:
    result = await session.execute(
        select(Goal)
        .where(Goal.id == goal_id, Goal.workspace_id == workspace_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    goal = result.scalar_one_or_none()
    if not goal:
        return None
    await _ensure_goal_link_scope(session, workspace_id, data)
    updates = data.model_dump(exclude_unset=True)
    for non_null_field in ("target_amount", "current_amount", "initial_amount"):
        if non_null_field in updates and updates[non_null_field] is None:
            del updates[non_null_field]
    link_changed = (
        ("tracking_type" in updates and updates["tracking_type"] != goal.tracking_type)
        or ("account_id" in updates and updates["account_id"] != goal.account_id)
    )
    for field, value in updates.items():
        setattr(goal, field, value)
    _clear_inactive_tracking_links(goal)
    if (
        "initial_amount" not in updates
        and goal.target_amount <= Decimal("0")
        and goal.initial_amount >= goal.target_amount
        and (link_changed or (goal.tracking_type == "manual" and "current_amount" in updates))
    ):
        resolved = await _resolve_current_amount(session, goal, user_id)
        if resolved < goal.target_amount:
            goal.initial_amount = resolved
    if any(k in updates for k in ("target_amount", "initial_amount", "tracking_type", "account_id")):
        _validate_goal_amounts(goal.initial_amount, goal.target_amount)
    await session.commit()
    await session.refresh(goal)
    return await _enrich_goal(session, goal, user_id)


async def delete_goal(
    session: AsyncSession, goal_id: uuid.UUID, workspace_id: uuid.UUID
) -> bool:
    result = await session.execute(
        select(Goal).where(Goal.id == goal_id, Goal.workspace_id == workspace_id)
    )
    goal = result.scalar_one_or_none()
    if not goal:
        return False
    await session.delete(goal)
    await session.commit()
    return True


async def get_goal_summary(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    limit: int = 3,
) -> list[GoalSummary]:
    """Get a summary of active goals for the dashboard widget."""
    result = await session.execute(
        select(Goal)
        .where(Goal.workspace_id == workspace_id, Goal.status == "active")
        .order_by(Goal.position, Goal.created_at)
        .limit(limit)
    )
    goals = list(result.scalars().all())
    summaries = []
    for goal in goals:
        current = await _resolve_current_amount(session, goal, user_id)
        is_debt_payoff = _is_debt_payoff_goal(goal.initial_amount, goal.target_amount)
        percentage = _compute_percentage(current, goal.target_amount, goal.initial_amount)
        remaining = _compute_remaining_amount(current, goal.target_amount)
        monthly = _compute_monthly_contribution(current, goal.target_amount, goal.target_date)
        goal_start = goal.created_at.date() if goal.created_at else None
        on_track = _compute_on_track(
            current, goal.target_amount, goal.target_date, goal_start, goal.initial_amount
        )
        summaries.append(GoalSummary(
            id=goal.id,
            name=goal.name,
            target_amount=goal.target_amount,
            current_amount=current,
            initial_amount=goal.initial_amount,
            currency=goal.currency,
            target_date=goal.target_date,
            status=goal.status,
            icon=goal.icon,
            color=goal.color,
            percentage=percentage,
            remaining_amount=remaining,
            is_debt_payoff=is_debt_payoff,
            monthly_contribution=monthly,
            on_track=on_track,
        ))
    return summaries
