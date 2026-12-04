"""The first number of their own a person sees after the first-run conversation.

One finding, chosen by the intent they put first, computed from the
workspace's rows with the services the dashboard already uses. No model is
involved: with an assistant, the same finding is what it speaks about.
Without transactions there is nothing of theirs to show yet, and the answer
says so; the dashboard then asks for their numbers instead.
"""

import uuid
from datetime import timedelta
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.models.transaction import Transaction
from app.models.workspace import Workspace
from app.services import dashboard_service, onboarding_service
from app.services.recurring_detector_service import detect_recurring_patterns


_CENT = Decimal("0.01")


def _money(value: float | Decimal) -> Decimal:
    """The dashboard hands its totals over as floats; read each one by its
    printed value (`str`), so a float's binary error never enters the sum."""
    return Decimal(str(value))


def _cents(value: Decimal) -> float:
    """Rounded to the cent half up, then a JSON number, as the dashboard sends."""
    return float(value.quantize(_CENT, rounding=ROUND_HALF_UP))


async def _has_transactions(session: AsyncSession, workspace_id: uuid.UUID) -> bool:
    found = await session.execute(
        select(Transaction.id).where(Transaction.workspace_id == workspace_id).limit(1)
    )
    return found.first() is not None


async def _top_category(session: AsyncSession, workspace: Workspace, user_id: uuid.UUID) -> Optional[dict]:
    """Where most of the money went this month, or last month early in a new one."""
    today = app_today()
    month = today.replace(day=1)
    rows = await dashboard_service.get_spending_by_category(session, workspace.id, user_id, month)
    rows = [r for r in rows if r.total > 0]
    if not rows and today.day < 10:
        month = (month - timedelta(days=1)).replace(day=1)
        rows = [r for r in await dashboard_service.get_spending_by_category(session, workspace.id, user_id, month) if r.total > 0]
    if not rows:
        return None
    rows.sort(key=lambda r: r.total, reverse=True)
    top = rows[0]
    finding: dict = {
        "kind": "top_category",
        "month": month.isoformat()[:7],
        "category": top.category_name,
        "category_id": top.category_id,
        "amount": _cents(_money(top.total)),
        "share": round(top.percentage, 1),
    }
    if len(rows) > 1 and rows[1].total > 0:
        finding["next_category"] = rows[1].category_name
        finding["ratio"] = round(top.total / rows[1].total, 1)
    return finding


async def _reserve(
    session: AsyncSession, workspace: Workspace, user_id: uuid.UUID, months_wanted: int
) -> Optional[dict]:
    """The average month's spending, the reserve it calls for, and how much of it the balance covers."""
    trend = await dashboard_service.get_monthly_trend(session, workspace.id, user_id, months=4)
    # The month under way is partial; the full ones before it say more. A full
    # month with money moving and nothing spent still counts, as a zero; a
    # month with no rows at all is before the history starts.
    # The trend lists only months with rows, so the month under way is found
    # by its label, not by its place.
    current = app_today().isoformat()[:7]
    full = [_money(m.expenses) for m in trend if m.month != current and (m.expenses > 0 or m.income > 0)]
    if not any(full):
        full = [_money(m.expenses) for m in trend if m.expenses > 0]
    if not full:
        return None
    average = sum(full, Decimal(0)) / len(full)
    summary = await dashboard_service.get_summary(session, workspace.id, user_id)
    target = (average * months_wanted).quantize(_CENT, rounding=ROUND_HALF_UP)
    balance = max(_money(summary.total_balance_primary), Decimal(0))
    return {
        "kind": "reserve",
        "average_expenses": _cents(average),
        "months": months_wanted,
        "target": _cents(target),
        "covered": int((min(balance / target, Decimal(1)) * 100).quantize(Decimal(1), rounding=ROUND_DOWN)) if target else 0,
        "currency": summary.primary_currency,
    }


async def _subscriptions(session: AsyncSession, workspace: Workspace) -> Optional[dict]:
    detected = await detect_recurring_patterns(session, workspace.id)
    if detected.active_subscriptions_count == 0:
        return None
    return {
        "kind": "subscriptions",
        "count": detected.active_subscriptions_count,
        "monthly": _cents(detected.total_monthly_subscription_cost),
        "currency": workspace.default_currency,
    }


async def discover(session: AsyncSession, workspace: Workspace, user_id: uuid.UUID) -> dict:
    intents = onboarding_service.intents_of(workspace)
    main = intents[0] if intents else None
    if not await _has_transactions(session, workspace.id):
        return {"intent": main, "state": "no_data", "finding": None}

    finding: Optional[dict] = None
    if main == "reserve":
        record = workspace.onboarding if isinstance(workspace.onboarding, dict) else {}
        months = int((record.get("branch") or {}).get("months", "6"))
        finding = await _reserve(session, workspace, user_id, months)
    elif main in ("spending", "debt", "expenses"):
        finding = await _top_category(session, workspace, user_id)
    if finding is None:
        finding = await _subscriptions(session, workspace)
    if finding is None:
        finding = await _top_category(session, workspace, user_id)
    if finding is not None and "currency" not in finding:
        summary = await dashboard_service.get_summary(session, workspace.id, user_id)
        finding["currency"] = summary.primary_currency
    return {"intent": main, "state": "with_data", "finding": finding}


#: Names for a proposed goal, in the languages the defaults are seeded in;
#: English otherwise. The person renames it before creating it if they like.
_RESERVE_NAME = {"pt": "Reserva de emergência", "es": "Fondo de emergencia", "en": "Emergency fund"}


def proposals(discovery: dict, language: Optional[str]) -> list[dict]:
    """One-click proposals that follow from the finding, never applied here.

    Same payloads the assistant's propose tools return, so the chat renders
    them with its own cards and creates them only when the person confirms.
    """
    finding = discovery.get("finding") or {}
    out: list[dict] = []
    if finding.get("kind") == "reserve" and finding.get("target"):
        name = _RESERVE_NAME.get((language or "en")[:2], _RESERVE_NAME["en"])
        out.append({
            "kind": "create_goal",
            "proposed": {
                "name": name,
                "target_amount": float(finding["target"]),
                "currency": finding.get("currency"),
                "deadline": None,
                "initial_amount": 0.0,
                "icon": "shield",
                "color": "#10B981",
            },
            "apply_endpoint": "POST /api/goals",
        })
    if finding.get("kind") == "top_category" and finding.get("category_id") and finding.get("amount"):
        # A tenth below what went there this month, rounded to a whole amount.
        amount = max(Decimal(1), (_money(finding["amount"]) * Decimal("0.9")).quantize(Decimal(1), rounding=ROUND_DOWN))
        out.append({
            "kind": "create_budget",
            "proposed": {
                "category_id": finding["category_id"],
                "category_name": finding["category"],
                "month": app_today().replace(day=1).isoformat(),
                "amount": float(amount),
                "currency": finding.get("currency"),
                "is_recurring": True,
            },
            "apply_endpoint": "POST /api/budgets",
        })
    return out
