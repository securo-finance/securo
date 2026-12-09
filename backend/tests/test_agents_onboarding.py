"""The assistant's part in the first-run conversation."""

import uuid
from unittest.mock import patch

import pytest
from sqlalchemy import select

from app.agents.models import Agent, Conversation, Message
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
        r = await client.post(
            "/api/agents/onboarding/greeting", headers=auth_headers, json={"title": "  Primeiros passos  "}
        )

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["agent_id"] == str(agent.id)
    # The chat is named in the conversations list, not left untitled.
    conversation = await session.get(Conversation, uuid.UUID(body["conversation_id"]))
    assert conversation is not None and conversation.title == "Primeiros passos"
    rows = (
        await session.execute(
            select(Message).where(Message.conversation_id == uuid.UUID(body["conversation_id"])).order_by(Message.ordinal)
        )
    ).scalars().all()
    assert [m.role for m in rows] == ["assistant", "tool"]
    assert rows[0].content.startswith("Sua despesa média")
    assert rows[0].tool_calls[0]["name"] == "propose_create_goal"
    assert rows[0].tool_calls[0]["id"] == f"onboarding_{uuid.UUID(body['conversation_id']).hex}_0"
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


@pytest.mark.asyncio
async def test_a_follow_up_comes_with_answers_to_tap(client, session, test_user, test_workspace, auth_headers):
    await _agent(session, test_user, test_workspace)
    provider = _Scripted(
        '{"question": "Quanto custa a viagem, mais ou menos?", "suggestions": ['
        '{"label": "Até R$ 5 mil", "value": 4000}, {"label": "R$ 5 a 15 mil", "value": 10000}, 7, '
        '{"label": "Mais de R$ 15 mil", "value": -1}, "Não sei", "extra"]}'
    )
    with _with(provider):
        r = await client.post(
            "/api/agents/onboarding/follow-up",
            headers=auth_headers,
            json={"audience": "personal", "intents": ["dream"], "branch": {"what": "trip"}},
        )

    assert r.status_code == 200, r.text
    assert r.json() == {
        "question": "Quanto custa a viagem, mais ou menos?",
        "suggestions": [
            {"label": "Até R$ 5 mil", "value": "4000.00"},
            {"label": "R$ 5 a 15 mil", "value": "10000.00"},
            # A value that is not a positive amount keeps the label alone.
            {"label": "Mais de R$ 15 mil", "value": None},
            {"label": "Não sei", "value": None},
        ],
    }
    assert "BRL" in provider.prompts[0][0].content
    assert '"pt-BR"' in provider.prompts[0][0].content


@pytest.mark.parametrize("reply", ['{"question": null, "suggestions": []}', "not json", None])
@pytest.mark.asyncio
async def test_no_follow_up_when_enough_was_said_or_the_model_fails(
    client, session, test_user, test_workspace, auth_headers, reply
):
    await _agent(session, test_user, test_workspace)
    with _with(_Scripted(reply or "", fail=reply is None)):
        r = await client.post(
            "/api/agents/onboarding/follow-up",
            headers=auth_headers,
            json={"audience": "personal", "intents": ["reserve"], "branch": {"months": "6"}},
        )

    assert r.status_code == 200
    assert r.json() == {"question": None, "suggestions": []}


@pytest.mark.asyncio
async def test_a_follow_up_checks_the_answers_against_the_tree(client, session, test_user, test_workspace, auth_headers):
    await _agent(session, test_user, test_workspace)
    r = await client.post(
        "/api/agents/onboarding/follow-up", headers=auth_headers, json={"audience": "pets", "intents": ["dream"]}
    )
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_the_follow_up_answers_reach_the_opening_and_the_context(
    client, session, test_user, test_workspace, auth_headers
):
    from app.agents.services.context_service import build_context_primer

    await _agent(session, test_user, test_workspace)
    r = await client.post(
        "/api/onboarding",
        headers=auth_headers,
        json={"audience": "personal", "intents": ["dream"], "branch": {"what": "trip"},
              "notes": [{"question": "How much will it cost?", "answer": "About 12k"}]},
    )
    assert r.status_code == 200, r.text
    provider = _Scripted("Nice.")
    with _with(provider):
        await client.post("/api/agents/onboarding/greeting", headers=auth_headers)

    assert "About 12k" in provider.prompts[0][0].content
    await session.refresh(test_workspace)
    primer = await build_context_primer(session, test_user, workspace_id=test_workspace.id)
    assert 'Asked "How much will it cost?", they answered: "About 12k".' in primer


@pytest.mark.asyncio
async def test_the_sign_off_opens_the_chat_before_the_assistants_opening(
    client, session, test_user, test_workspace, auth_headers
):
    await _agent(session, test_user, test_workspace)
    test_workspace.onboarding = {"audience": "personal", "intents": ["spending"], "branch": {}}
    await session.commit()
    with _with(_Scripted("Here is what I see.")):
        r = await client.post(
            "/api/agents/onboarding/greeting", headers=auth_headers, json={"sign_off": "I'm right here, any time."}
        )

    assert r.status_code == 200, r.text
    rows = (
        await session.execute(
            select(Message).where(Message.conversation_id == uuid.UUID(r.json()["conversation_id"])).order_by(Message.ordinal)
        )
    ).scalars().all()
    assert [(m.role, m.content) for m in rows] == [
        ("assistant", "I'm right here, any time."),
        ("assistant", "Here is what I see."),
    ]


@pytest.mark.parametrize("onboarding", [None, {"audience": "personal", "intents": ["spending"], "branch": {}}])
@pytest.mark.asyncio
async def test_the_sign_off_alone_when_nothing_was_said_or_the_model_fails(
    client, session, test_user, test_workspace, auth_headers, onboarding
):
    await _agent(session, test_user, test_workspace)
    test_workspace.onboarding = onboarding
    await session.commit()
    with _with(_Scripted(fail=True)):
        r = await client.post(
            "/api/agents/onboarding/greeting", headers=auth_headers, json={"sign_off": "I'm right here, any time."}
        )

    assert r.status_code == 200, r.text
    rows = (
        await session.execute(select(Message).where(Message.conversation_id == uuid.UUID(r.json()["conversation_id"])))
    ).scalars().all()
    assert [(m.role, m.content) for m in rows] == [("assistant", "I'm right here, any time.")]


@pytest.mark.asyncio
async def test_a_dream_priced_in_the_follow_up_is_proposed_as_a_goal(
    client, session, test_user, test_workspace, auth_headers
):
    from datetime import date

    from app.core.app_clock import app_today

    await _agent(session, test_user, test_workspace)
    r = await client.post(
        "/api/onboarding",
        headers=auth_headers,
        json={"audience": "personal", "intents": ["dream"], "branch": {"what": "trip", "when": "1y"},
              "notes": [{"question": "Quanto custa?", "answer": "R$ 10 a 25 mil", "value": "17500"}]},
    )
    assert r.status_code == 200, r.text
    with _with(_Scripted("Bora.")):
        r = await client.post("/api/agents/onboarding/greeting", headers=auth_headers)

    rows = (
        await session.execute(
            select(Message).where(Message.conversation_id == uuid.UUID(r.json()["conversation_id"])).order_by(Message.ordinal)
        )
    ).scalars().all()
    [tool] = [m for m in rows if m.role == "tool"]
    goal = tool.tool_result["data"]["proposed"]
    today = app_today()
    assert goal["name"] == "Viagem"
    assert goal["target_amount"] == 17500.0
    assert goal["currency"] == "BRL"
    assert goal["deadline"] == date(today.year + 1, today.month, 1).isoformat()


@pytest.mark.asyncio
async def test_the_opening_speaks_to_the_couple(client, session, test_user, test_workspace, auth_headers):
    await _agent(session, test_user, test_workspace)
    test_workspace.onboarding = {"audience": "couple", "intents": ["household"], "branch": {"split": "half"}}
    await session.commit()
    provider = _Scripted("Oi, vocês dois.")
    with _with(provider):
        r = await client.post("/api/agents/onboarding/greeting", headers=auth_headers)

    assert r.status_code == 200
    system = provider.prompts[0][0].content
    assert "Who it is for: couple." in system
    assert "speak to both of them and suggest inviting the partner" in system
