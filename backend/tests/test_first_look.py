"""The assistant's first look at a person's own numbers (ADR 0078)."""

import json
from datetime import date
from decimal import Decimal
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
    assert [m.role for m in rows] == ["assistant", "assistant", "tool", "tool"]
    look = rows[1]
    assert look.content.startswith("Five transactions")
    # Links only, in the order the message speaks of them. No routine card:
    # the message asks first, and the routine is proposed after a yes.
    assert [c["name"] for c in look.tool_calls] == ["show_page", "show_page"]
    assert all(c["id"].startswith(f"first_look_{conversation.id.hex}_") for c in look.tool_calls)
    uncategorized, assets = (m.tool_result["data"] for m in rows[2:])
    assert uncategorized["url"].startswith("/transactions") and "uncategorized" in uncategorized["url"]
    # No investments came in: the link asks for them.
    assert assets["url"] == "/assets" and assets["label"] == "Add an asset or investment"
    # The model saw the numbers it may quote.
    system = provider.prompts[0][0].content
    facts = json.loads(system.split("Facts: ", 1)[1])
    assert facts["transactions"] == 5
    assert facts["waiting_for_category"] >= 1
    assert "investments" not in facts
    offered = json.loads(system.split("Offers: ", 1)[1].split("\n", 1)[0])
    assert [o["when"] for o in offered] == ["every Monday at 9:00"]

    await session.refresh(test_workspace)
    assert test_workspace.onboarding.get(first_look_service.DONE_KEY)
    assert first_look_service.CLAIM_KEY not in test_workspace.onboarding

    # Once: the next import says nothing more.
    with _with(provider):
        again = await first_look_service.run(session, test_workspace.id)
    assert again.status == "done"
    assert len(await _messages(session, conversation.id)) == 4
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
    assert [c["name"] for c in rows[1].tool_calls] == ["show_page", "show_page"]
    assert rows[3].tool_result["data"]["label"] == "See your investments"
    offered = json.loads(provider.prompts[0][0].content.split("Offers: ", 1)[1].split("\n", 1)[0])
    assert len(offered) == 2 and "markets close" in offered[1]["when"]


@pytest.mark.asyncio
async def test_speaks_the_persons_language(session, test_user, test_workspace, test_transactions):
    await _chat(session, test_user, test_workspace, language="pt-BR")
    provider = _Scripted("Chegaram cinco transações.")

    with _with(provider):
        outcome = await first_look_service.run(session, test_workspace.id)

    rows = await _messages(session, outcome.conversation_id)
    assert rows[3].tool_result["data"]["label"] == "Adicionar um bem ou investimento"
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
    workspace_id, agent_id = uuid.uuid4(), uuid.uuid4()
    with patch("app.agents.tasks.first_look.first_look.delay") as delay:
        assert first_look_service.queue(workspace_id, agent_id, "sync") is False
        assert first_look_service.queue(workspace_id, agent_id, "deferred") is False
        assert first_look_service.queue(workspace_id, agent_id, "import") is True
        assert first_look_service.queue(workspace_id, agent_id, "first_sync") is True
    assert delay.call_count == 2
    delay.assert_called_with(str(workspace_id), str(agent_id))


def test_not_queued_with_the_assistant_off(monkeypatch):
    monkeypatch.setenv("AGENTS_ENABLED", "false")
    with patch("app.agents.tasks.first_look.first_look.delay") as delay:
        assert first_look_service.queue(uuid.uuid4(), uuid.uuid4(), "import") is False
    delay.assert_not_called()


@pytest.mark.asyncio
async def test_only_a_pending_first_look_is_queued(session, test_user, test_workspace):
    agent, _ = await _chat(session, test_user, test_workspace)
    assert await first_look_service.pending_agent(session, test_workspace.id) == agent.id

    test_workspace.onboarding = {**test_workspace.onboarding, first_look_service.DONE_KEY: "2026-12-08T00:00:00+00:00"}
    await session.commit()
    assert await first_look_service.pending_agent(session, test_workspace.id) is None


@pytest.mark.asyncio
async def test_the_detection_run_queues_the_first_look(session, test_user, test_workspace):
    from app.tasks import recurring_tasks

    agent, _ = await _chat(session, test_user, test_workspace)

    assert await recurring_tasks._first_look_agent(session, test_workspace.id, "import") == agent.id
    assert await recurring_tasks._first_look_agent(session, test_workspace.id, "sync") is None


# --- The first steps, as the conversation goes on --------------------------------


@pytest.mark.asyncio
async def test_the_agenda_carries_what_was_said_and_the_open_steps(session, test_user, test_workspace, test_transactions):
    _, conversation = await _chat(session, test_user, test_workspace)

    primer = await first_look_service.agenda_primer(session, test_workspace.id, conversation.id, test_user.id)
    assert primer is not None

    assert primer is not None
    # What the assistant said before the person wrote, which the replay drops.
    assert "Whenever you need me..." in primer
    assert "wait for a category" in primer
    assert "investments, a home or a car" in primer
    assert "No budget yet" in primer and "No goal yet" in primer and "weekly spending summary" in primer
    # No investments: no bulletin to offer.
    assert "investments bulletin" not in primer
    # A yes to what was asked is acted on, with the routine's exact arguments.
    assert "When they say yes to something you already asked about" in primer
    args = json.loads(primer.split("On yes, propose_create_routine with: ", 1)[1].split("\n", 1)[0])
    assert args["name"] == "Weekly spending summary"
    assert args["schedule"] == {"frequency": "weekly", "weekdays": ["mon"], "time": "09:00"}
    assert args["notify"] == "always"
    assert "Never more than one step per message" in primer


@pytest.mark.asyncio
async def test_a_step_taken_leaves_the_agenda(session, test_user, test_workspace, test_transactions):
    from app.agents.models.routine import AgentRoutine

    agent, conversation = await _chat(session, test_user, test_workspace)
    session.add(Asset(user_id=test_user.id, workspace_id=test_workspace.id, name="House", type="real_estate", currency="BRL"))
    session.add(AgentRoutine(workspace_id=test_workspace.id, user_id=test_user.id, agent_id=agent.id,
                             name="Weekly", instructions="Look", schedule={"frequency": "weekly"}))
    await session.commit()

    primer = await first_look_service.agenda_primer(session, test_workspace.id, conversation.id, test_user.id)
    assert primer is not None

    assert primer is not None
    assert "investments, a home or a car" not in primer
    assert "weekly spending summary" not in primer


@pytest.mark.asyncio
async def test_the_agenda_offers_the_bulletin_with_investments(session, test_user, test_workspace, test_transactions):
    from app.agents.models.routine import AgentRoutine

    agent, conversation = await _chat(session, test_user, test_workspace)
    session.add(Asset(user_id=test_user.id, workspace_id=test_workspace.id, name="Ibovespa ETF", type="etf", currency="BRL"))
    await session.commit()

    primer = await first_look_service.agenda_primer(session, test_workspace.id, conversation.id, test_user.id)
    assert primer is not None
    assert "investments bulletin" in primer
    assert "Weekly investments bulletin" in primer and '"weekdays": ["fri"]' in primer

    session.add(AgentRoutine(workspace_id=test_workspace.id, user_id=test_user.id, agent_id=agent.id,
                             name="Boletim semanal dos investimentos", instructions="Olhe",
                             schedule={"frequency": "weekly"}))
    await session.commit()
    primer = await first_look_service.agenda_primer(session, test_workspace.id, conversation.id, test_user.id)
    assert primer is not None
    assert "investments bulletin" not in primer
    # The bulletin is not the spending summary: that one is still to offer.
    assert "weekly spending summary" in primer


@pytest.mark.asyncio
async def test_the_agenda_proposes_in_the_persons_language(session, test_user, test_workspace, test_transactions):
    _, conversation = await _chat(session, test_user, test_workspace, language="pt-BR")

    primer = await first_look_service.agenda_primer(session, test_workspace.id, conversation.id, test_user.id)
    assert primer is not None

    args = json.loads(primer.split("On yes, propose_create_routine with: ", 1)[1].split("\n", 1)[0])
    assert args["name"] == "Resumo semanal dos gastos"
    assert args["instructions"].startswith("Olhe os últimos 7 dias")


@pytest.mark.asyncio
async def test_no_agenda_in_another_chat(session, test_user, test_workspace):
    agent, _ = await _chat(session, test_user, test_workspace)
    other = await conversation_service.create_conversation(
        session, workspace_id=test_workspace.id, user_id=test_user.id, agent_id=agent.id
    )
    await session.commit()

    assert await first_look_service.agenda_primer(session, test_workspace.id, other.id, test_user.id) is None


@pytest.mark.asyncio
async def test_the_agenda_ends_after_a_while(session, test_user, test_workspace):
    _, conversation = await _chat(session, test_user, test_workspace)
    for i in range(first_look_service.AGENDA_TURNS + 1):
        await conversation_service.append_message(session, conversation_id=conversation.id, role="user", content=f"q{i}")
    await session.commit()

    assert await first_look_service.agenda_primer(session, test_workspace.id, conversation.id, test_user.id) is None


# --- Review follow-ups ------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_investment_with_no_rate_stays_out_of_the_total(session, test_user, test_workspace, test_transactions):
    await _chat(session, test_user, test_workspace)
    session.add(Asset(user_id=test_user.id, workspace_id=test_workspace.id, name="Mystery fund", type="fund",
                      currency="XAU", source="manual", purchase_price=Decimal("1000.00"),
                      purchase_date=date(2026, 1, 1)))
    await session.commit()
    provider = _Scripted("Your investments.")

    with _with(provider), patch(
        "app.services.asset_service.convert_or_none", return_value=(None, None)
    ):
        assert (await first_look_service.run(session, test_workspace.id)).status == "posted"

    facts = json.loads(provider.prompts[0][0].content.split("Facts: ", 1)[1])
    assert facts["investments"]["total"] == 0
    assert facts["investments"]["without_a_value_in_currency"] == 1


@pytest.mark.asyncio
async def test_a_suspended_workspace_gets_nothing(session, test_user, test_workspace, test_transactions):
    _, conversation = await _chat(session, test_user, test_workspace)
    conversation_id, workspace_id = conversation.id, test_workspace.id
    test_workspace.status = "suspended"
    await session.commit()
    provider = _Scripted("unused")

    with _with(provider):
        outcome = await first_look_service.run(session, workspace_id)

    assert outcome.status == "suspended"
    assert provider.prompts == []
    assert len(await _messages(session, conversation_id)) == 1
    await session.refresh(test_workspace)
    assert first_look_service.DONE_KEY not in test_workspace.onboarding


@pytest.mark.asyncio
async def test_a_failed_write_leaves_no_message_behind(session, test_user, test_workspace, test_transactions):
    _, conversation = await _chat(session, test_user, test_workspace)
    conversation_id, workspace_id = conversation.id, test_workspace.id
    real = conversation_service.append_message

    async def failing(session, **kwargs):
        if kwargs.get("role") == "tool":
            raise RuntimeError("disk full")
        return await real(session, **kwargs)

    with _with(_Scripted("Five transactions came in.")), patch.object(conversation_service, "append_message", failing):
        assert (await first_look_service.run(session, workspace_id)).status == "failed"

    # The text was not kept without its links, and the next import tries again.
    assert len(await _messages(session, conversation_id)) == 1
    await session.refresh(test_workspace)
    assert first_look_service.DONE_KEY not in test_workspace.onboarding
    assert first_look_service.CLAIM_KEY not in test_workspace.onboarding


@pytest.mark.asyncio
async def test_a_repeated_greeting_keeps_the_done_mark(client, session, test_user, test_workspace, auth_headers):
    agent = Agent(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="A",
                  provider="openai", model="gpt-4o-mini", is_default=True)
    session.add(agent)
    test_workspace.onboarding = {"audience": "personal", "intents": ["spending"],
                                 first_look_service.DONE_KEY: "2026-12-08T00:00:00+00:00"}
    await session.commit()

    r = await client.post("/api/agents/onboarding/greeting", headers=auth_headers, json={"sign_off": "Bye"})

    assert r.status_code == 200, r.text
    await session.refresh(test_workspace)
    assert test_workspace.onboarding[first_look_service.DONE_KEY] == "2026-12-08T00:00:00+00:00"
    assert test_workspace.onboarding[first_look_service.CONVERSATION_KEY] == r.json()["conversation_id"]


@pytest.mark.asyncio
async def test_the_agenda_counts_what_the_dashboard_counts(session, test_user, test_workspace, test_transactions):
    from app.services import dashboard_service

    summary = await dashboard_service.get_summary(session, test_workspace.id, test_user.id)
    count = await dashboard_service.count_pending_categorization(session, test_workspace.id)

    assert count == summary.pending_categorization > 0
