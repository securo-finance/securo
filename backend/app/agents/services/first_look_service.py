"""The assistant's first look at a person's own numbers (ADR 0078).

The first-run conversation ends in a chat where the assistant says what it
will tell them once their accounts or a statement are in. This keeps that
promise: when the first transactions land (a connection's first sync or a
file import), it comes back to that same chat once with what it sees.

The facts are computed here from the services the dashboard uses; the model
only writes them up. The links under the message are computed too: the
uncategorized transactions when there are some, and Assets (to look at the
investments that came in, or to add a home, a car or investments). The
routines it offers (a weekly spending summary, and an investments bulletin
when there are investments) are asked about in the text; the assistant
proposes one only once the person says yes, with the arguments the agenda
gives it.

Once per workspace, and only for a workspace whose first-run conversation
handed over to a chat: without it there is no promise to keep and nobody
asked the assistant to speak first.
"""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.models.agent import Agent
from app.agents.models.conversation import Conversation
from app.agents.services import conversation_service
from app.core.app_clock import app_today
from app.models.account import Account
from app.models.transaction import Transaction
from app.models.user import User
from app.models.workspace import Workspace

logger = logging.getLogger(__name__)

#: What queues a first look: the same triggers as the recurring detection's
#: runs that follow new transactions without waiting.
TRIGGERS = frozenset({"first_sync", "import"})

#: Keys kept in `Workspace.onboarding`. The conversation is the one the
#: first-run conversation opened; the claim keeps two workers from writing
#: twice; the date says it was done.
CONVERSATION_KEY = "conversation_id"
CLAIM_KEY = "first_look_claimed_at"
DONE_KEY = "first_look_at"
#: A claim older than this is a worker that died: the next trigger may go.
CLAIM_TIMEOUT = timedelta(minutes=10)

#: Investments, as the asset types say it; the rest (a home, a car,
#: valuables) are things they own.
INVESTMENT_TYPES = frozenset({"investment", "stock", "etf", "crypto", "fund"})

_ASSETS_LABEL = {
    "pt": "Adicionar um bem ou investimento",
    "es": "Añadir un bien o una inversión",
    "en": "Add an asset or investment",
}
_INVESTMENTS_LABEL = {"pt": "Ver seus investimentos", "es": "Ver tus inversiones", "en": "See your investments"}
_UNCATEGORIZED_LABEL = {
    "pt": "Ver as transações sem categoria",
    "es": "Ver las transacciones sin categoría",
    "en": "See the uncategorized transactions",
}
#: The routines the first look asks about. Proposed only after a yes, as a
#: `create_routine` card the person still confirms. Name and instructions in
#: their language: the card shows both, and the assistant reads either when
#: the routine runs. Each one
#: is written to make sense alone, without this chat. The investments one is
#: offered only when investments came in.
WEEKLY = "weekly_spending"
INVESTMENTS = "investments_bulletin"
_ROUTINES: dict[str, dict[str, Any]] = {
    WEEKLY: {
        "schedule": {"frequency": "weekly", "weekdays": ["mon"], "time": "09:00"},
        "when": "every Monday at 9:00",
        "what": "a summary of how last week's spending went",
        "name": {"pt": "Resumo semanal dos gastos", "es": "Resumen semanal de gastos", "en": "Weekly spending summary"},
        "instructions": {
            "en": (
                "Look at the last 7 days: what was spent and received, the categories that took the most "
                "compared with an ordinary week, anything unusual (a charge much larger than usual, a new "
                "subscription, a recurring bill that did not come), budgets close to their limit and how the "
                "goals moved. Tell the person in a few short sentences, with the numbers, and suggest one "
                "thing they could do this week. If transactions wait for a category, say how many."
            ),
            "pt": (
                "Olhe os últimos 7 dias: o que foi gasto e recebido, as categorias que mais pesaram em "
                "comparação com uma semana normal, qualquer coisa fora do comum (uma cobrança bem maior que "
                "o normal, uma assinatura nova, uma conta recorrente que não veio), orçamentos perto do limite "
                "e como as metas andaram. Conte para a pessoa em poucas frases, com os números, e sugira uma "
                "coisa que ela possa fazer nesta semana. Se houver transações sem categoria, diga quantas."
            ),
            "es": (
                "Mira los últimos 7 días: lo gastado y lo recibido, las categorías que más pesaron frente a "
                "una semana normal, cualquier cosa fuera de lo común (un cargo mucho mayor de lo habitual, una "
                "suscripción nueva, una factura recurrente que no llegó), presupuestos cerca del límite y cómo "
                "avanzaron las metas. Cuéntaselo a la persona en pocas frases, con los números, y sugiere una "
                "cosa que pueda hacer esta semana. Si hay transacciones sin categoría, di cuántas."
            ),
        },
    },
    INVESTMENTS: {
        "schedule": {"frequency": "weekly", "weekdays": ["fri"], "time": "19:00"},
        "when": "every Friday at 19:00, after the markets close",
        "what": "a bulletin on their investments for the week",
        "name": {
            "pt": "Boletim semanal dos investimentos",
            "es": "Boletín semanal de inversiones",
            "en": "Weekly investments bulletin",
        },
        "instructions": {
            "en": (
                "The markets just closed for the week. Look at the person's investments: the total and how it "
                "moved this week, the holdings that rose or fell the most, how the money is spread across "
                "types and whether one holding or type weighs too much, and any maturity coming up. Tell them "
                "in a few short sentences, with the numbers. Explain, never tell them to buy or sell."
            ),
            "pt": (
                "O mercado acabou de fechar a semana. Olhe os investimentos da pessoa: o total e como ele "
                "variou na semana, os ativos que mais subiram ou caíram, como o dinheiro está distribuído "
                "entre os tipos e se algum ativo ou tipo pesa demais, e algum vencimento próximo. Conte em "
                "poucas frases, com os números. Explique, nunca diga para comprar ou vender."
            ),
            "es": (
                "Los mercados acaban de cerrar la semana. Mira las inversiones de la persona: el total y cómo "
                "varió en la semana, las posiciones que más subieron o bajaron, cómo se reparte el dinero entre "
                "tipos y si alguna posición o tipo pesa demasiado, y algún vencimiento cercano. Cuéntaselo en "
                "pocas frases, con los números. Explica, nunca digas que compre o venda."
            ),
        },
    },
}

_PROMPT = """You are the person's finance assistant in Securo. Their first transactions just came in ({how}), and when they set up the app you promised to tell them what you see. This message continues that chat.
Write in the language "{language}", plain text, short paragraphs, no headings, no lists, at most 10 sentences, in this order:
1. What came in (how many transactions, over which months) and the one or two things that stand out most in the facts: where most of the money goes, recurring charges, transactions waiting for a category (a statement often arrives with none categorized yet: say you can help sort them).
2. The weekly spending summary from the offers, as a question: say plainly what you would do and when (for example: every Monday morning I look at how last week's spending went and send you a short summary, with what changed and one thing worth doing), and ask whether they want you to set it up. Nothing is set up until they answer yes.
3. If investments are listed, comment on them in one or two sentences: how the money is spread across types and whether it is concentrated in one. Never tell them to buy or sell anything. Then, if the offers include the investments bulletin, ask about it the same way: when, and what it would cover.
   If no investments or assets are listed instead, ask whether they have any (investments, a home, a car) and say that adding them in Assets completes their net worth.
The summaries would arrive in their notifications. Links to the pages you mention appear under your message by themselves: never mention buttons, links, cards or the app's screens.
Quote numbers exactly as given, never invent one. Write amounts as money is written in that language (for example $4,200 or R$ 4.200,00), dates and times as a person would say them (for example September to December, Monday at 9). Do not use em dashes.
Offers: {offers}
Facts: {facts}"""


def _label(names: dict[str, str], language: str) -> str:
    return names.get(language[:2], names["en"])


def _language(user: Optional[User]) -> str:
    prefs = user.preferences if user is not None and isinstance(user.preferences, dict) else {}
    return str(prefs.get("language") or "en")


# --- Queueing -----------------------------------------------------------------


async def pending_agent(session: AsyncSession, workspace_id: uuid.UUID) -> Optional[uuid.UUID]:
    """The assistant of the workspace's first-run chat when its first look is
    still to come; None otherwise, so most imports and syncs queue nothing."""
    workspace = await session.get(Workspace, workspace_id)
    record = _record(workspace) if workspace is not None else {}
    raw_id = record.get(CONVERSATION_KEY)
    if not raw_id or record.get(DONE_KEY):
        return None
    try:
        conversation = await conversation_service.get_conversation(session, uuid.UUID(str(raw_id)), workspace_id)
    except ValueError:
        return None
    return conversation.agent_id if conversation is not None else None


def queue(workspace_id: uuid.UUID, agent_id: uuid.UUID, trigger: str) -> bool:
    """Queue a first look after new transactions landed. Call it after the
    caller's commit. Never raises, and does nothing when the assistant is
    off on this instance or the trigger is not one that follows new data."""
    if trigger not in TRIGGERS:
        return False
    from app.core.feature_flags import feature_flag

    if not feature_flag("AGENTS_ENABLED"):
        return False
    try:
        from app.agents.tasks.first_look import first_look

        first_look.delay(str(workspace_id), str(agent_id))
        return True
    except Exception:
        logger.exception("Could not queue the first look for workspace %s", workspace_id)
        return False


# --- Facts --------------------------------------------------------------------


async def facts(session: AsyncSession, workspace: Workspace, user_id: uuid.UUID) -> dict[str, Any]:
    """What came in and what it says, as numbers the model may quote."""
    from app.services import asset_service, dashboard_service, financial_month
    from app.services.recurring_detector_service import detect_recurring_patterns

    span = (
        await session.execute(
            select(func.count(Transaction.id), func.min(Transaction.date), func.max(Transaction.date)).where(
                Transaction.workspace_id == workspace.id, Transaction.source != "opening_balance"
            )
        )
    ).one()
    accounts = await session.scalar(
        select(func.count(Account.id)).where(Account.workspace_id == workspace.id)
    ) or 0
    summary = await dashboard_service.get_summary(session, workspace.id, user_id)
    currency = summary.primary_currency
    out: dict[str, Any] = {
        "transactions": int(span[0] or 0),
        "from": span[1].isoformat() if span[1] else None,
        "to": span[2].isoformat() if span[2] else None,
        "accounts": int(accounts),
        "currency": currency,
        "waiting_for_category": int(summary.pending_categorization or 0),
    }

    # The full months say more than the one under way.
    rule = financial_month.rule_for(workspace)
    span = financial_month.month_of(rule, app_today())
    current = span.key
    trend = await dashboard_service.get_monthly_trend(session, workspace.id, user_id, months=4)
    full = [m for m in trend if m.month != current and (m.expenses > 0 or m.income > 0)]
    if full:
        out["average_month"] = {
            "income": round(sum(m.income for m in full) / len(full), 2),
            "expenses": round(sum(m.expenses for m in full) / len(full), 2),
            "months": len(full),
        }

    month = financial_month.key_date(span)
    rows = [r for r in await dashboard_service.get_spending_by_category(session, workspace.id, user_id, month) if r.total > 0 and r.category_id]
    if not rows and full:
        previous = financial_month.shift_key(span.key, -1)
        last = financial_month.key_date(financial_month.span_of_key(rule, previous))
        rows = [r for r in await dashboard_service.get_spending_by_category(session, workspace.id, user_id, last) if r.total > 0 and r.category_id]
        month = last
    if rows:
        rows.sort(key=lambda r: r.total, reverse=True)
        out["top_categories"] = {
            "month": month.isoformat()[:7],
            "rows": [{"category": r.category_name, "amount": round(r.total, 2), "share": round(r.percentage, 1)} for r in rows[:3]],
        }

    detected = await detect_recurring_patterns(session, workspace.id)
    if detected.active_subscriptions_count:
        out["recurring_charges"] = {
            "count": detected.active_subscriptions_count,
            "monthly": round(float(detected.total_monthly_subscription_cost), 2),
        }

    assets = [a for a in await asset_service.get_assets(session, workspace.id) if not a.is_sold]
    # In the summary's currency before anything is added up; an asset with no
    # rate keeps no value and stays out of the totals (never a 1:1 guess).
    rates: dict = {}
    for a in assets:
        await asset_service.stamp_primary_values(session, a, currency, rates)
    investments = [a for a in assets if a.type in INVESTMENT_TYPES]
    owned = [a for a in assets if a.type not in INVESTMENT_TYPES]

    def value(a) -> float:
        return float(a.current_value_primary or 0)

    if investments:
        unpriced = sum(1 for a in investments if a.current_value_primary is None)
        by_type: dict[str, float] = {}
        for a in investments:
            by_type[a.type] = by_type.get(a.type, 0.0) + value(a)
        total = sum(by_type.values())
        out["investments"] = {
            "count": len(investments),
            "total": round(total, 2),
            "by_type": [
                {"type": t, "value": round(v, 2), "share": round(v / total * 100, 1) if total else 0.0}
                for t, v in sorted(by_type.items(), key=lambda kv: kv[1], reverse=True)
            ],
            "largest": [{"name": a.name, "value": round(value(a), 2)} for a in sorted(investments, key=value, reverse=True)[:3]],
        }
        if unpriced:
            out["investments"]["without_a_value_in_currency"] = unpriced
    if owned:
        out["other_assets"] = [{"name": a.name, "type": a.type} for a in owned[:5]]
    return out


# --- Buttons ------------------------------------------------------------------


def _link(page: str, label: str, filters: Optional[dict] = None) -> Optional[dict]:
    from app.agents.runtime import app_map

    result = app_map.call({"page": page, "filters": filters or {}, "open": False, "label": label})
    return result["data"] if result.get("ok") else None


def offers(found: dict[str, Any]) -> list[str]:
    """The routines to offer, in the order the message speaks of them."""
    return [WEEKLY, INVESTMENTS] if found.get("investments") else [WEEKLY]


def buttons(found: dict[str, Any], language: str) -> list[tuple[str, dict]]:
    """(tool name, result data) for each link under the message, in the
    order the message speaks of them. Only links, which open a page and
    change nothing: the routines are asked about in the text, and proposed
    only once the person says yes (see `agenda_primer`)."""
    out: list[tuple[str, dict]] = []
    if found.get("waiting_for_category"):
        link = _link("transactions", _label(_UNCATEGORIZED_LABEL, language), {"uncategorized": True})
        if link:
            out.append(("show_page", link))
    if found.get("investments"):
        link = _link("assets", _label(_INVESTMENTS_LABEL, language))
    else:
        link = _link("assets", _label(_ASSETS_LABEL, language))
    if link:
        out.append(("show_page", link))
    return out


def routine_arguments(key: str, language: str) -> dict[str, Any]:
    """The `propose_create_routine` arguments for one of the offered routines,
    in the person's language: what the assistant sends once they say yes."""
    spec = _ROUTINES[key]
    return {
        "name": _label(spec["name"], language),
        "instructions": _label(spec["instructions"], language),
        "schedule": dict(spec["schedule"]),
        "notify": "always",
    }


# --- The run ------------------------------------------------------------------


@dataclass
class Outcome:
    status: str
    conversation_id: Optional[uuid.UUID] = None


def _record(workspace: Workspace) -> dict:
    return dict(workspace.onboarding) if isinstance(workspace.onboarding, dict) else {}


def _claimed(record: dict, now: datetime) -> bool:
    raw = record.get(CLAIM_KEY)
    if not isinstance(raw, str):
        return False
    try:
        return now - datetime.fromisoformat(raw) < CLAIM_TIMEOUT
    except ValueError:
        return False


async def _claim(session: AsyncSession, workspace_id: uuid.UUID) -> tuple[Optional[Workspace], Optional[Conversation], str]:
    """The workspace and its first-run chat, claimed for this run; or why not."""
    workspace = await session.scalar(select(Workspace).where(Workspace.id == workspace_id).with_for_update())
    if workspace is None:
        return None, None, "no_workspace"
    record = _record(workspace)
    if record.get(DONE_KEY):
        return None, None, "done"
    raw_id = record.get(CONVERSATION_KEY)
    if not raw_id:
        return None, None, "no_conversation"
    from app.services import workspace_status_service

    if await workspace_status_service.is_suspended(session, workspace_id):
        # Not done: once the workspace is active again, the next import tries.
        return None, None, "suspended"
    now = datetime.now(timezone.utc)
    if _claimed(record, now):
        return None, None, "busy"
    conversation = None
    try:
        conversation = await conversation_service.get_conversation(session, uuid.UUID(str(raw_id)), workspace_id)
    except ValueError:
        pass
    if conversation is None:
        # The chat was deleted: nowhere to come back to, and nothing to retry.
        workspace.onboarding = {**record, DONE_KEY: now.isoformat()}
        await session.commit()
        return None, None, "conversation_gone"
    has_data = await session.scalar(
        select(Transaction.id).where(Transaction.workspace_id == workspace_id).limit(1)
    )
    if has_data is None:
        return None, None, "no_data"
    workspace.onboarding = {**record, CLAIM_KEY: now.isoformat()}
    await session.commit()
    return workspace, conversation, "claimed"


async def _mark(session: AsyncSession, workspace_id: uuid.UUID, done: bool) -> None:
    """Drop the claim, and mark the first look done when it is; the caller commits."""
    workspace = await session.scalar(
        select(Workspace).where(Workspace.id == workspace_id).with_for_update()
        .execution_options(populate_existing=True)
    )
    if workspace is None:
        return
    record = _record(workspace)
    record.pop(CLAIM_KEY, None)
    if done:
        record[DONE_KEY] = datetime.now(timezone.utc).isoformat()
    workspace.onboarding = record


async def _release(session: AsyncSession, workspace_id: uuid.UUID, done: bool) -> None:
    await _mark(session, workspace_id, done)
    await session.commit()


async def _write(session: AsyncSession, agent: Agent, language: str, how: str, found: dict) -> Optional[str]:
    offered = [{"what": _ROUTINES[k]["what"], "when": _ROUTINES[k]["when"]} for k in offers(found)]
    from app.agents.providers.base import ChatMessage
    from app.agents.runtime.executor import _provider_and_model_for

    provider, model = await _provider_and_model_for(session, agent)
    if not model:
        return None
    system = _PROMPT.format(
        how=how,
        language=language,
        offers=json.dumps(offered, ensure_ascii=False),
        facts=json.dumps(found, ensure_ascii=False, default=str),
    )
    response = await provider.chat(
        [ChatMessage(role="system", content=system), ChatMessage(role="user", content="Write the message now.")],
        model=model,
        temperature=0.3,
        # Room for a model that reasons before it writes: one call, once.
        max_tokens=2000,
    )
    content = (response.content or "").strip()
    for marker in ("</think>", "</reasoning>"):
        if marker in content:
            content = content.split(marker, 1)[1].strip()
    return content or None


async def run(session: AsyncSession, workspace_id: uuid.UUID) -> Outcome:
    """Come back to the first-run chat with the first look, once.

    A failure leaves it undone, so the next import or first sync tries again;
    a chat that was deleted or a workspace that never had one ends it.
    """
    workspace, conversation, status = await _claim(session, workspace_id)
    if workspace is None or conversation is None:
        return Outcome(status)
    done = False
    try:
        agent = await session.get(Agent, conversation.agent_id)
        if agent is None or agent.is_archived:
            await _release(session, workspace_id, True)
            done = True
            return Outcome("no_assistant")
        user = await session.get(User, conversation.user_id)
        language = _language(user)
        found = await facts(session, workspace, conversation.user_id)
        has_connection = bool(
            await session.scalar(
                select(Transaction.id).where(
                    Transaction.workspace_id == workspace_id, Transaction.source == "sync"
                ).limit(1)
            )
        )
        how = "from a bank connection" if has_connection else "from a statement they imported"
        text = await _write(session, agent, language, how, found)
        if not text:
            return Outcome("no_text")
        shown = buttons(found, language)
        calls = [
            # Unique per conversation: the chat remembers an applied card by this id.
            {"id": f"first_look_{conversation.id.hex}_{i}", "name": name, "arguments": {}}
            for i, (name, _) in enumerate(shown)
        ]
        # The messages and the done mark commit together, and only while the
        # workspace is active (ADR 0052): a failure or a suspension in between
        # leaves nothing behind and the first look still to come.
        await conversation_service.append_message(
            session, conversation_id=conversation.id, role="assistant", content=text,
            tool_calls=calls or None, commit=False,
        )
        for call, (name, data) in zip(calls, shown):
            await conversation_service.append_message(
                session,
                conversation_id=conversation.id,
                role="tool",
                content=json.dumps(data, default=str),
                tool_result={"tool_call_id": call["id"], "name": name, "data": data, "ok": True},
                commit=False,
            )
        from app.services import workspace_status_service

        if workspace_id not in await workspace_status_service.hold_active(session, [workspace_id]):
            await session.rollback()
            return Outcome("suspended")
        await _mark(session, workspace_id, done=True)
        await session.commit()
        done = True
        return Outcome("posted", conversation.id)
    except Exception:
        await session.rollback()
        logger.exception("first look failed for workspace %s", workspace_id)
        return Outcome("failed")
    finally:
        if not done:
            await _release(session, workspace_id, False)


# --- The first steps, as the conversation goes on --------------------------------

#: How many of the person's messages in the first-run chat the agenda guides:
#: after that it is an ordinary chat.
AGENDA_TURNS = 12
#: Room for the assistant's own earlier words in the primer.
_EARLIER_CHARS = 2400

_AGENDA = """This chat began in the first-run conversation, and you spoke before the person wrote anything. What you said then (they read it; it is not repeated in the history below):
{earlier}

The first steps they have not taken yet, most useful first:
{topics}

How to use them: always answer what the person asked first. When they say yes to something you already asked about (in what you said before or later), do it right away with your tools: for a routine, call propose_create_routine with the arguments given for it below, then tell them it is waiting for their confirmation. Otherwise, only when the conversation leaves room for it, offer the next step in one short sentence, in your own words, and act with your tools (propose, open a page) once they agree. Never more than one step per message, never a list of steps. When they decline one or change the subject, drop it and do not bring it back in this chat. When nothing above is left, or they only want to talk about something else, just help them."""


def _about_investments(text: str) -> bool:
    folded = text.casefold()
    return "invest" in folded or "inversi" in folded


def _topics(
    progress,
    found_assets: bool,
    found_investments: bool,
    waiting: int,
    has_weekly: bool,
    has_bulletin: bool,
    audience: str,
    weekly_args: Optional[dict] = None,
    bulletin_args: Optional[dict] = None,
) -> list[str]:
    out: list[str] = []
    if not progress.transactions:
        out.append("Bring their numbers in: connect a bank or import a statement (open the import page).")
    if waiting:
        out.append(f"{waiting} transactions wait for a category: offer to sort them and to create rules so the next ones sort themselves.")
    if found_investments:
        out.append("Their investments came in: offer to go through how the money is spread and how it performed.")
    elif not found_assets:
        out.append("No investments or assets yet: ask whether they have investments, a home or a car, and help add them in Assets (propose creating the asset).")
    if not progress.budget and progress.transactions:
        out.append("No budget yet: propose one on the category that takes the most flexible money.")
    if not progress.goal:
        out.append("No goal yet: ask what they are saving for (an emergency fund is a good first one) and propose the goal.")
    if not has_weekly:
        out.append(
            "No weekly spending summary yet: ask whether they want a routine where every Monday morning you "
            "look at how last week's spending went and send them a short summary. On yes, propose_create_routine "
            f"with: {json.dumps(weekly_args or {}, ensure_ascii=False)}"
        )
    if found_investments and not has_bulletin:
        out.append(
            "No investments bulletin yet: ask whether they want a routine every Friday evening, after the "
            "markets close, on how their investments moved that week. On yes, propose_create_routine with: "
            f"{json.dumps(bulletin_args or {}, ensure_ascii=False)}"
        )
    if not progress.shared and audience in ("couple", "business"):
        out.append("They share their money with others: suggest inviting them to the workspace, each with their own login.")
    return out


async def agenda_primer(
    session: AsyncSession, workspace_id: uuid.UUID, conversation_id: uuid.UUID, user_id: uuid.UUID
) -> Optional[str]:
    """For the first-run chat only, during its first messages: what the
    assistant said before the person wrote, and the first steps still open.
    None for any other chat."""
    from app.agents.models.routine import AgentRoutine
    from app.models.asset import Asset
    from app.services import dashboard_service, getting_started_service

    workspace = await session.get(Workspace, workspace_id)
    record = _record(workspace) if workspace is not None else {}
    if record.get(CONVERSATION_KEY) != str(conversation_id):
        return None
    rows = await conversation_service.list_messages(session, conversation_id, limit=400)
    if sum(1 for m in rows if m.role == "user") > AGENDA_TURNS:
        return None
    earlier: list[str] = []
    for m in rows:
        if m.role == "user":
            break
        if m.role == "assistant" and m.content:
            earlier.append(m.content.strip())
    said = "\n\n".join(earlier)[:_EARLIER_CHARS] or "(nothing)"

    language = _language(await session.get(User, user_id))
    progress = await getting_started_service.get_progress(session, workspace_id)
    assets = (
        await session.execute(
            select(Asset.type).where(Asset.workspace_id == workspace_id, Asset.is_archived.is_(False))
        )
    ).scalars().all()
    routines = (
        await session.execute(
            select(AgentRoutine.name, AgentRoutine.instructions).where(AgentRoutine.workspace_id == workspace_id)
        )
    ).all()
    has_bulletin = any(_about_investments(f"{name} {text}") for name, text in routines)
    has_weekly = any(not _about_investments(f"{name} {text}") for name, text in routines)
    waiting = 0
    if progress.transactions:
        waiting = await dashboard_service.count_pending_categorization(session, workspace_id)
    topics = _topics(
        progress,
        found_assets=bool(assets),
        found_investments=any(t in INVESTMENT_TYPES for t in assets),
        waiting=waiting,
        has_weekly=has_weekly,
        has_bulletin=has_bulletin,
        audience=str(record.get("audience") or "personal"),
        weekly_args=routine_arguments(WEEKLY, language),
        bulletin_args=routine_arguments(INVESTMENTS, language),
    )
    listed = "\n".join(f"- {t}" for t in topics) or "- (none left)"
    return _AGENDA.format(earlier=said, topics=listed)
