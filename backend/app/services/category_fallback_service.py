"""An agent for the transactions no categorization rule matched (ADR 0076).

Rules run first and stay the only deterministic part. What they leave
without a category can go to one of the workspace's agents, picked on the
rules page: the agent gets the workspace's categories and the transactions,
answers with one category per transaction (or none), and this module
writes the answer. The model never writes anything itself.

It is part of the agents module: available while AGENTS_ENABLED is on. On a
managed instance nobody configures it: the operator sets the mode
(MANAGED_CATEGORY_FALLBACK) and the model (MANAGED_CATEGORY_FALLBACK_PROVIDER,
MANAGED_CATEGORY_FALLBACK_MODEL). There it is no agent at all: nothing shows
in the chat or the agents list. Off, or with no agent picked, nothing here
runs and no transaction leaves the instance.
"""
from __future__ import annotations

import json
import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.feature_flags import feature_flag
from app.models.category import Category
from app.models.category_suggestion import CategoryFallbackSettings, CategorySuggestion
from app.models.mortgage_payment_allocation import MORTGAGE_PRINCIPAL_SOURCE
from app.models.payee import Payee
from app.models.rule import Rule
from app.models.transaction import Transaction

logger = logging.getLogger(__name__)

MODES = ("suggest", "apply")
# How many transactions go in one request to the model, and at most per run.
BATCH_SIZE = 25
RUN_LIMIT = 200
# Accepted this many times for the same payee and category, and the person
# is offered a rule, so the next one never needs the agent.
RULE_HINT_AFTER = 3



# Rows that are bookkeeping, not spending or income.
_NEVER_SENT_SOURCES = (MORTGAGE_PRINCIPAL_SOURCE, "opening_balance")


def _managed() -> bool:
    return get_settings().managed_instance


def available() -> bool:
    """Whether the fallback can run here at all.

    Self-hosted: whenever the agents module is on (each workspace still has
    to pick an agent). Managed: only when the operator turned it on.
    """
    if not feature_flag("AGENTS_ENABLED"):
        return False
    return not _managed() or get_settings().managed_category_fallback != "off"


def configurable() -> bool:
    """Whether people choose the agent and the mode (never on a managed instance)."""
    return feature_flag("AGENTS_ENABLED") and not _managed()


async def get_settings_row(
    session: AsyncSession, workspace_id: uuid.UUID
) -> Optional[CategoryFallbackSettings]:
    return (
        await session.execute(
            select(CategoryFallbackSettings).where(CategoryFallbackSettings.workspace_id == workspace_id)
        )
    ).scalar_one_or_none()


async def _agent(session: AsyncSession, workspace_id: uuid.UUID, agent_id: Optional[uuid.UUID]):
    if agent_id is None:
        return None
    from app.agents.models.agent import Agent

    return (
        await session.execute(
            select(Agent).where(
                Agent.id == agent_id, Agent.workspace_id == workspace_id, Agent.is_archived.is_(False)
            )
        )
    ).scalar_one_or_none()


async def selectable_agents(session: AsyncSession, workspace_id: uuid.UUID, user_id: uuid.UUID) -> list[Any]:
    """The person's own agents in this workspace.

    Only their own: the agent runs on its creator's connection and key, and
    a key is its owner's to spend, never another member's.
    """
    if not configurable():
        return []
    from app.agents.models.agent import Agent

    return list(
        (
            await session.execute(
                select(Agent)
                .where(
                    Agent.workspace_id == workspace_id,
                    Agent.user_id == user_id,
                    Agent.is_archived.is_(False),
                    Agent.is_managed.is_(False),
                )
                .order_by(Agent.name)
            )
        ).scalars()
    )


async def save_settings(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    *,
    agent_id: Optional[uuid.UUID],
    mode: str,
) -> CategoryFallbackSettings:
    mode = (mode or "suggest").strip().lower()
    if mode not in MODES:
        raise ValueError(f"Unknown mode: {mode}")
    if agent_id is not None:
        allowed = {a.id for a in await selectable_agents(session, workspace_id, user_id)}
        if agent_id not in allowed:
            raise LookupError("Agent not found")
    row = await get_settings_row(session, workspace_id)
    if row is None:
        row = CategoryFallbackSettings(workspace_id=workspace_id)
        session.add(row)
    if agent_id is not None and row.agent_id != agent_id:
        row.enabled_at = datetime.now(timezone.utc)
    row.agent_id = agent_id
    row.mode = mode
    row.updated_by_user_id = user_id
    await session.commit()
    await session.refresh(row)
    return row


def _candidates_query(workspace_id: uuid.UUID):
    """Transactions the rules left without a category, not yet read by the agent.

    A split row has a category in each part, a transfer leg is not spending,
    an opening balance is not a purchase or an income, a mortgage principal
    entry keeps no category, and a row the person ignored is out of their
    numbers: none of them go.
    """
    already = select(CategorySuggestion.transaction_id).where(CategorySuggestion.workspace_id == workspace_id)
    return select(Transaction).where(
        Transaction.workspace_id == workspace_id,
        Transaction.category_id.is_(None),
        Transaction.has_category_lines.is_(False),
        Transaction.transfer_pair_id.is_(None),
        Transaction.source.not_in(_NEVER_SENT_SOURCES),
        Transaction.is_ignored.is_(False),
        Transaction.id.not_in(already),
    )


async def count_waiting(
    session: AsyncSession, workspace_id: uuid.UUID, *, created_before: Optional[datetime] = None
) -> int:
    """Uncategorized transactions the agent has not read yet.

    With `created_before`, only the ones from before the agent was picked:
    the history the background pass leaves alone until someone asks.
    """
    q = _candidates_query(workspace_id).with_only_columns(func.count(Transaction.id))
    if created_before is not None:
        q = q.where(Transaction.created_at < created_before)
    return int(await session.scalar(q) or 0)


async def waiting_for_people(session: AsyncSession, workspace_id: uuid.UUID) -> tuple[int, Optional[datetime]]:
    """How many suggestions wait for a person, and when the newest arrived."""
    count, newest = (
        await session.execute(
            select(func.count(CategorySuggestion.id), func.max(CategorySuggestion.created_at))
            .join(Transaction, Transaction.id == CategorySuggestion.transaction_id)
            .where(
                CategorySuggestion.workspace_id == workspace_id,
                CategorySuggestion.status == "pending",
                CategorySuggestion.category_id.is_not(None),
                Transaction.category_id.is_(None),
            )
        )
    ).one()
    return int(count or 0), (newest if count else None)


async def count_pending(session: AsyncSession, workspace_id: uuid.UUID) -> int:
    """Suggestions waiting for a person, on rows still without a category."""
    return int(
        await session.scalar(
            select(func.count(CategorySuggestion.id))
            .join(Transaction, Transaction.id == CategorySuggestion.transaction_id)
            .where(
                CategorySuggestion.workspace_id == workspace_id,
                CategorySuggestion.status == "pending",
                CategorySuggestion.category_id.is_not(None),
                Transaction.category_id.is_(None),
            )
        )
        or 0
    )


# --- The model -----------------------------------------------------------

_SYSTEM = (
    "You categorize personal finance transactions. You get a numbered list of "
    "categories and a numbered list of transactions. For each transaction pick "
    "the one category that fits best, by its number, or null when none fits or "
    "you cannot tell. Never invent a category. Answer with JSON only, no prose: "
    '{"results": [{"t": <transaction number>, "c": <category number or null>, '
    '"confidence": <0-100>}]}'
)


def _transaction_line(n: int, tx: Transaction) -> str:
    kind = "income" if tx.type == "credit" else "expense"
    parts = [f"{n}. {tx.description}"]
    if tx.payee and tx.payee.strip().lower() != (tx.description or "").strip().lower():
        parts.append(f"payee: {tx.payee}")
    parts.append(f"{kind} {tx.amount} {tx.currency}")
    parts.append(str(tx.date))
    return " | ".join(parts)


def _prompt(categories: list[Category], txs: list[Transaction], guidance: str) -> str:
    cats = "\n".join(f"{i}. {c.name}" for i, c in enumerate(categories, start=1))
    rows = "\n".join(_transaction_line(i, t) for i, t in enumerate(txs, start=1))
    extra = f"\n\nThe person's own guidance:\n{guidance.strip()}" if guidance and guidance.strip() else ""
    return f"Categories:\n{cats}\n\nTransactions:\n{rows}{extra}"


def parse_answer(text: str, n_categories: int, n_transactions: int) -> dict[int, tuple[Optional[int], Optional[int]]]:
    """The model's JSON as {transaction number: (category number, confidence)}.

    Anything out of range or malformed is dropped: a wrong answer becomes no
    answer, never a category the workspace does not have.
    """
    cleaned = re.sub(r"^```(?:json)?|```$", "", (text or "").strip(), flags=re.MULTILINE).strip()
    try:
        value = json.loads(cleaned)
    except json.JSONDecodeError:
        start, end = cleaned.find("{"), cleaned.rfind("}")
        if start < 0 or end <= start:
            return {}
        try:
            value = json.loads(cleaned[start : end + 1])
        except json.JSONDecodeError:
            return {}
    items = value.get("results") if isinstance(value, dict) else value
    if not isinstance(items, list):
        return {}
    out: dict[int, tuple[Optional[int], Optional[int]]] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        t, c, conf = item.get("t"), item.get("c"), item.get("confidence")
        if not isinstance(t, int) or isinstance(t, bool) or not 1 <= t <= n_transactions:
            continue
        cat = c if isinstance(c, int) and not isinstance(c, bool) and 1 <= c <= n_categories else None
        confidence = None
        if isinstance(conf, (int, float)) and not isinstance(conf, bool):
            confidence = max(0, min(100, int(round(conf))))
        out[t] = (cat, confidence)
    return out


async def _assignable_categories(session: AsyncSession, workspace_id: uuid.UUID) -> list[Category]:
    """Categories a person could pick for a purchase or an income.

    Hidden ones are out, as in the pickers. So are the ones that change
    balances (ignored, treated as transfer): that is a decision for a person
    or a rule, not a guess.
    """
    return list(
        (
            await session.execute(
                select(Category)
                .where(
                    Category.workspace_id == workspace_id,
                    Category.is_hidden.is_(False),
                    Category.is_ignored.is_(False),
                    Category.treat_as_transfer.is_(False),
                )
                .order_by(Category.name)
            )
        ).scalars()
    )


@dataclass
class RunResult:
    status: str  # done, off, no_agent, cannot_run, failed
    read: int = 0
    suggested: int = 0
    applied: int = 0
    unanswered: int = 0
    error: Optional[str] = None
    detail: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "status": self.status,
            "read": self.read,
            "suggested": self.suggested,
            "applied": self.applied,
            "unanswered": self.unanswered,
            "error": self.error,
        }


@dataclass
class _Answerer:
    """Who answers, on whose behalf, and with what extra guidance."""

    user_id: uuid.UUID
    agent_id: Optional[uuid.UUID]
    guidance: str
    agent: Any = None  # self-hosted: the picked agent; managed: none


async def _managed_setup(session: AsyncSession, workspace_id: uuid.UUID):
    """The operator's mode and a classifier that is no agent, on a managed instance.

    The settings row is made the first time the workspace is seen, so only
    transactions created from then on are read: turning this on for an
    instance never sends anyone's history to the model. The run acts for the
    workspace's creator, as everything else done in the background does.
    """
    from app.models.workspace import Workspace

    mode = get_settings().managed_category_fallback
    row = await get_settings_row(session, workspace_id)
    if row is None:
        row = CategoryFallbackSettings(workspace_id=workspace_id, enabled_at=datetime.now(timezone.utc), mode=mode)
        session.add(row)
        await session.commit()
    elif row.mode != mode:
        row.mode = mode
        await session.commit()
    workspace = await session.get(Workspace, workspace_id)
    if workspace is None:
        return row, None
    return row, _Answerer(user_id=workspace.created_by_user_id, agent_id=None, guidance="")


def _managed_provider():
    """The operator's classifier model, falling back to the assistant's, then the default."""
    import os

    from app.agents.runtime.executor import instance_provider
    from app.agents.services import managed_assistant

    settings = get_settings()
    name = settings.managed_category_fallback_provider.strip() or managed_assistant.managed_provider_name()
    model = (
        settings.managed_category_fallback_model.strip()
        or managed_assistant.managed_model()
        or os.getenv("AGENTS_DEFAULT_MODEL", "")
    )
    return instance_provider(name, model or None), model


async def _creator_refusal(session: AsyncSession, workspace_id: uuid.UUID, user_id: uuid.UUID) -> Optional[str]:
    """Why the agent's creator can no longer categorize here, if they cannot."""
    from app.models.user import User
    from app.models.workspace import Workspace
    from app.services.workspace_service import get_membership, is_workspace_manager
    from app.services.workspace_status_service import account_write_refusal, write_hold

    member = await get_membership(session, workspace_id, user_id)
    if member is None and not await is_workspace_manager(session, workspace_id, user_id):
        return "the agent's creator left the workspace"
    if member is not None and getattr(member, "role", None) == "viewer":
        return "the agent's creator can no longer change this workspace"
    workspace = await session.get(Workspace, workspace_id)
    user = await session.get(User, user_id)
    if workspace is None or user is None:
        return "the workspace or the agent's creator is gone"
    return write_hold(workspace, user) or account_write_refusal(user)


async def run(session: AsyncSession, workspace_id: uuid.UUID, *, backfill: bool = False) -> RunResult:
    """Read what the rules left uncategorized and write the agent's answers.

    The background pass (`backfill=False`) only reads transactions created
    since the agent was picked. "Run now" (`backfill=True`) reads any.
    """
    if not available():
        return RunResult(status="off")
    answerer: Optional[_Answerer]
    if _managed():
        settings, answerer = await _managed_setup(session, workspace_id)
    else:
        settings = await get_settings_row(session, workspace_id)
        if settings is None or settings.agent_id is None:
            return RunResult(status="no_agent")
        agent = await _agent(session, workspace_id, settings.agent_id)
        answerer = (
            _Answerer(user_id=agent.user_id, agent_id=agent.id, guidance=agent.system_prompt or "", agent=agent)
            if agent is not None
            else None
        )
    if answerer is None:
        return RunResult(status="no_agent")
    refusal = await _creator_refusal(session, workspace_id, answerer.user_id)
    if refusal:
        return RunResult(status="cannot_run", error=refusal)

    q = _candidates_query(workspace_id)
    if not backfill and settings.enabled_at is not None:
        q = q.where(Transaction.created_at >= settings.enabled_at)
    txs = list((await session.execute(q.order_by(Transaction.date.desc()).limit(RUN_LIMIT))).scalars())
    settings.last_run_at = datetime.now(timezone.utc)
    if not txs:
        await session.commit()
        return RunResult(status="done")

    categories = await _assignable_categories(session, workspace_id)
    if not categories:
        await session.commit()
        return RunResult(status="done")

    from app.agents.runtime.executor import _provider_and_model_for
    from app.agents.services.usage_service import record_usage

    if answerer.agent is not None:
        provider, model = await _provider_and_model_for(session, answerer.agent)
    else:
        provider, model = _managed_provider()
    result = RunResult(status="done")
    mode = settings.mode
    agent_id, agent_user_id = answerer.agent_id, answerer.user_id
    guidance = answerer.guidance
    to_apply: dict[uuid.UUID, list[uuid.UUID]] = {}

    for start in range(0, len(txs), BATCH_SIZE):
        batch = txs[start : start + BATCH_SIZE]
        messages = _messages(categories, batch, guidance)
        try:
            started = datetime.now(timezone.utc)
            answer = await provider.chat(messages, model=model, temperature=0.0)
            latency = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)
        except Exception as exc:  # the provider's error, kept short for the person
            logger.warning("category fallback: model call failed for workspace %s: %s", workspace_id, exc)
            result.status = "failed"
            result.error = str(exc)[:300]
            break
        try:
            await record_usage(
                session,
                user_id=agent_user_id,
                agent_id=agent_id,
                conversation_id=None,
                message_id=None,
                provider=getattr(provider, "name", "") or "",
                model=model,
                kind="categorize",
                input_tokens=answer.usage.input_tokens,
                output_tokens=answer.usage.output_tokens,
                latency_ms=latency,
            )
        except Exception:  # usage is bookkeeping: never lose the answers for it
            logger.exception("category fallback: could not record usage")
            await session.rollback()
        parsed = parse_answer(answer.content, len(categories), len(batch))
        for i, tx in enumerate(batch, start=1):
            cat_n, confidence = parsed.get(i, (None, None))
            category = categories[cat_n - 1] if cat_n else None
            status = "none" if category is None else ("applied" if mode == "apply" else "pending")
            session.add(
                CategorySuggestion(
                    workspace_id=workspace_id,
                    transaction_id=tx.id,
                    category_id=category.id if category else None,
                    confidence=confidence,
                    status=status,
                    agent_id=agent_id,
                    decided_at=datetime.now(timezone.utc) if status == "applied" else None,
                )
            )
            result.read += 1
            if category is None:
                result.unanswered += 1
            elif mode == "apply":
                to_apply.setdefault(category.id, []).append(tx.id)
            else:
                result.suggested += 1
        await session.commit()

    for category_id, ids in to_apply.items():
        result.applied += await _set_category(session, workspace_id, ids, category_id)
    if result.suggested:
        await _notify(session, workspace_id)
    return result


async def _notify(session: AsyncSession, workspace_id: uuid.UUID) -> None:
    from app.services import notification_service

    await notification_service.category_suggestions_changed(session, workspace_id)


def _messages(categories: list[Category], txs: list[Transaction], guidance: str):
    from app.agents.providers.base import ChatMessage

    return [
        ChatMessage(role="system", content=_SYSTEM),
        ChatMessage(role="user", content=_prompt(categories, txs, guidance)),
    ]


async def _set_category(
    session: AsyncSession, workspace_id: uuid.UUID, ids: list[uuid.UUID], category_id: uuid.UUID
) -> int:
    """Set the category on the rows still without one.

    A person may have picked one while the model was answering: theirs wins.
    """
    from app.services.transaction_service import bulk_update_category

    still_open = list(
        (
            await session.execute(
                select(Transaction.id).where(
                    Transaction.id.in_(ids),
                    Transaction.workspace_id == workspace_id,
                    Transaction.category_id.is_(None),
                )
            )
        ).scalars()
    )
    if not still_open:
        return 0
    return await bulk_update_category(session, workspace_id, still_open, category_id)


# --- Suggestions, for people ---------------------------------------------

@dataclass
class PendingSuggestion:
    transaction_id: uuid.UUID
    description: str
    payee: Optional[str]
    date: Any
    amount: Any
    currency: str
    category_id: uuid.UUID
    category_name: str
    confidence: Optional[int]


async def pending_suggestions(
    session: AsyncSession, workspace_id: uuid.UUID, limit: int = 500
) -> list[PendingSuggestion]:
    """Suggestions waiting for a person, on rows still without a category.

    They are reviewed where everything else the software proposes is: the
    rules page's waiting list.
    """
    rows = (
        await session.execute(
            select(CategorySuggestion, Transaction, Category.name)
            .join(Transaction, Transaction.id == CategorySuggestion.transaction_id)
            .join(Category, Category.id == CategorySuggestion.category_id)
            .where(
                CategorySuggestion.workspace_id == workspace_id,
                CategorySuggestion.status == "pending",
                Transaction.category_id.is_(None),
            )
            .order_by(Transaction.date.desc(), Transaction.id)
            .limit(limit)
        )
    ).all()
    return [
        PendingSuggestion(
            transaction_id=tx.id,
            description=tx.description,
            payee=tx.payee,
            date=tx.date,
            amount=tx.amount,
            currency=tx.currency,
            category_id=s.category_id,
            category_name=name,
            confidence=s.confidence,
        )
        for s, tx, name in rows
    ]


@dataclass
class RuleHint:
    """A rule the person could create so the agent is no longer needed."""

    field: str  # payee_id, payee or description
    value: str
    label: str
    category_id: uuid.UUID
    category_name: str
    count: int


async def accept(
    session: AsyncSession, workspace_id: uuid.UUID, transaction_ids: list[uuid.UUID]
) -> tuple[int, list[RuleHint]]:
    """Set the suggested category on each of these transactions."""
    pending = (
        await session.execute(
            select(CategorySuggestion).where(
                CategorySuggestion.workspace_id == workspace_id,
                CategorySuggestion.transaction_id.in_(transaction_ids),
                CategorySuggestion.status == "pending",
                CategorySuggestion.category_id.is_not(None),
            )
        )
    ).scalars().all()
    by_category: dict[uuid.UUID, list[uuid.UUID]] = {}
    for s in pending:
        assert s.category_id is not None
        by_category.setdefault(s.category_id, []).append(s.transaction_id)
    accepted_ids = [s.transaction_id for s in pending]
    changed = 0
    for category_id, ids in by_category.items():
        changed += await _set_category(session, workspace_id, ids, category_id)
    if accepted_ids:
        await session.execute(
            update(CategorySuggestion)
            .where(
                CategorySuggestion.workspace_id == workspace_id,
                CategorySuggestion.transaction_id.in_(accepted_ids),
            )
            .values(status="accepted", decided_at=datetime.now(timezone.utc))
        )
        await session.commit()
        await _notify(session, workspace_id)
    return changed, await _rule_hints(session, workspace_id, accepted_ids)


async def reject(session: AsyncSession, workspace_id: uuid.UUID, transaction_ids: list[uuid.UUID]) -> int:
    result = await session.execute(
        update(CategorySuggestion)
        .where(
            CategorySuggestion.workspace_id == workspace_id,
            CategorySuggestion.transaction_id.in_(transaction_ids),
            CategorySuggestion.status == "pending",
        )
        .values(status="rejected", decided_at=datetime.now(timezone.utc))
    )
    await session.commit()
    await _notify(session, workspace_id)
    return int(getattr(result, "rowcount", 0) or 0)


def _rule_key(tx: Transaction) -> tuple[str, str, str]:
    """What a rule for this transaction would match: its payee, else its description."""
    if tx.payee_id is not None:
        return ("payee_id", str(tx.payee_id), tx.payee or "")
    if tx.payee and tx.payee.strip():
        return ("payee", tx.payee.strip(), tx.payee.strip())
    return ("description", tx.description, tx.description)


async def _rule_hints(
    session: AsyncSession, workspace_id: uuid.UUID, accepted_ids: list[uuid.UUID]
) -> list[RuleHint]:
    """Payees (or descriptions) accepted often enough for one category to deserve a rule."""
    if not accepted_ids:
        return []
    rows = (
        await session.execute(
            select(Transaction, CategorySuggestion.category_id)
            .join(CategorySuggestion, CategorySuggestion.transaction_id == Transaction.id)
            .where(
                CategorySuggestion.workspace_id == workspace_id,
                CategorySuggestion.status == "accepted",
            )
        )
    ).all()
    counts: dict[tuple[str, str, uuid.UUID], int] = {}
    labels: dict[tuple[str, str, uuid.UUID], str] = {}
    just_now: set[tuple[str, str, uuid.UUID]] = set()
    accepted = set(accepted_ids)
    for tx, category_id in rows:
        field_, value, label = _rule_key(tx)
        key = (field_, value if field_ == "payee_id" else value.strip().lower(), category_id)
        counts[key] = counts.get(key, 0) + 1
        labels.setdefault(key, label)
        if tx.id in accepted:
            just_now.add(key)
    wanted = [k for k in just_now if counts[k] >= RULE_HINT_AFTER]
    if not wanted:
        return []
    covered = await _payees_with_rules(session, workspace_id)
    names = {
        c.id: c.name
        for c in (
            await session.execute(select(Category).where(Category.id.in_({k[2] for k in wanted})))
        ).scalars()
    }
    hints = []
    for key in wanted:
        field_, value, category_id = key
        if field_ == "payee_id" and value in covered:
            continue
        if field_ == "payee_id":
            payee = await session.get(Payee, uuid.UUID(value))
            label = payee.name if payee else labels[key]
        else:
            label = labels[key]
        hints.append(
            RuleHint(
                field=field_,
                value=value if field_ == "payee_id" else labels[key],
                label=label,
                category_id=category_id,
                category_name=names.get(category_id, ""),
                count=counts[key],
            )
        )
    return hints


async def _payees_with_rules(session: AsyncSession, workspace_id: uuid.UUID) -> set[str]:
    """Payees a rule already matches on, so no rule is offered for them twice."""
    from app.services.rule_service import _flatten_conditions, _rule_item_value

    rules = (await session.execute(select(Rule).where(Rule.workspace_id == workspace_id))).scalars().all()
    out: set[str] = set()
    for rule in rules:
        for condition in _flatten_conditions(rule.conditions or []):
            if _rule_item_value(condition, "field") == "payee_id":
                out.add(str(_rule_item_value(condition, "value")).lower())
    return out


async def workspaces_with_agent(session: AsyncSession) -> list[uuid.UUID]:
    """Workspaces the background pass visits.

    Managed: every workspace in use, since the operator turned it on for the
    instance. Self-hosted: the ones that picked an agent.
    """
    if _managed():
        from app.models.workspace import Workspace

        return list(
            (
                await session.execute(
                    select(Workspace.id).where(Workspace.is_archived.is_(False), Workspace.status == "active")
                )
            ).scalars()
        )
    return list(
        (
            await session.execute(
                select(CategoryFallbackSettings.workspace_id).where(CategoryFallbackSettings.agent_id.is_not(None))
            )
        ).scalars()
    )
