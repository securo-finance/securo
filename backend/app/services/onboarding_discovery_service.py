"""The first number of their own a person sees after the first-run conversation.

One finding, chosen by the intent they put first, computed from the
workspace's rows with the services the dashboard already uses. No model is
involved: with an assistant, the same finding is what it speaks about.
Without transactions there is nothing of theirs to show yet, and the answer
says so; the dashboard then asks for their numbers instead.
"""

import unicodedata
import uuid
from datetime import date
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.app_clock import app_today
from app.models.transaction import Transaction
from app.models.workspace import Workspace
from app.services import dashboard_service, financial_month, onboarding_service
from app.services.category_defaults import DEFAULT_CATEGORIES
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


def _fold(name: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", name.casefold()) if not unicodedata.combining(c)).strip()


#: The seeded categories that hold costs nobody trims month to month (rent,
#: taxes) or money that is not spending at all, in every language they are
#: seeded in. A budget proposed to free money never lands on one of them.
_NOT_FLEXIBLE = {
    _fold(name)
    for key in ("housing", "taxes", "investments", "transfers", "salary")
    for name in DEFAULT_CATEGORIES[key]["names"].values()
}


async def _top_category(session: AsyncSession, workspace: Workspace, user_id: uuid.UUID) -> Optional[dict]:
    """Where most of the flexible money went this month, or last month early
    in a new one: what the person can actually spend less on."""
    today = app_today()
    rule = financial_month.rule_for(workspace)
    span = financial_month.month_of(rule, today)
    month = financial_month.key_date(span)
    def flexible(rows):
        return [r for r in rows if r.total > 0 and r.category_id and _fold(r.category_name) not in _NOT_FLEXIBLE]

    rows = flexible(await dashboard_service.get_spending_by_category(session, workspace.id, user_id, month))
    if not rows and (today - span.start).days < 9:
        previous = financial_month.shift_key(span.key, -1)
        month = financial_month.key_date(financial_month.span_of_key(rule, previous))
        rows = flexible(await dashboard_service.get_spending_by_category(session, workspace.id, user_id, month))
    if not rows:
        return None
    rows.sort(key=lambda r: r.total, reverse=True)
    top = rows[0]
    finding: dict = {
        "kind": "top_category",
        "month": month.isoformat()[:7],
        # A budget proposed from this starts on the month under way, by its key.
        "budget_month": financial_month.key_date(span).isoformat(),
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
    current = financial_month.month_of(financial_month.rule_for(workspace), app_today()).key
    full = [_money(m.expenses) for m in trend if m.month != current and (m.expenses or m.income > 0)]
    if not any(full):
        full = [_money(m.expenses) for m in trend if m.expenses > 0]
    if not full:
        return None
    average = sum(full, Decimal(0)) / len(full)
    target = (average * months_wanted).quantize(_CENT, rounding=ROUND_HALF_UP)
    if target <= 0:
        # More came back than was spent (#1177): there is no reserve to call for.
        return None
    summary = await dashboard_service.get_summary(session, workspace.id, user_id)
    balance = max(_money(summary.total_balance_primary), Decimal(0))
    return {
        "kind": "reserve",
        "average_expenses": _cents(average),
        "months": months_wanted,
        "target": _cents(target),
        "covered": int((min(balance / target, Decimal(1)) * 100).quantize(Decimal(1), rounding=ROUND_DOWN)),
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
    # What every other intent needs for its own proposal, not only the first.
    extra: dict = {}
    if "reserve" in intents and (finding or {}).get("kind") != "reserve":
        record = workspace.onboarding if isinstance(workspace.onboarding, dict) else {}
        months = int((record.get("branch") or {}).get("months", "6")) if main == "reserve" else 6
        extra["reserve"] = await _reserve(session, workspace, user_id, months)
    if set(intents) & {"spending", "debt", "expenses"} and (finding or {}).get("kind") != "top_category":
        top = await _top_category(session, workspace, user_id)
        if top is not None:
            summary = await dashboard_service.get_summary(session, workspace.id, user_id)
            top["currency"] = summary.primary_currency
        extra["top_category"] = top
    return {"intent": main, "state": "with_data", "finding": finding, "extra": {k: v for k, v in extra.items() if v}}


#: Names for a proposed goal, in the languages the defaults are seeded in;
#: English otherwise. The person renames it before creating it if they like.
_RESERVE_NAME = {"pt": "Reserva de emergência", "es": "Fondo de emergencia", "en": "Emergency fund"}
_DREAM_NAME = {
    "trip": {"pt": "Viagem", "es": "Viaje", "en": "Trip"},
    "home": {"pt": "Casa", "es": "Casa", "en": "Home"},
    "car": {"pt": "Carro", "es": "Coche", "en": "Car"},
    "other": {"pt": "Meu sonho", "es": "Mi sueño", "en": "My dream"},
}
_DREAM_MONTHS = {"6m": 6, "1y": 12, "2y": 24}


def _name(names: dict, language: Optional[str]) -> str:
    return names.get((language or "en")[:2], names["en"])


def _months_ahead(start: date, months: int) -> date:
    year, month = divmod(start.month - 1 + months, 12)
    return date(start.year + year, month + 1, 1)


def _dream_goal(record: dict, language: Optional[str], currency: Optional[str]) -> Optional[dict]:
    """A goal for the dream they named, when they gave what it costs.

    The amount comes from the assistant's follow-up, picked from its own
    suggestions (each carries a number); without one there is no goal to
    propose, only the dream to talk about.
    """
    if "dream" not in (record.get("intents") or []):
        return None
    target = next(
        (n.get("value") for n in record.get("notes") or [] if isinstance(n, dict) and n.get("value")),
        None,
    )
    if not target:
        return None
    # The follow-up belongs to the first intent; a dream picked second keeps
    # only its name.
    branch = (record.get("branch") or {}) if (record.get("intents") or [None])[0] == "dream" else {}
    what = branch.get("what", "other")
    months = _DREAM_MONTHS.get(branch.get("when", ""))
    return {
        "kind": "create_goal",
        "proposed": {
            "name": _name(_DREAM_NAME.get(what, _DREAM_NAME["other"]), language),
            "target_amount": _cents(_money(target)),
            "currency": currency,
            "deadline": _months_ahead(app_today(), months).isoformat() if months else None,
            "initial_amount": 0.0,
            "icon": {"trip": "plane", "home": "home", "car": "car"}.get(what, "star"),
            "color": "#8B5CF6",
        },
        "apply_endpoint": "POST /api/goals",
    }


def proposals(
    discovery: dict, language: Optional[str], record: Optional[dict] = None, currency: Optional[str] = None
) -> list[dict]:
    """One-click proposals for what the person asked, never applied here.

    One for each intent that has what it needs, in the order they were
    picked: the reserve their average month calls for, the dream at the price
    they gave, a budget on the flexible category that took the most. Same
    payloads the assistant's propose tools return, so the chat renders them
    with its own cards and creates them only when the person confirms.
    """
    finding = discovery.get("finding") or {}
    extra = discovery.get("extra") or {}
    record = record or {}
    by_kind = {f["kind"]: f for f in [finding, *extra.values()] if f and f.get("kind")}
    intents = list(record.get("intents") or []) or [discovery.get("intent")]
    out: list[dict] = []
    budget_done = False
    for intent in intents:
        if intent == "reserve" and by_kind.get("reserve", {}).get("target"):
            out.append(_reserve_goal(by_kind["reserve"], language))
        elif intent == "dream":
            # Priced in the workspace's currency: the follow-up asked in it.
            dream = _dream_goal(record, language, currency or finding.get("currency"))
            if dream:
                out.append(dream)
        elif intent in ("spending", "debt", "expenses") and not budget_done:
            top = by_kind.get("top_category")
            if top and top.get("category_id") and top.get("amount"):
                out.append(_budget(top))
                budget_done = True
    return out


def _reserve_goal(reserve: dict, language: Optional[str]) -> dict:
    return {
        "kind": "create_goal",
        "proposed": {
            "name": _name(_RESERVE_NAME, language),
            "target_amount": float(reserve["target"]),
            "currency": reserve.get("currency"),
            "deadline": None,
            "initial_amount": 0.0,
            "icon": "shield",
            "color": "#10B981",
        },
        "apply_endpoint": "POST /api/goals",
    }


def _budget(top: dict) -> dict:
    # A tenth below what went there this month, rounded to a whole amount.
    amount = max(Decimal(1), (_money(top["amount"]) * Decimal("0.9")).quantize(Decimal(1), rounding=ROUND_DOWN))
    return {
        "kind": "create_budget",
        "proposed": {
            "category_id": top["category_id"],
            "category_name": top["category"],
            "month": top.get("budget_month") or app_today().replace(day=1).isoformat(),
            "amount": float(amount),
            "currency": top.get("currency"),
            "is_recurring": True,
        },
        "apply_endpoint": "POST /api/budgets",
    }
