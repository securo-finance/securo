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
import unicodedata
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import and_, func, or_, select, update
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
# How many of the person's past decisions travel with each request, and how
# many similar transactions one correction offers to file along with it.
PAST_DECISIONS_LIMIT = 50
# One fewer than a decision takes, so the row itself fits with them.
SIMILAR_LIMIT = 499
# Decided rows read back to pick the past decisions from.
_PAST_DECISIONS_SCAN = 500


# Rows that are bookkeeping, not spending or income.
_NEVER_SENT_SOURCES = (MORTGAGE_PRINCIPAL_SOURCE, "opening_balance")

# Scripts whose combining marks are accents on the same letter ("São" is
# "Sao", "Σκλαβενίτης" is "ΣΚΛΑΒΕΝΙΤΗΣ"). Elsewhere a mark makes another
# letter (Japanese "ブ" is not "フ") or is part of it (Devanagari vowels).
_ACCENTED_SCRIPTS = ("LATIN ", "GREEK ")


def _is_word_char(char: str) -> bool:
    # Letters and the marks on them, in any alphabet; digits, punctuation
    # and symbols split words.
    return unicodedata.category(char)[0] in "LM"


def _fold_accents(text: str) -> str:
    kept: list[str] = []
    for char in unicodedata.normalize("NFKD", text):
        if unicodedata.combining(char) and kept and unicodedata.name(kept[-1], "").startswith(_ACCENTED_SCRIPTS):
            continue
        kept.append(char)
    return unicodedata.normalize("NFC", "".join(kept))


#: How the money moved, at the start of a line, before what it was for: a
#: Pix ("PIX ENVIADO - Cp :12345678-", "PIX RECEBIDO INTERNO - 0001 1234"),
#: a transfer ("Transferência enviada pelo Pix|"), a debit card purchase
#: ("COMPRA CARTAO - No estabelecimento"). Read on the folded, lowercase text.
_PAYMENT_LEAD = re.compile(
    r"^\s*(?:"
    r"pix\s+(?:enviado|recebido)(?:\s+interno)?(?:\s*-\s*cp\s*:)?[\s\d\-:]*"
    r"|transferencia\s+(?:enviada|recebida)(?:\s+pelo\s+pix)?\s*\|"
    r"|compra\s+(?:no\s+)?(?:cartao|debito)(?:\s*-\s*no\s+estabelecimento)?\b[\s\-]*"
    r")"
)


#: The leads that also say which way the money went. A rule offered from a
#: description reads only "contains", so past such a lead it would file a
#: Pix received from someone with the ones sent to them.
_DIRECTIONAL_LEAD = re.compile(r"^\s*(?:pix\s+(?:enviado|recebido)|transferencia\s+(?:enviada|recebida))\b")

#: The same lead, read on text in any case (a rule's text is uppercased).
_PAYMENT_LEAD_ANY_CASE = re.compile(_PAYMENT_LEAD.pattern, re.IGNORECASE)


def similarity_key(description: Optional[str]) -> str:
    """What two descriptions share when they name the same purchase.

    Case, digits and punctuation go, and so do Latin and Greek accents; then
    single letters, and the first four words that remain are kept: "UBER
    *TRIP 1234" and "Uber trip 5678" share "uber trip", while "PIX ENVIADO
    JOAO" and "PIX ENVIADO MARIA" do not. Letters of every alphabet count,
    so "Пятёрочка 1" and "Пятёрочка 5" share "пятёрочка". Empty when
    nothing is left to compare.
    """
    # Case goes first, so "ᾀ" and its uppercase "ἈΙ" both fold to "αι",
    # and again after, for letters the fold brings in ("𝐀" is "A").
    text = _fold_accents((description or "").casefold()).casefold()
    # The bank's lead says how the money moved, not what it was for: left in,
    # every Inter debit purchase would share "compra cartao no estabelecimento".
    text = _PAYMENT_LEAD.sub("", text, count=1)
    words = "".join(c if _is_word_char(c) else " " for c in text).split()
    return " ".join([w for w in words if len(w) > 1][:4])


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
    from app.services.transaction_service import is_user_cleared_sync_category

    base = _candidates_query(workspace_id)
    if created_before is not None:
        base = base.where(Transaction.created_at < created_before)
    plain_count = int(
        await session.scalar(
            base.with_only_columns(func.count(Transaction.id)).where(
                (Transaction.source != "sync") | Transaction.raw_data.is_(None)
            )
        )
        or 0
    )
    sync_rows = (
        await session.execute(
            base.where(Transaction.source == "sync", Transaction.raw_data.is_not(None))
        )
    ).scalars()
    sync_eligible = sum(1 for row in sync_rows if not is_user_cleared_sync_category(row))
    return plain_count + sync_eligible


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
                Transaction.transfer_pair_id.is_(None),
                Transaction.is_ignored.is_(False),
                Transaction.has_category_lines.is_(False),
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
                Transaction.transfer_pair_id.is_(None),
                Transaction.is_ignored.is_(False),
                Transaction.has_category_lines.is_(False),
            )
        )
        or 0
    )


@dataclass(frozen=True)
class PastDecision:
    """One thing the person decided about a suggestion, read back by the agent."""

    description: str
    payee: Optional[str]
    category_id: uuid.UUID
    rejected: bool = False
    corrected: bool = False
    type: Optional[str] = None
    """debit or credit: a decision on income never stands for an expense."""


async def past_decisions(
    session: AsyncSession, workspace_id: uuid.UUID, rows: list[Any], limit: int = PAST_DECISIONS_LIMIT
) -> list[PastDecision]:
    """The person's decisions most useful for this batch, newest first.

    Accepted and corrected suggestions say which category a description
    belongs to; a rejected one says which it does not. Decisions on a
    description like one in the batch come first, taken in turns so each
    transaction of the batch gets its own before any gets a second; then
    corrections (the agent was wrong there), then the rest. One per
    description and category.
    """
    decided = (
        await session.execute(
            select(
                Transaction.description,
                Transaction.payee,
                Transaction.type,
                CategorySuggestion.status,
                CategorySuggestion.category_id,
                CategorySuggestion.final_category_id,
            )
            .join(Transaction, Transaction.id == CategorySuggestion.transaction_id)
            .where(
                CategorySuggestion.workspace_id == workspace_id,
                CategorySuggestion.status.in_(("accepted", "corrected", "rejected")),
            )
            .order_by(CategorySuggestion.decided_at.desc().nulls_last())
            .limit(_PAST_DECISIONS_SCAN)
        )
    ).all()
    # Keyed with the direction: a Pix sent to someone and one received from
    # them share a description key, but not what they were for.
    wanted = {(similarity_key(r.description), r.type) for r in rows if similarity_key(r.description)}
    wanted_keys = {key for key, _ in wanted}
    seen: set[tuple[str, Optional[str], uuid.UUID, bool]] = set()
    # Decisions on one description kept so far: the newest of each comes
    # first, then the second of each, so a description with many decisions
    # never crowds out another transaction of the batch.
    per_key: dict[tuple[str, Optional[str]], int] = {}
    ranked: list[tuple[int, int, int, PastDecision]] = []
    for order, (description, payee, kind, status, suggested, final) in enumerate(decided):
        rejected = status == "rejected"
        # A rejection is about the agent's category; anything else about the
        # person's. A person's category deleted since teaches nothing, and the
        # agent's answer it replaced must not stand in for it.
        category_id = suggested if rejected else final
        if category_id is None:
            continue
        key = (similarity_key(description), kind)
        if key[0] in wanted_keys and key not in wanted:
            # Like a transaction of the batch but the other way round: what
            # a received Pix was for says nothing about a sent one.
            continue
        if (*key, category_id, rejected) in seen:
            continue
        seen.add((*key, category_id, rejected))
        corrected = status == "corrected"
        decision = PastDecision(description, payee, category_id, rejected, corrected, kind)
        if key[0] and key in wanted:
            turn = per_key.get(key, 0)
            per_key[key] = turn + 1
            ranked.append((0, turn, order, decision))
        else:
            ranked.append((1 if corrected or rejected else 2, 0, order, decision))
    ranked.sort(key=lambda r: (r[0], r[1], r[2]))
    return [d for _, _, _, d in ranked[:limit]]


# --- The model -----------------------------------------------------------

_SYSTEM = (
    "You categorize personal finance transactions. You get a numbered list of "
    "categories and a numbered list of transactions. For each transaction pick "
    "the one category that fits best, by its number, or null when none fits or "
    "you cannot tell. Never invent a category. A line often starts with how the "
    "money moved (a Pix, a transfer, a card or debit purchase, with codes and "
    "account numbers): that says nothing about what it was for, so judge by the "
    "merchant or person named after it. When it names only a person and nothing "
    "else tells what for, answer null. Answer with JSON only, no prose: "
    '{"results": [{"t": <transaction number>, "c": <category number or null>, '
    '"confidence": <0-100>}]}'
)


def _transaction_line(n: int, tx: Any) -> str:
    kind = "income" if tx.type == "credit" else "expense"
    parts = [f"{n}. {tx.description}"]
    if tx.payee and tx.payee.strip().lower() != (tx.description or "").strip().lower():
        parts.append(f"payee: {tx.payee}")
    parts.append(f"{kind} {tx.amount} {tx.currency}")
    parts.append(str(tx.date))
    return " | ".join(parts)


def _prompt(categories: list[Any], txs: list[Any], guidance: str, past: Optional[list[PastDecision]] = None) -> str:
    cats = "\n".join(f"{i}. {c.name}" for i, c in enumerate(categories, start=1))
    rows = "\n".join(_transaction_line(i, t) for i, t in enumerate(txs, start=1))
    extra = f"\n\nThe person's own guidance:\n{guidance.strip()}" if guidance and guidance.strip() else ""
    history = ""
    if past:
        number = {c.id: i for i, c in enumerate(categories, start=1)}
        lines = []
        for d in past:
            label = f'"{d.description}"'
            if d.payee and d.payee.strip().lower() != (d.description or "").strip().lower():
                label += f" (payee: {d.payee})"
            if d.type in ("debit", "credit"):
                label += " (income)" if d.type == "credit" else " (expense)"
            n = number.get(d.category_id)
            if n is None:
                continue
            verb = "is not" if d.rejected else "is"
            lines.append(f"- {label} {verb} {n}. {categories[n - 1].name}")
        if lines:
            history = (
                "\n\nHow the person filed transactions before. Follow it for the same or a "
                "similar description; it wins over your own guess:\n" + "\n".join(lines)
            )
    return f"Categories:\n{cats}\n\nTransactions:\n{rows}{extra}{history}"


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
    # Held active before anything is written, so a suspended workspace takes
    # not even its settings row (ADR 0052).
    if not await _held(session, workspace_id):
        await session.rollback()
        return None, None
    row = await get_settings_row(session, workspace_id)
    if row is None:
        row = CategoryFallbackSettings(workspace_id=workspace_id, enabled_at=datetime.now(timezone.utc), mode=mode)
        session.add(row)
        await session.commit()
    elif row.mode != mode or row.enabled_at is None:
        # A row left by the self-hosted settings may have no cutoff: start one
        # now, so the history before this never goes out.
        row.mode = mode
        if row.enabled_at is None:
            row.enabled_at = datetime.now(timezone.utc)
        await session.commit()
    else:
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


@dataclass(frozen=True)
class _Row:
    """What the model reads of one transaction, kept apart from the ORM row.

    A rollback in the middle of a run (a usage record that failed) expires
    loaded rows; plain values survive it.
    """

    id: uuid.UUID
    description: str
    payee: Optional[str]
    type: str
    amount: Any
    currency: str
    date: Any


@dataclass(frozen=True)
class _Cat:
    id: uuid.UUID
    name: str


async def _refusal(
    session: AsyncSession, workspace_id: uuid.UUID, answerer: _Answerer, mode: Optional[str] = None
) -> Optional[str]:
    """Why this run must not send or write anything more, checked before each step.

    The fallback turned off or pointed at another agent, the rules module
    removed, the workspace suspended, or the person it acts for no longer
    able to write: whatever changed while the model was answering stops it.
    """
    from app.models.workspace import Workspace
    from app.services.module_service import ModuleId, resolve_modules
    from app.services.workspace_status_service import is_suspended

    if not available():
        return "off"
    if await is_suspended(session, workspace_id):
        return "the workspace is suspended"
    workspace = await session.get(Workspace, workspace_id, populate_existing=True)
    if workspace is None or ModuleId.RULES.value not in resolve_modules(workspace):
        return "the rules module is off"
    if _managed():
        if mode is not None and get_settings().managed_category_fallback != mode:
            return "the mode was changed"
    else:
        current = (
            await session.execute(
                select(CategoryFallbackSettings.agent_id, CategoryFallbackSettings.mode).where(
                    CategoryFallbackSettings.workspace_id == workspace_id
                )
            )
        ).first()
        if current is None or current.agent_id is None or current.agent_id != answerer.agent_id:
            return "the agent was changed or removed"
        if mode is not None and current.mode != mode:
            return "the mode was changed"
    return await _creator_refusal(session, workspace_id, answerer.user_id)


async def _held(session: AsyncSession, workspace_id: uuid.UUID) -> bool:
    """Whether the workspace is active, held so until this transaction commits (ADR 0052)."""
    from app.services.workspace_status_service import hold_active

    return workspace_id in await hold_active(session, [workspace_id])


async def run(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    *,
    backfill: bool = False,
    heartbeat: Optional[Any] = None,
) -> RunResult:
    """Read what the rules left uncategorized and write the agent's answers.

    The background pass (`backfill=False`) only reads transactions created
    since the agent was picked. "Categorize older ones" (`backfill=True`)
    reads any. `heartbeat`, awaited before each request to the model, lets
    the caller keep its lock for as long as the run lasts.
    """
    if not available():
        return RunResult(status="off")
    answerer: Optional[_Answerer]
    if _managed():
        settings, answerer = await _managed_setup(session, workspace_id)
        if settings is None:
            return RunResult(status="cannot_run", error="the workspace is suspended")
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
    refusal = await _refusal(session, workspace_id, answerer)
    if refusal:
        return RunResult(status="cannot_run", error=refusal)

    from app.services.transaction_service import is_user_cleared_sync_category

    q = _candidates_query(workspace_id)
    if not backfill and settings.enabled_at is not None:
        q = q.where(Transaction.created_at >= settings.enabled_at)
    # Exclude explicitly user-cleared synced rows before applying RUN_LIMIT so
    # older eligible transactions are never starved behind cleared rows.
    rows: list[_Row] = []
    seen: set[uuid.UUID] = set()
    # Each page starts after the last row read, not at an offset: a row added or
    # filed between two pages would make an offset repeat one or skip another.
    after = None
    while len(rows) < RUN_LIMIT:
        page = list(
            (
                await session.execute(
                    (q if after is None else q.where(after))
                    .order_by(
                        # A total order: newest date first, then in the order
                        # the rows were added, with the id breaking ties.
                        Transaction.date.desc(),
                        Transaction.created_at,
                        Transaction.id,
                    )
                    .limit(RUN_LIMIT)
                    # The cursor is built from the last row's columns: read them as
                    # they are now, not as an earlier page left them in the session.
                    .execution_options(populate_existing=True)
                )
            ).scalars()
        )
        if not page:
            break
        last = page[-1]
        after = or_(
            Transaction.date < last.date,
            and_(Transaction.date == last.date, Transaction.created_at > last.created_at),
            and_(
                Transaction.date == last.date,
                Transaction.created_at == last.created_at,
                Transaction.id > last.id,
            ),
        )
        for t in page:
            # A row whose date moved back between two pages comes again: read it once.
            if t.id in seen or is_user_cleared_sync_category(t):
                continue
            seen.add(t.id)
            rows.append(_Row(t.id, t.description, t.payee, t.type, t.amount, t.currency, t.date))
            if len(rows) >= RUN_LIMIT:
                break
        if len(page) < RUN_LIMIT:
            break
    categories = [_Cat(c.id, c.name) for c in await _assignable_categories(session, workspace_id)]
    mode = settings.mode
    settings.last_run_at = datetime.now(timezone.utc)
    if not await _held(session, workspace_id):
        await session.rollback()
        return RunResult(status="cannot_run", error="the workspace is suspended")
    await session.commit()
    if not rows or not categories:
        return RunResult(status="done")

    from app.agents.runtime.executor import _provider_and_model_for
    from app.agents.services.usage_service import record_usage

    if answerer.agent is not None:
        provider, model = await _provider_and_model_for(session, answerer.agent)
    else:
        provider, model = _managed_provider()
    result = RunResult(status="done")

    for start in range(0, len(rows), BATCH_SIZE):
        if start:
            refusal = await _refusal(session, workspace_id, answerer, mode)
            if refusal:
                result.status, result.error = "stopped", refusal
                break
        # Rows that changed since they were read (categorized, paired as a
        # transfer, ignored, split) never go out.
        batch = await _still_candidates(session, workspace_id, rows[start : start + BATCH_SIZE])
        if not batch:
            continue
        if heartbeat is not None and not await heartbeat():
            result.status, result.error = "stopped", "another run took over"
            break
        # What the person accepted, corrected and rejected before: the agent
        # learns from it without a rule.
        past = await past_decisions(session, workspace_id, batch)
        try:
            started = datetime.now(timezone.utc)
            answer = await provider.chat(
                _messages(categories, batch, answerer.guidance, past), model=model, temperature=0.0
            )
            latency = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)
        except Exception as exc:  # the provider's error, kept short for the person
            logger.warning("category fallback: model call failed for workspace %s: %s", workspace_id, exc)
            result.status = "failed"
            result.error = str(exc)[:300]
            break
        try:
            await record_usage(
                session,
                user_id=answerer.user_id,
                agent_id=answerer.agent_id,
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
        # Whatever changed while the model was answering decides what is kept.
        refusal = await _refusal(session, workspace_id, answerer, mode)
        if refusal:
            await session.rollback()
            result.status, result.error = "stopped", refusal
            break
        parsed = parse_answer(answer.content, len(categories), len(batch))
        # A row the person cleared or filed while the model answered keeps their choice.
        still_open = {r.id for r in await _still_candidates(session, workspace_id, batch)}
        to_apply: dict[uuid.UUID, list[tuple[uuid.UUID, Optional[int]]]] = {}
        to_suggest: list[tuple[uuid.UUID, Optional[uuid.UUID], Optional[int]]] = []
        for i, row in enumerate(batch, start=1):
            cat_n, confidence = parsed.get(i, (None, None))
            category = categories[cat_n - 1] if cat_n else None
            result.read += 1
            if row.id not in still_open:
                continue
            if category is not None and mode == "apply":
                # Written by `_apply`, with the category, or not at all.
                to_apply.setdefault(category.id, []).append((row.id, confidence))
                continue
            to_suggest.append((row.id, category.id if category else None, confidence))
        written = await _write_suggestions(session, workspace_id, to_suggest, answerer.agent_id)
        if written is None:
            result.status, result.error = "stopped", "the workspace is suspended"
            break
        result.suggested += written["pending"]
        result.unanswered += written["none"]
        for category_id, answers in to_apply.items():
            result.applied += await _apply(session, workspace_id, answers, category_id, answerer.agent_id)

    if result.suggested:
        await _notify(session, workspace_id)
    return result


async def _decided_meanwhile(
    session: AsyncSession, workspace_id: uuid.UUID, transaction_ids: list[uuid.UUID]
) -> set[uuid.UUID]:
    """Rows of a batch that got a record while the model was answering.

    A person may file one (with similar ones) during the call; their record
    stays, and the model's answer for that row is dropped.
    """
    if not transaction_ids:
        return set()
    return set(
        (
            await session.execute(
                select(CategorySuggestion.transaction_id).where(
                    CategorySuggestion.workspace_id == workspace_id,
                    CategorySuggestion.transaction_id.in_(transaction_ids),
                )
            )
        ).scalars()
    )


async def _write_suggestions(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    answers: list[tuple[uuid.UUID, Optional[uuid.UUID], Optional[int]]],
    agent_id: Optional[uuid.UUID],
) -> Optional[dict[str, int]]:
    """Record the model's answers for one batch, skipping rows decided meanwhile.

    A record written between the check and the commit makes the commit fail
    on the one-per-transaction key: the batch is then checked and written
    once more, so the other answers are kept. None when the workspace was
    suspended and nothing was written.
    """
    from sqlalchemy.exc import IntegrityError

    for attempt in range(2):
        taken = await _decided_meanwhile(session, workspace_id, [a[0] for a in answers])
        counts = {"pending": 0, "none": 0}
        for transaction_id, category_id, confidence in answers:
            if transaction_id in taken:
                continue
            status = "none" if category_id is None else "pending"
            counts[status] += 1
            session.add(
                CategorySuggestion(
                    workspace_id=workspace_id,
                    transaction_id=transaction_id,
                    category_id=category_id,
                    confidence=confidence,
                    status=status,
                    agent_id=agent_id,
                )
            )
        if not await _held(session, workspace_id):
            await session.rollback()
            return None
        try:
            await session.commit()
            return counts
        except IntegrityError:
            await session.rollback()
            if attempt:
                raise
    return {"pending": 0, "none": 0}


async def _notify(session: AsyncSession, workspace_id: uuid.UUID) -> None:
    from app.services import notification_service

    await notification_service.category_suggestions_changed(session, workspace_id)


def _messages(categories: list[_Cat], rows: list[_Row], guidance: str, past: Optional[list[PastDecision]] = None):
    from app.agents.providers.base import ChatMessage

    return [
        ChatMessage(role="system", content=_SYSTEM),
        ChatMessage(role="user", content=_prompt(categories, rows, guidance, past)),
    ]


async def _still_candidates(session: AsyncSession, workspace_id: uuid.UUID, rows: list[_Row]) -> list[_Row]:
    """The rows of this batch the agent may still read, in their order."""
    from app.services.transaction_service import is_user_cleared_sync_category

    candidates = (
        await session.execute(
            _candidates_query(workspace_id)
            .where(Transaction.id.in_([r.id for r in rows]))
            # Fresh `raw_data`: the clear marker may have changed since the page was read.
            .execution_options(populate_existing=True)
        )
    ).scalars()
    ids = {row.id for row in candidates if not is_user_cleared_sync_category(row)}
    return [r for r in rows if r.id in ids]


async def _apply(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    answers: list[tuple[uuid.UUID, Optional[int]]],
    category_id: uuid.UUID,
    agent_id: Optional[uuid.UUID],
) -> int:
    """Set the agent's category, in apply mode, with its record, in one commit.

    Only rows still open for it are written, and only those get an `applied`
    record. If nothing can be written (the category deleted meanwhile, the
    workspace suspended), nothing is kept and a later run reads them again.
    """
    from app.services.transaction_service import bulk_update_category

    taken = await _decided_meanwhile(session, workspace_id, [transaction_id for transaction_id, _ in answers])
    answers = [a for a in answers if a[0] not in taken]
    ids = [transaction_id for transaction_id, _ in answers]
    if not ids:
        return 0
    try:
        await bulk_update_category(
            session,
            workspace_id,
            ids,
            category_id,
            only_uncategorized=True,
            commit=False,
            origin="automatic",
        )
        written = set(
            (
                await session.execute(
                    select(Transaction.id).where(Transaction.id.in_(ids), Transaction.category_id == category_id)
                )
            ).scalars()
        )
        now = datetime.now(timezone.utc)
        for transaction_id, confidence in answers:
            if transaction_id in written:
                session.add(
                    CategorySuggestion(
                        workspace_id=workspace_id,
                        transaction_id=transaction_id,
                        category_id=category_id,
                        final_category_id=category_id,
                        confidence=confidence,
                        status="applied",
                        agent_id=agent_id,
                        decided_at=now,
                    )
                )
        if not await _held(session, workspace_id):
            await session.rollback()
            return 0
        await session.commit()
        return len(written)
    except Exception:
        await session.rollback()
        logger.warning("category fallback: could not apply a category in workspace %s", workspace_id)
        return 0


# --- Suggestions, for people ---------------------------------------------

@dataclass
class PendingSuggestion:
    transaction_id: uuid.UUID
    description: str
    payee: Optional[str]
    date: Any
    amount: Any
    # "debit" or "credit": the amount is always the magnitude.
    type: str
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
                Transaction.transfer_pair_id.is_(None),
                Transaction.is_ignored.is_(False),
                Transaction.has_category_lines.is_(False),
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
            type=tx.type,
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


def _still_open():
    """A transaction a suggestion can still be decided for.

    Still without a category, and still the kind of row the agent reads: a
    row paired as a transfer, ignored or split since drops out of the list.
    """
    return select(Transaction.id).where(
        Transaction.category_id.is_(None),
        Transaction.transfer_pair_id.is_(None),
        Transaction.is_ignored.is_(False),
        Transaction.has_category_lines.is_(False),
    )


async def accept(
    session: AsyncSession, workspace_id: uuid.UUID, transaction_ids: list[uuid.UUID]
) -> tuple[int, list[RuleHint]]:
    """Set the suggested category on each of these transactions, all or nothing.

    Each suggestion is claimed by the same update that marks it accepted, so
    a Reject that lands at the same moment either wins or finds nothing; the
    claims and the category writes commit together.
    """
    from app.services.transaction_service import bulk_update_category

    claimed = (
        await session.execute(
            update(CategorySuggestion)
            .where(
                CategorySuggestion.workspace_id == workspace_id,
                CategorySuggestion.transaction_id.in_(transaction_ids),
                CategorySuggestion.status == "pending",
                CategorySuggestion.category_id.is_not(None),
                CategorySuggestion.transaction_id.in_(_still_open().where(Transaction.workspace_id == workspace_id)),
            )
            .values(
                status="accepted",
                final_category_id=CategorySuggestion.category_id,
                decided_at=datetime.now(timezone.utc),
            )
            .returning(CategorySuggestion.transaction_id, CategorySuggestion.category_id)
            .execution_options(synchronize_session=False)
        )
    ).all()
    by_category: dict[uuid.UUID, list[uuid.UUID]] = {}
    for transaction_id, category_id in claimed:
        by_category.setdefault(category_id, []).append(transaction_id)
    accepted_ids: list[uuid.UUID] = []
    try:
        for category_id, ids in by_category.items():
            await bulk_update_category(
                session,
                workspace_id,
                ids,
                category_id,
                only_uncategorized=True,
                commit=False,
                origin="user",
            )
            accepted_ids += list(
                (
                    await session.execute(
                        select(Transaction.id).where(Transaction.id.in_(ids), Transaction.category_id == category_id)
                    )
                ).scalars()
            )
        # A row that changed between the claim and the write keeps its
        # suggestion undecided; it is not counted, and teaches no rule.
        skipped = [transaction_id for transaction_id, _ in claimed if transaction_id not in set(accepted_ids)]
        if skipped:
            await session.execute(
                update(CategorySuggestion)
                .where(
                    CategorySuggestion.workspace_id == workspace_id,
                    CategorySuggestion.transaction_id.in_(skipped),
                )
                .values(status="pending", final_category_id=None, decided_at=None)
                .execution_options(synchronize_session=False)
            )
        if not await _held(session, workspace_id):
            raise ValueError("This workspace is suspended")
    except Exception:
        await session.rollback()
        raise
    await session.commit()
    changed = len(accepted_ids)
    if accepted_ids:
        await _notify(session, workspace_id)
    return changed, await _rule_hints(session, workspace_id, accepted_ids)


async def decide(
    session: AsyncSession, workspace_id: uuid.UUID, decisions: list[tuple[uuid.UUID, uuid.UUID]]
) -> tuple[int, list[RuleHint]]:
    """File each transaction under the category the person chose, all or nothing.

    The person may keep the agent's category (accepted), pick another one
    (corrected), or file a similar transaction along with it, read by the
    agent or not (corrected too, with no suggestion of the agent's). Only
    rows still uncategorized are written, so a category set meanwhile wins;
    each written row keeps the person's choice in `final_category_id`, which
    the agent reads back on its next run.
    """
    from app.services.transaction_service import bulk_update_category

    chosen: dict[uuid.UUID, uuid.UUID] = {}
    for transaction_id, category_id in decisions:
        chosen[transaction_id] = category_id
    if not chosen:
        return 0, []
    by_category: dict[uuid.UUID, list[uuid.UUID]] = {}
    for transaction_id, category_id in chosen.items():
        by_category.setdefault(category_id, []).append(transaction_id)
    written: list[uuid.UUID] = []
    now = datetime.now(timezone.utc)
    try:
        for category_id, ids in by_category.items():
            # The rows this call may write, locked until it commits: one
            # filed meanwhile, even under the same category, is not counted
            # and keeps its record as it is. FOR NO KEY UPDATE, not FOR
            # UPDATE: the model's record for one of these rows checks its
            # foreign key with a key-share lock, which this must not block,
            # or that insert and this filing's would wait on each other.
            eligible = list(
                (
                    await session.execute(
                        select(Transaction.id)
                        .where(
                            Transaction.id.in_(ids),
                            Transaction.workspace_id == workspace_id,
                            Transaction.category_id.is_(None),
                            Transaction.transfer_pair_id.is_(None),
                            Transaction.is_ignored.is_(False),
                            Transaction.has_category_lines.is_(False),
                            Transaction.source != MORTGAGE_PRINCIPAL_SOURCE,
                        )
                        .with_for_update(key_share=True)
                    )
                ).scalars()
            )
            if not eligible:
                continue
            await bulk_update_category(
                session, workspace_id, eligible, category_id, only_uncategorized=True, commit=False
            )
            done = list(
                (
                    await session.execute(
                        select(Transaction.id).where(
                            Transaction.id.in_(eligible),
                            Transaction.category_id == category_id,
                        )
                    )
                ).scalars()
            )
            # Read after the rows are locked, so an answer the model recorded
            # meanwhile is the one updated, not inserted again.
            existing = await _suggestions_for(session, workspace_id, done)
            for transaction_id in done:
                await _record_decision(
                    session, workspace_id, transaction_id, category_id, now, existing.get(transaction_id)
                )
            written += done
        if not await _held(session, workspace_id):
            raise ValueError("This workspace is suspended")
    except Exception:
        await session.rollback()
        raise
    await session.commit()
    if written:
        await _notify(session, workspace_id)
    return len(written), await _rule_hints(session, workspace_id, written)


async def _suggestions_for(
    session: AsyncSession, workspace_id: uuid.UUID, transaction_ids: list[uuid.UUID]
) -> dict[uuid.UUID, CategorySuggestion]:
    if not transaction_ids:
        return {}
    return {
        s.transaction_id: s
        for s in (
            await session.execute(
                select(CategorySuggestion).where(
                    CategorySuggestion.workspace_id == workspace_id,
                    CategorySuggestion.transaction_id.in_(transaction_ids),
                )
            )
        ).scalars()
    }


async def _record_decision(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    transaction_id: uuid.UUID,
    category_id: uuid.UUID,
    now: datetime,
    suggestion: Optional[CategorySuggestion],
) -> None:
    """Keep the person's category on the transaction's record, making one if needed.

    A row the agent never read gets a record of its own. If the agent's
    answer lands between the read and this write, the insert meets it on the
    one-per-transaction key: that record is updated instead, keeping the
    agent's category next to the person's, and the rest of the filing stands.
    """
    from sqlalchemy.exc import IntegrityError

    if suggestion is None:
        try:
            async with session.begin_nested():
                session.add(
                    CategorySuggestion(
                        workspace_id=workspace_id,
                        transaction_id=transaction_id,
                        category_id=None,
                        final_category_id=category_id,
                        status="corrected",
                        decided_at=now,
                    )
                )
            return
        except IntegrityError:
            suggestion = (await _suggestions_for(session, workspace_id, [transaction_id])).get(transaction_id)
            if suggestion is None:
                raise
    suggestion.status = "accepted" if suggestion.category_id == category_id else "corrected"
    suggestion.final_category_id = category_id
    suggestion.decided_at = now


@dataclass
class SimilarTransaction:
    transaction_id: uuid.UUID
    description: str
    payee: Optional[str]
    date: Any
    amount: Any
    # "debit" or "credit": the amount is always the magnitude.
    type: str
    currency: str
    # The agent's suggestion for it, when one waits.
    suggested_category_id: Optional[uuid.UUID]


async def similar(
    session: AsyncSession, workspace_id: uuid.UUID, transaction_id: uuid.UUID, limit: int = SIMILAR_LIMIT
) -> tuple[list[SimilarTransaction], int]:
    """Uncategorized transactions with a description like this one's, and how many there are.

    Offered when a person files one, so the same purchase is filed once for
    all its occurrences: whether the agent read them or not. Rows a person
    could not file here (split, transfer legs, ignored, bookkeeping) are out.
    Every uncategorized row is compared; the newest `limit` come back, with
    the total, so a caller files the rest by asking again once those are
    filed (the row itself may already have its category).
    """
    tx = (
        await session.execute(
            select(Transaction).where(Transaction.id == transaction_id, Transaction.workspace_id == workspace_id)
        )
    ).scalar_one_or_none()
    if tx is None:
        raise LookupError("Transaction not found")
    key = similarity_key(tx.description)
    if not key:
        return [], 0
    candidates = (
        await session.execute(
            select(Transaction.id, Transaction.description)
            .where(
                Transaction.workspace_id == workspace_id,
                Transaction.id != transaction_id,
                # A Pix sent to someone and one received from them share a
                # key; filing them together would put income in an expense.
                Transaction.type == tx.type,
                Transaction.category_id.is_(None),
                Transaction.has_category_lines.is_(False),
                Transaction.transfer_pair_id.is_(None),
                Transaction.is_ignored.is_(False),
                Transaction.source.not_in(_NEVER_SENT_SOURCES),
            )
            .order_by(Transaction.date.desc(), Transaction.id)
        )
    ).all()
    matched = [c.id for c in candidates if similarity_key(c.description) == key]
    if not matched:
        return [], 0
    order = {transaction_id: n for n, transaction_id in enumerate(matched[:limit])}
    matches = sorted(
        (
            await session.execute(
                select(
                    Transaction.id,
                    Transaction.description,
                    Transaction.payee,
                    Transaction.date,
                    Transaction.amount,
                    Transaction.type,
                    Transaction.currency,
                ).where(Transaction.id.in_(list(order)))
            )
        ).all(),
        key=lambda m: order[m.id],
    )
    suggested = {
        transaction_id: category_id
        for transaction_id, category_id in (
            await session.execute(
                select(CategorySuggestion.transaction_id, CategorySuggestion.category_id).where(
                    CategorySuggestion.workspace_id == workspace_id,
                    CategorySuggestion.status == "pending",
                    CategorySuggestion.transaction_id.in_([m.id for m in matches]),
                )
            )
        ).all()
    }
    return [
        SimilarTransaction(
            transaction_id=m.id,
            description=m.description,
            payee=m.payee,
            date=m.date,
            amount=m.amount,
            type=m.type,
            currency=m.currency,
            suggested_category_id=suggested.get(m.id),
        )
        for m in matches
    ], len(matched)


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
    """What a rule for this transaction would match: its payee, else its description.

    Descriptions are grouped by `similarity_key`, so "PADARIA 12/03" and
    "Padaria 15/04" count as one place.
    """
    if tx.payee_id is not None:
        return ("payee_id", str(tx.payee_id), tx.payee or "")
    if tx.payee and tx.payee.strip():
        return ("payee", tx.payee.strip(), tx.payee.strip())
    return ("description", similarity_key(tx.description) or tx.description, tx.description)


def _shared_start(descriptions: list[str]) -> str:
    """The start every description shares, as a "contains" rule reads it.

    Rules compare without case or accents, so neither matters here; the
    digits and punctuation at the end of the shared part (a date, a card
    number) are dropped. Only Latin and Greek accents are folded, as in
    `similarity_key`, so the rule shows "Сільпо" as it was written. The
    text is uppercased before the accents go, in the rule engine's order:
    "ᾀ" is "ΑΙ" there, not "Α".
    """
    # The bank's lead goes first: a rule on "PIX ENVIADO - CP" alone would
    # file every Pix sent, whoever it went to.
    texts = [
        _PAYMENT_LEAD_ANY_CASE.sub("", _fold_accents((d or "").upper()), count=1).strip() for d in descriptions
    ]
    if not texts:
        return ""
    start = texts[0]
    for text in texts[1:]:
        n = 0
        while n < min(len(start), len(text)) and start[n] == text[n]:
            n += 1
        start = start[:n]
    while start and not _is_word_char(start[-1]):
        start = start[:-1]
    return start.strip()


def _rule_would_drop_marks(value: str) -> bool:
    """Whether the rule engine would read `value` with marks taken off that
    told it apart here.

    Rules drop every combining mark, so a rule on "ブック" would also file
    "フック", which `similarity_key` keeps apart. Such a description gets no
    rule offer rather than one that files more than the person decided.
    """
    return any(unicodedata.combining(c) for c in unicodedata.normalize("NFKD", value))


async def _rule_hints(
    session: AsyncSession, workspace_id: uuid.UUID, accepted_ids: list[uuid.UUID]
) -> list[RuleHint]:
    """Payees (or descriptions) accepted often enough for one category to deserve a rule."""
    if not accepted_ids:
        return []
    rows = (
        await session.execute(
            select(Transaction, CategorySuggestion.final_category_id)
            .join(CategorySuggestion, CategorySuggestion.transaction_id == Transaction.id)
            .where(
                CategorySuggestion.workspace_id == workspace_id,
                CategorySuggestion.status.in_(("accepted", "corrected")),
                CategorySuggestion.final_category_id.is_not(None),
            )
        )
    ).all()
    counts: dict[tuple[str, str, uuid.UUID], int] = {}
    labels: dict[tuple[str, str, uuid.UUID], str] = {}
    descriptions: dict[tuple[str, str, uuid.UUID], list[str]] = {}
    just_now: set[tuple[str, str, uuid.UUID]] = set()
    accepted = set(accepted_ids)
    for tx, category_id in rows:
        field_, value, label = _rule_key(tx)
        key = (field_, value if field_ == "payee_id" else value.strip().lower(), category_id)
        counts[key] = counts.get(key, 0) + 1
        labels.setdefault(key, label)
        descriptions.setdefault(key, []).append(tx.description)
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
            rule_value = value
        elif field_ == "description":
            # What every one of them contains, so the rule matches them all.
            # Descriptions that share no start ("123 PADARIA", "456 PADARIA")
            # get no offer: a rule on one of them would miss the others.
            if any(
                _DIRECTIONAL_LEAD.match(_fold_accents((d or "").casefold())) for d in descriptions[key]
            ):
                continue
            rule_value = _shared_start(descriptions[key])
            if len(rule_value) < 3 or _rule_would_drop_marks(rule_value):
                continue
            label = rule_value
        else:
            label = rule_value = labels[key]
        hints.append(
            RuleHint(
                field=field_,
                value=rule_value,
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
