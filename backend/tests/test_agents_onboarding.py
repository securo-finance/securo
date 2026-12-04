"""The assistant's part in the first-run conversation."""

import uuid
from unittest.mock import patch

import pytest
from sqlalchemy import select

from app.agents.models import Agent, Message
from app.agents.providers.base import ChatResponse, LLMProvider, Usage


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


async def _agent(session, test_user, test_workspace) -> Agent:
    agent = Agent(id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id, name="A",
                  provider="openai", model="gpt-4o-mini", is_default=True)
    session.add(agent)
    await session.commit()
    return agent


def _with(provider):
    return patch("app.agents.runtime.executor._provider_and_model_for", return_value=(provider, "gpt-4o-mini"))


@pytest.mark.asyncio
async def test_reads_a_sentence_into_the_trees_ids(client, session, test_user, test_workspace, auth_headers):
    await _agent(session, test_user, test_workspace)
    provider = _Scripted(
        '```json\n{"audience": "personal", "intents": ["dream", "made_up", "reserve", "debt"],'
        ' "branch": {"what": "trip", "when": "1y", "color": "blue"}}\n```'
    )
    with _with(provider):
        r = await client.post(
            "/api/agents/onboarding/interpret",
            headers=auth_headers,
            json={"text": "quero juntar pra viajar pro Japão ano que vem"},
        )

    assert r.status_code == 200, r.text
    # Anything the tree does not offer is dropped, and two intents at most.
    assert r.json() == {"audience": "personal", "intents": ["dream", "reserve"], "branch": {"what": "trip", "when": "1y"}}
    system = provider.prompts[0][0].content
    assert "household" in system and "trip" in system


@pytest.mark.asyncio
async def test_a_known_audience_holds(client, session, test_user, test_workspace, auth_headers):
    await _agent(session, test_user, test_workspace)
    with _with(_Scripted('{"audience": "personal", "intents": ["cash_flow", "debt"]}')):
        r = await client.post(
            "/api/agents/onboarding/interpret",
            headers=auth_headers,
            json={"text": "preciso saber meu caixa", "audience": "business"},
        )

    assert r.json() == {"audience": "business", "intents": ["cash_flow"], "branch": {}}


@pytest.mark.asyncio
async def test_an_unreadable_answer_maps_to_nothing(client, session, test_user, test_workspace, auth_headers):
    await _agent(session, test_user, test_workspace)
    with _with(_Scripted("sorry, I cannot help")):
        r = await client.post("/api/agents/onboarding/interpret", headers=auth_headers, json={"text": "hello there"})

    assert r.status_code == 200
    assert r.json() == {"audience": None, "intents": [], "branch": {}}


@pytest.mark.asyncio
async def test_a_model_that_does_not_answer_is_a_502(client, session, test_user, test_workspace, auth_headers):
    await _agent(session, test_user, test_workspace)
    with _with(_Scripted(fail=True)):
        r = await client.post("/api/agents/onboarding/interpret", headers=auth_headers, json={"text": "hello there"})

    assert r.status_code == 502
    assert r.json()["detail"]["code"] == "assistant_unavailable"


@pytest.mark.asyncio
async def test_no_assistant_is_a_404(client, auth_headers):
    r = await client.post("/api/agents/onboarding/interpret", headers=auth_headers, json={"text": "hello there"})
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_the_assistant_speaks_first_with_the_proposals(client, session, test_user, test_workspace, auth_headers):
    agent = await _agent(session, test_user, test_workspace)
    test_workspace.onboarding = {"audience": "personal", "intents": ["reserve"], "branch": {"months": "6"}}
    await session.commit()
    discovery = {
        "intent": "reserve",
        "state": "with_data",
        "finding": {"kind": "reserve", "average_expenses": 3000.0, "months": 6, "target": 18000.0,
                    "covered": 25, "currency": "BRL"},
    }
    provider = _Scripted("Sua despesa média é R$ 3.000. Quer que eu crie a meta de R$ 18.000?")
    with _with(provider), patch(
        "app.services.onboarding_discovery_service.discover", return_value=discovery
    ):
        r = await client.post("/api/agents/onboarding/greeting", headers=auth_headers)

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["agent_id"] == str(agent.id)
    rows = (
        await session.execute(
            select(Message).where(Message.conversation_id == uuid.UUID(body["conversation_id"])).order_by(Message.ordinal)
        )
    ).scalars().all()
    assert [m.role for m in rows] == ["assistant", "tool"]
    assert rows[0].content.startswith("Sua despesa média")
    assert rows[0].tool_calls[0]["name"] == "propose_create_goal"
    proposal = rows[1].tool_result["data"]
    assert proposal["kind"] == "create_goal"
    assert proposal["proposed"]["target_amount"] == 18000.0
    # The model saw the numbers it may quote, and the language to write in.
    system = provider.prompts[0][0].content
    assert "18000" in system and '"pt-BR"' in system


@pytest.mark.asyncio
async def test_no_greeting_without_answers(client, session, test_user, test_workspace, auth_headers):
    await _agent(session, test_user, test_workspace)
    r = await client.post("/api/agents/onboarding/greeting", headers=auth_headers)
    assert r.status_code == 404
    assert r.json()["detail"]["code"] == "no_answers"


@pytest.mark.asyncio
async def test_a_failed_greeting_leaves_no_conversation(client, session, test_user, test_workspace, auth_headers):
    await _agent(session, test_user, test_workspace)
    test_workspace.onboarding = {"audience": "personal", "intents": ["spending"], "branch": {}}
    await session.commit()
    with _with(_Scripted(fail=True)):
        r = await client.post("/api/agents/onboarding/greeting", headers=auth_headers)

    assert r.status_code == 502
    assert (await session.execute(select(Message))).first() is None


@pytest.mark.asyncio
async def test_the_assistants_context_carries_the_intents(session, test_user, test_workspace):
    from app.agents.services.context_service import build_context_primer

    test_workspace.onboarding = {"audience": "personal", "intents": ["debt"], "branch": {"weight": "card"}}
    await session.commit()

    primer = await build_context_primer(session, test_user, workspace_id=test_workspace.id)

    assert "what they want first: debt (weight=card)" in primer


@pytest.mark.asyncio
async def test_intents_that_are_not_strings_are_dropped(client, session, test_user, test_workspace, auth_headers):
    await _agent(session, test_user, test_workspace)
    with _with(_Scripted('{"audience": "personal", "intents": [{"id": "reserve"}, ["x"], "dream"], "branch": []}')):
        r = await client.post("/api/agents/onboarding/interpret", headers=auth_headers, json={"text": "hello there"})

    assert r.status_code == 200
    assert r.json() == {"audience": "personal", "intents": ["dream"], "branch": {}}
