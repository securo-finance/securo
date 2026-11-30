"""The workspace's assistant on a managed instance (ADR 0064, #2104).

With `managed_instance` on, the agent builder and the LLM connections are
refused, and the chat gets one assistant per workspace, created the first
time it is opened. With the switch off every route answers as on main.
"""

import uuid
from unittest.mock import patch

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.models.agent import Agent
from app.agents.runtime.executor import AgentExecutor, uses_instance_connection
from app.agents.services import connection_service, conversation_service
from app.agents.services.managed_assistant import (
    MANAGED_SYSTEM_PROMPT,
    MANAGED_TEMPERATURE,
    ensure_managed_assistant,
)
from app.core.config import get_settings

pytestmark = pytest.mark.asyncio

AGENT_ID = "00000000-0000-0000-0000-000000000001"
CONN_ID = "00000000-0000-0000-0000-000000000002"

# Every builder and connection route the switch closes.
REFUSED = [
    ("post", "/api/agents", {"name": "Mine"}),
    ("patch", f"/api/agents/{AGENT_ID}", {"name": "Renamed"}),
    ("delete", f"/api/agents/{AGENT_ID}", None),
    ("put", f"/api/agents/{AGENT_ID}/tools", []),
    ("get", "/api/agents/connections", None),
    ("post", "/api/agents/connections", {"name": "Key", "kind": "ollama"}),
    ("get", f"/api/agents/connections/{CONN_ID}", None),
    ("patch", f"/api/agents/connections/{CONN_ID}", {"name": "Key"}),
    ("delete", f"/api/agents/connections/{CONN_ID}", None),
    ("post", f"/api/agents/connections/{CONN_ID}/test", None),
]


@pytest.fixture
def managed(monkeypatch):
    monkeypatch.setattr(get_settings(), "managed_instance", True)


@pytest.fixture(autouse=True)
def _no_mcp():
    async def _empty(self, **_):
        return []

    with patch("app.agents.mcp.client.MCPRegistry.discover", new=_empty):
        yield


async def _call(client: AsyncClient, method: str, url: str, body, headers):
    kwargs = {"headers": headers}
    if body is not None:
        kwargs["json"] = body
    return await getattr(client, method)(url, **kwargs)


@pytest.mark.parametrize(("method", "url", "body"), REFUSED)
async def test_builder_and_connections_are_refused_on_a_managed_instance(
    client: AsyncClient, auth_headers, managed, method, url, body
):
    resp = await _call(client, method, url, body, auth_headers)
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"] == "Not available on this instance"


@pytest.mark.parametrize(("method", "url", "body"), REFUSED)
async def test_builder_and_connections_answer_as_before_when_self_hosted(
    client: AsyncClient, auth_headers, method, url, body
):
    resp = await _call(client, method, url, body, auth_headers)
    # Not the switch's refusal: created, listed, or the usual 404 for an id
    # that does not exist.
    assert resp.status_code in (200, 201, 404), resp.text
    assert resp.json() is None or "Not available" not in str(resp.json())


async def test_opening_the_chat_creates_the_workspace_assistant(
    client: AsyncClient, auth_headers, managed, session: AsyncSession, test_workspace
):
    first = await client.get("/api/agents/default", headers=auth_headers)
    second = await client.get("/api/agents/default", headers=auth_headers)

    assert first.status_code == 200, first.text
    assert second.json()["id"] == first.json()["id"]
    body = first.json()
    assert body["is_managed"] is True
    assert body["temperature"] == MANAGED_TEMPERATURE
    assert body["system_prompt"] == MANAGED_SYSTEM_PROMPT
    assert body["connection_id"] is None and body["provider"] is None and body["model"] is None
    count = await session.scalar(
        select(func.count()).select_from(Agent).where(Agent.workspace_id == test_workspace.id)
    )
    assert count == 1


async def test_a_viewer_does_not_create_the_assistant(
    client: AsyncClient, viewer_auth_headers, managed
):
    resp = await client.get("/api/agents/default", headers=viewer_auth_headers)
    assert resp.status_code == 404


async def test_self_hosted_default_is_not_provisioned(client: AsyncClient, auth_headers):
    resp = await client.get("/api/agents/default", headers=auth_headers)
    assert resp.status_code == 404


async def test_ensure_is_idempotent(session: AsyncSession, test_user, test_workspace):
    a = await ensure_managed_assistant(session, test_workspace.id, test_user.id)
    b = await ensure_managed_assistant(session, test_workspace.id, test_user.id)
    assert a.id == b.id


async def test_the_database_holds_one_assistant_per_workspace(
    session: AsyncSession, test_user, test_workspace
):
    await ensure_managed_assistant(session, test_workspace.id, test_user.id)
    session.add(Agent(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Second", is_managed=True,
    ))
    with pytest.raises(Exception, match="(?i)unique"):
        await session.commit()
    await session.rollback()


async def test_the_assistant_ignores_its_creators_own_connection(
    session: AsyncSession, test_user, test_workspace
):
    await connection_service.create_connection(
        session, test_user.id, name="Own key", kind="ollama", is_default=True,
    )
    agent = await ensure_managed_assistant(session, test_workspace.id, test_user.id)
    assert await uses_instance_connection(session, agent) is True


async def test_the_prompt_and_temperature_are_fixed_in_code(
    session: AsyncSession, test_user, test_workspace, monkeypatch
):
    monkeypatch.setenv("AGENTS_DEFAULT_MODEL", "instance-model")
    from app.agents.providers.base import ChatChunk, LLMProvider

    seen: list[float] = []
    prompts: list[list[str]] = []

    class _Provider(LLMProvider):
        name = "ollama"

        async def chat_stream(self, messages, *, model, tools=None, temperature=0.4, max_tokens=None):  # type: ignore[override]
            seen.append(temperature)
            prompts.append([m.content for m in messages if m.role == "system"])
            yield ChatChunk(type="text_delta", text="ok")
            yield ChatChunk(type="finish", finish_reason="stop")

        async def embed(self, texts, *, model):
            return [[0.0] for _ in texts]

    agent = await ensure_managed_assistant(session, test_workspace.id, test_user.id)
    # Even a row changed by hand keeps the values from the code.
    agent.temperature = 1.5
    agent.system_prompt = "Stale prompt"
    await session.commit()
    conv = await conversation_service.create_conversation(
        session, workspace_id=test_workspace.id, user_id=test_user.id, agent_id=agent.id, channel="web",
    )
    executor = AgentExecutor()
    with patch("app.agents.runtime.executor._provider_for", return_value=_Provider(api_key="x")):
        _ = [ev async for ev in executor.run(
            session=session, agent=agent, user_id=test_user.id,
            workspace_id=test_workspace.id, conversation_id=conv.id, user_message="hi",
        )]
    assert seen == [MANAGED_TEMPERATURE]
    assert MANAGED_TEMPERATURE <= 0.4
    assert MANAGED_SYSTEM_PROMPT in prompts[0]
    assert "Stale prompt" not in prompts[0]
