"""The assistant's first look at a person's own numbers (ADR 0078)."""

import json
import uuid
from unittest.mock import patch

import pytest
from sqlalchemy import select

from app.agents.models import Agent, Message
from app.agents.providers.base import ChatResponse, LLMProvider, Usage
from app.agents.services import conversation_service, first_look_service
from app.models.asset import Asset


class _Scripted(LLMProvider):
    name = "openai"

    def __init__(self, reply: str = "", fail: bool = False):
        self.reply = reply
        self.fail = fail
        self.prompts: list = []

    async def chat_stream(self, messages, *, model, tools=None, temperature=0.4, max_tokens=None):
        yield  # pragma: no cover

    async def chat(self, messages, *, model, tools=None, temperature=0.4, max_tokens=None):
        self.prompts.append(messages)
        if self.fail:
            raise RuntimeError("model down")
        return ChatResponse(content=self.reply, usage=Usage(2, 4))

    async def embed(self, texts, *, model):
        return []


def _with(provider):
    return patch("app.agents.runtime.executor._provider_and_model_for", return_value=(provider, "gpt-4o-mini"))


async def _chat(session, test_user, test_workspace, *, keep: bool = True, language: str = "en"):
    """The first-run chat, as the greeting leaves it."""
    test_user.preferences = {**(test_user.preferences or {}), "language": language}
    agent = Agent(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="A",
                  provider="openai", model="gpt-4o-mini", is_default=True)
    session.add(agent)
    await session.flush()
    conversation = await conversation_service.create_conversation(
        session, workspace_id=test_workspace.id, user_id=test_user.id, agent_id=agent.id, title="Getting started"
    )
    await conversation_service.append_message(
        session, conversation_id=conversation.id, role="assistant", content="Whenever you need me..."
    )
    record = {"audience": "personal", "intents": ["spending"]}
    if keep:
        record[first_look_service.CONVERSATION_KEY] = str(conversation.id)
    test_workspace.onboarding = record
    await session.commit()
    return agent, conversation


async def _messages(session, conversation_id):
    return (
        await session.execute(
            select(Message).where(Message.conversation_id == conversation_id).order_by(Message.ordinal)
        )
    ).scalars().all()


@pytest.mark.asyncio
async def test_the_greeting_keeps_the_chat_it_opened(client, session, test_user, test_workspace, auth_headers):
    agent = Agent(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="A",
                  provider="openai", model="gpt-4o-mini", is_default=True)
    session.add(agent)
    test_workspace.onboarding = {"audience": "personal", "intents": ["spending"]}
    await session.commit()

    r = await client.post("/api/agents/onboarding/greeting", headers=auth_headers, json={"sign_off": "Bye"})

    assert r.status_code == 200, r.text
    await session.refresh(test_workspace)
    assert test_workspace.onboarding[first_look_service.CONVERSATION_KEY] == r.json()["conversation_id"]
    # The answers are still there.
    assert test_workspace.onboarding["intents"] == ["spending"]


@pytest.mark.asyncio
async def test_comes_back_once_with_what_came_in(session, test_user, test_workspace, test_transactions):
    agent, conversation = await _chat(session, test_user, test_workspace)
    provider = _Scripted("Five transactions came in. Do you have investments, a home or a car?")

    with _with(provider):
        outcome = await first_look_service.run(session, test_workspace.id)

    assert outcome.status == "posted"
    rows = await _messages(session, conversation.id)
    assert [m.role for m in rows] == ["assistant", "assistant", "tool", "tool", "tool"]
    look = rows[1]
    assert look.content.startswith("Five transactions")
    assert [c["name"] for c in look.tool_calls] == ["show_page", "show_page", "propose_create_routine"]
    assert all(c["id"].startswith(f"first_look_{conversation.id.hex}_") for c in look.tool_calls)
    assets, uncategorized, routine = (m.tool_result["data"] for m in rows[2:])
    # No investments came in: the button asks for them.
    assert assets["url"] == "/assets" and assets["label"] == "Add an asset or investment"
    assert uncategorized["url"].startswith("/transactions") and "uncategorized" in uncategorized["url"]
    assert routine["kind"] == "create_routine"
    assert routine["proposed"]["agent_id"] == str(agent.id)
    assert routine["proposed"]["schedule"]["frequency"] == "weekly"
    # The model saw the numbers it may quote.
    system = provider.prompts[0][0].content
    facts = json.loads(system.split("Facts: ", 1)[1])
    assert facts["transactions"] == 5
    assert facts["waiting_for_category"] >= 1
    assert "investments" not in facts

    await session.refresh(test_workspace)
    assert test_workspace.onboarding.get(first_look_service.DONE_KEY)
    assert first_look_service.CLAIM_KEY not in test_workspace.onboarding

    # Once: the next import says nothing more.
    with _with(provider):
        again = await first_look_service.run(session, test_workspace.id)
    assert again.status == "done"
    assert len(await _messages(session, conversation.id)) == 5
    assert len(provider.prompts) == 1


@pytest.mark.asyncio
async def test_looks_at_the_investments_that_came_in(session, test_user, test_workspace, test_transactions):
    await _chat(session, test_user, test_workspace)
    session.add(Asset(user_id=test_user.id, workspace_id=test_workspace.id, name="Tesouro Selic", type="fund",
                      currency="BRL", source="pluggy"))
    await session.commit()
    provider = _Scripted("Your money sits in one fund.")

    with _with(provider):
        outcome = await first_look_service.run(session, test_workspace.id)

    assert outcome.status == "posted"
    facts = json.loads(provider.prompts[0][0].content.split("Facts: ", 1)[1])
    assert facts["investments"]["count"] == 1
    assert facts["investments"]["by_type"][0]["type"] == "fund"
    rows = await _messages(session, outcome.conversation_id)
    assert rows[2].tool_result["data"]["label"] == "See your investments"


@pytest.mark.asyncio
async def test_speaks_the_persons_language(session, test_user, test_workspace, test_transactions):
    await _chat(session, test_user, test_workspace, language="pt-BR")
    provider = _Scripted("Chegaram cinco transações.")

    with _with(provider):
        outcome = await first_look_service.run(session, test_workspace.id)

    rows = await _messages(session, outcome.conversation_id)
    assert rows[2].tool_result["data"]["label"] == "Adicionar um bem ou investimento"
    assert rows[4].tool_result["data"]["proposed"]["name"] == "Resumo semanal"
    assert '"pt-BR"' in provider.prompts[0][0].content


@pytest.mark.asyncio
async def test_nothing_without_the_first_run_chat(session, test_user, test_workspace, test_transactions):
    await _chat(session, test_user, test_workspace, keep=False)
    provider = _Scripted("unused")

    with _with(provider):
        outcome = await first_look_service.run(session, test_workspace.id)

    assert outcome.status == "no_conversation"
    assert provider.prompts == []


@pytest.mark.asyncio
async def test_a_deleted_chat_ends_it(session, test_user, test_workspace, test_transactions):
    _, conversation = await _chat(session, test_user, test_workspace)
    await conversation_service.delete_conversation(session, conversation.id, test_workspace.id)
    await session.commit()

    outcome = await first_look_service.run(session, test_workspace.id)

    assert outcome.status == "conversation_gone"
    await session.refresh(test_workspace)
    assert test_workspace.onboarding.get(first_look_service.DONE_KEY)


@pytest.mark.asyncio
async def test_nothing_before_any_transaction(session, test_user, test_workspace):
    await _chat(session, test_user, test_workspace)
    assert (await first_look_service.run(session, test_workspace.id)).status == "no_data"


@pytest.mark.asyncio
async def test_a_failed_model_leaves_it_for_the_next_import(session, test_user, test_workspace, test_transactions):
    _, conversation = await _chat(session, test_user, test_workspace)
    conversation_id, workspace_id = conversation.id, test_workspace.id

    with _with(_Scripted(fail=True)):
        outcome = await first_look_service.run(session, workspace_id)

    assert outcome.status == "failed"
    assert len(await _messages(session, conversation_id)) == 1
    await session.refresh(test_workspace)
    assert first_look_service.DONE_KEY not in test_workspace.onboarding
    assert first_look_service.CLAIM_KEY not in test_workspace.onboarding

    with _with(_Scripted("Now it works.")):
        assert (await first_look_service.run(session, workspace_id)).status == "posted"


def test_queued_only_after_a_first_sync_or_an_import():
    workspace_id = uuid.uuid4()
    with patch("app.agents.tasks.first_look.first_look.delay") as delay:
        assert first_look_service.queue(workspace_id, "sync") is False
        assert first_look_service.queue(workspace_id, "deferred") is False
        assert first_look_service.queue(workspace_id, "import") is True
        assert first_look_service.queue(workspace_id, "first_sync") is True
    assert delay.call_count == 2


def test_not_queued_with_the_assistant_off(monkeypatch):
    monkeypatch.setenv("AGENTS_ENABLED", "false")
    with patch("app.agents.tasks.first_look.first_look.delay") as delay:
        assert first_look_service.queue(uuid.uuid4(), "import") is False
    delay.assert_not_called()
