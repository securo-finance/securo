"""The workspace's assistant on a managed instance (ADR 0064).

With `MANAGED_INSTANCE` on, people do not build agents or bring their own
LLM connection: each workspace has one assistant the app creates the first
time someone opens the chat. Its prompt and temperature live here, it runs
on the instance's own LLM settings (`AGENTS_DEFAULT_PROVIDER`,
`AGENTS_DEFAULT_MODEL`), and every tool the built-in server offers is
enabled on its first discovery, as for any new agent. Self-hosted instances
never reach this module.
"""

from __future__ import annotations

import uuid
from typing import Optional

from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.models.agent import Agent
from app.core.config import get_settings

MANAGED_NAME = "Assistant"

# Financial answers should be repeatable: the same question about the same
# data gets the same numbers and wording. 0.2 keeps the replies readable
# without the variation a higher value brings, and stays under the 0.4 a
# self-hosted agent starts with.
MANAGED_TEMPERATURE = 0.2

MANAGED_SYSTEM_PROMPT = (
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
    "- Be brief and plain. Answer in the language the person writes in.\n"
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
    reading the one row that won.
    """
    existing = await get_managed_assistant(session, workspace_id)
    if existing is not None:
        return existing

    values = {
        "id": uuid.uuid4(),
        "user_id": user_id,
        "workspace_id": workspace_id,
        "name": MANAGED_NAME,
        "system_prompt": MANAGED_SYSTEM_PROMPT,
        "icon": "sparkles",
        "color": "#6B7280",
        "temperature": MANAGED_TEMPERATURE,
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
