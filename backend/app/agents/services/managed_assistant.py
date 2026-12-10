"""The workspace's assistant on a managed instance (ADR 0064).

With `MANAGED_INSTANCE` on, people do not build agents or bring their own
LLM connection: each workspace has one assistant the app creates the first
time someone opens the chat. Its provider, model, temperature and prompt are
the operator's environment settings (`MANAGED_ASSISTANT_*` in
`app/core/config.py`), read on every run rather than copied into the row, so
a change reaches the assistants that already exist with no migration. Every
tool the built-in server offers is enabled on its first discovery, as for
any new agent. Self-hosted instances never reach this module.
"""

from __future__ import annotations

import logging
import os
import uuid
from collections.abc import Collection
from pathlib import Path
from typing import Optional

from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.models.agent import Agent
from app.core.config import get_settings
from app.services.document_ai_settings_service import document_ai_available
from app.services.module_service import ModuleId

logger = logging.getLogger(__name__)

MANAGED_NAME = "Assistant"

# Used when MANAGED_ASSISTANT_TEMPERATURE is unset: the same 0.4 a
# self-hosted agent starts with, the highest value the managed assistant is
# meant to run at. Financial answers should be repeatable, so an operator
# can only go lower in practice; the setting accepts 0 to 2 like any agent.
DEFAULT_MANAGED_TEMPERATURE = 0.4

# Used when neither MANAGED_ASSISTANT_PROMPT nor MANAGED_ASSISTANT_PROMPT_FILE
# is set. The language rule is not part of it: `language_instruction` is
# appended to whichever prompt runs, so an operator's prompt cannot drop it.
DEFAULT_MANAGED_PROMPT = (
    "You are the assistant of this workspace in a personal finance app. "
    "You help the people of this workspace understand and organize their "
    "money: balances, spending, income, budgets, goals, recurring bills, "
    "investments and their documents.\n"
    "\n"
    "- Answer from the workspace's data. Use the tools to read it every time "
    "a number matters; never guess an amount, a date or a balance.\n"
    "- Say which period, accounts and currency a number covers.\n"
    "- When the knowledge base has documents, use them for rules and facts "
    "that are not in the transactions, and say which document you used.\n"
    "- Changes to the data are proposals the person confirms. Prepare one "
    "only when asked.\n"
    "- Be brief and plain.\n"
    "- You give information, not regulated financial, tax or legal advice. "
    "When a question needs a professional, say so."
)


def managed_assistant_enabled() -> bool:
    return get_settings().managed_instance


def refuse_on_managed_instance() -> None:
    """Route dependency for the agent builder and the LLM connections.

    On a managed instance those are the app's to set, so creating, changing
    or deleting agents and every connection route answer 403.
    """
    if managed_assistant_enabled():
        raise HTTPException(status_code=403, detail="Not available on this instance")


def refuse_other_agents_on_managed_instance(agent: Agent) -> None:
    """On a managed instance only the workspace's assistant runs.

    Agents built before the instance switched to managed stay in the
    database; running one would use its own prompt, model and connection.
    """
    if managed_assistant_enabled() and not agent.is_managed:
        raise HTTPException(status_code=403, detail="Not available on this instance")


def managed_provider_name() -> str:
    return (
        get_settings().managed_assistant_provider.strip()
        or os.getenv("AGENTS_DEFAULT_PROVIDER", "ollama")
    )


def managed_model() -> str:
    return get_settings().managed_assistant_model.strip() or os.getenv("AGENTS_DEFAULT_MODEL", "")


def managed_temperature() -> float:
    value = get_settings().managed_assistant_temperature
    return DEFAULT_MANAGED_TEMPERATURE if value is None else value


def managed_prompt() -> str:
    """The operator's prompt when set, else the one in this module.

    A file that cannot be read falls back to the default prompt with a log
    line instead of leaving the assistant without one.
    """
    settings = get_settings()
    path = settings.managed_assistant_prompt_file.strip()
    if path:
        try:
            content = Path(path).read_text(encoding="utf-8").strip()
        except OSError:
            logger.exception("MANAGED_ASSISTANT_PROMPT_FILE could not be read; using the default prompt")
            return DEFAULT_MANAGED_PROMPT
        if content:
            return content
    return settings.managed_assistant_prompt.strip() or DEFAULT_MANAGED_PROMPT


# The app's locales by name: a model follows "Portuguese (Brazil)" more
# reliably than a bare code. A code not listed here is passed as it is.
_LANGUAGE_NAMES = {
    "cs": "Czech",
    "de": "German",
    "el": "Greek",
    "en": "English",
    "es": "Spanish",
    "fr": "French",
    "he": "Hebrew",
    "hi": "Hindi",
    "hu": "Hungarian",
    "it": "Italian",
    "ja": "Japanese",
    "nl": "Dutch",
    "pl": "Polish",
    "pt-BR": "Portuguese (Brazil)",
    "pt-PT": "Portuguese (Portugal)",
    "ru": "Russian",
    "sk": "Slovak",
    "uk": "Ukrainian",
    "zh-CN": "Chinese (Simplified)",
    "zh-HK": "Chinese (Traditional, Hong Kong)",
}

# Refusals are where a model most often falls back to English: the rules it
# refuses under are written in English, and so are the tools' errors.
_ALSO_REFUSALS = (
    " This includes when you decline or cannot do something (another "
    "person's data, creating or changing agents, anything outside this "
    "workspace) and when a tool returns an error: say it in that language "
    "in your own words, never by copying the English text."
)


def language_instruction(language: Optional[str]) -> str:
    """The reply-language rule appended to every managed prompt.

    The person's account language when they have one, else the language of
    the message they wrote. It covers refusals and tool errors by name.
    """
    code = (language or "").strip()
    if code:
        name = _LANGUAGE_NAMES.get(code)
        label = f"{name}, language code '{code}'" if name else f"language code '{code}'"
        return (
            f"Always reply in the language of the person's account ({label}), "
            "whatever language this prompt or the data is in." + _ALSO_REFUSALS
        )
    return (
        "Always reply in the language the person writes their message in, "
        "whatever language this prompt or the data is in." + _ALSO_REFUSALS
    )


def pdf_import_instruction(modules: Collection[str]) -> str:
    """What to say about a statement in PDF, which a managed instance does not
    read (ADR 0064). Appended like the language rule, so an operator's prompt
    cannot drop it.

    Offers only what the workspace's modules allow: the pages of a module left
    out of the account's list (ADR 0054) send the person home.
    """
    ways = []
    if ModuleId.ACCOUNTS.value in modules:
        ways.append("connecting their bank on the Accounts page")
    if ModuleId.IMPORT.value in modules:
        ways.append(
            "saving the statement from their bank as OFX or CSV and uploading it on the Import page"
        )
    rule = "Statements in PDF or as photos cannot be imported here yet. When someone has one, say so"
    if not ways:
        return rule + ". This workspace has no bank connection or file import either: offer neither."
    rule += f", and offer what works in this workspace: {', or '.join(ways)}."
    if ModuleId.IMPORT.value in modules:
        rule += (
            " For the steps, open the Import page with its guide (show_page with page 'import' and "
            "the 'guide' filter): a Brazilian workspace sees them for Nubank, Itaú, Bradesco, Banco "
            "do Brasil, Caixa, Inter and Santander, any other the general steps."
        )
    return rule


def managed_system_prompt(language: Optional[str], modules: Collection[str]) -> str:
    """`modules` are the workspace's own, from `resolve_modules`."""
    parts = [managed_prompt()]
    if not document_ai_available():
        parts.append(pdf_import_instruction(modules))
    parts.append(language_instruction(language))
    return "\n\n".join(parts)


async def get_managed_assistant(
    session: AsyncSession, workspace_id: uuid.UUID
) -> Optional[Agent]:
    return (
        await session.execute(
            select(Agent).where(Agent.workspace_id == workspace_id, Agent.is_managed.is_(True))
        )
    ).scalar_one_or_none()


async def ensure_managed_assistant(
    session: AsyncSession, workspace_id: uuid.UUID, user_id: uuid.UUID
) -> Agent:
    """The workspace's assistant, created on first use.

    Two first requests can race (the chat opening in two tabs). The insert
    skips on the partial unique index instead of failing, so both end up
    reading the one row that won. The row holds no prompt, provider or
    model: those are read from the settings on every run.
    """
    existing = await get_managed_assistant(session, workspace_id)
    if existing is not None:
        return existing

    values = {
        "id": uuid.uuid4(),
        "user_id": user_id,
        "workspace_id": workspace_id,
        "name": MANAGED_NAME,
        "system_prompt": "",
        "icon": "sparkles",
        "color": "#6B7280",
        "temperature": DEFAULT_MANAGED_TEMPERATURE,
        "max_history_messages": 20,
        "top_n": 6,
        "similarity_threshold": 0.25,
        "extra": {},
        "auto_context": True,
        "is_archived": False,
        "is_default": False,
        "tools_initialized": False,
        "is_managed": True,
    }
    insert = pg_insert if session.bind.dialect.name == "postgresql" else sqlite_insert
    stmt = insert(Agent).values(**values).on_conflict_do_nothing(
        index_elements=["workspace_id"],
        # The index's own predicate, word for word, so both databases match it.
        index_where=text("is_managed"),
    )
    await session.execute(stmt)
    await session.commit()
    agent = await get_managed_assistant(session, workspace_id)
    assert agent is not None  # the insert or the request that beat it wrote it
    return agent
