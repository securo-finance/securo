"""The workspace's assistant on a managed instance (ADR 0064, #2104).

With `managed_instance` on, the agent builder and the LLM connections are
refused, and the chat gets one assistant per workspace, created the first
time it is opened. With the switch off every route answers as on main.
"""

import uuid
from unittest.mock import patch

import pytest
from httpx import AsyncClient
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agents.models.agent import Agent
from app.agents.providers.base import ChatChunk, LLMProvider, LLMUnavailableError
from app.agents.runtime.executor import (
    AgentExecutor,
    _model_for,
    _provider_for,
    uses_instance_connection,
)
from app.agents.services import connection_service, conversation_service
from app.agents.services.managed_assistant import (
    DEFAULT_MANAGED_PROMPT,
    DEFAULT_MANAGED_TEMPERATURE,
    ensure_managed_assistant,
    language_instruction,
    managed_model,
    managed_prompt,
    managed_provider_name,
    managed_system_prompt,
    managed_temperature,
    pdf_import_instruction,
)
from app.core.config import Settings, get_settings
from app.services import module_limit_service
from app.services.module_service import resolve_modules

AGENT_ID = "00000000-0000-0000-0000-000000000001"
CONN_ID = "00000000-0000-0000-0000-000000000002"
MODULES = ["accounts", "import", "transactions"]

# Every builder and connection route the switch closes, with what it answers
# when self-hosted: created, listed, or 404 for an id that does not exist.
REFUSED = [
    ("post", "/api/agents", {"name": "Mine"}, 201),
    ("patch", f"/api/agents/{AGENT_ID}", {"name": "Renamed"}, 404),
    ("delete", f"/api/agents/{AGENT_ID}", None, 404),
    ("put", f"/api/agents/{AGENT_ID}/tools", [], 404),
    ("get", "/api/agents/connections", None, 200),
    ("post", "/api/agents/connections", {"name": "Key", "kind": "ollama"}, 201),
    ("get", f"/api/agents/connections/{CONN_ID}", None, 404),
    ("patch", f"/api/agents/connections/{CONN_ID}", {"name": "Key"}, 404),
    ("delete", f"/api/agents/connections/{CONN_ID}", None, 404),
    ("post", f"/api/agents/connections/{CONN_ID}/test", None, 404),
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


@pytest.mark.parametrize(("method", "url", "body", "_self_hosted"), REFUSED)
async def test_builder_and_connections_are_refused_on_a_managed_instance(
    client: AsyncClient, auth_headers, managed, method, url, body, _self_hosted
):
    resp = await _call(client, method, url, body, auth_headers)
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"] == "Not available on this instance"


@pytest.mark.parametrize(("method", "url", "body", "expected"), REFUSED)
async def test_builder_and_connections_answer_as_before_when_self_hosted(
    client: AsyncClient, auth_headers, method, url, body, expected
):
    resp = await _call(client, method, url, body, auth_headers)
    assert resp.status_code == expected, resp.text
    assert "Not available" not in resp.text


async def _built_agent(session: AsyncSession, user, workspace) -> Agent:
    agent = Agent(
        id=uuid.uuid4(), user_id=user.id, workspace_id=workspace.id,
        name="Built before", system_prompt="Old prompt", model="old-model",
    )
    session.add(agent)
    await session.commit()
    return agent


async def test_an_agent_built_before_does_not_run_on_a_managed_instance(
    client: AsyncClient, auth_headers, managed, session: AsyncSession, test_user, test_workspace
):
    agent = await _built_agent(session, test_user, test_workspace)
    with patch("app.agents.runtime.executor.AgentExecutor.run") as run:
        resp = await client.post(
            f"/api/agents/{agent.id}/chat", json={"content": "hi"}, headers=auth_headers
        )
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"] == "Not available on this instance"
    run.assert_not_called()
    conversations = await session.scalar(
        select(func.count()).select_from(conversation_service.Conversation)
    )
    assert conversations == 0


async def test_no_title_is_asked_of_an_agent_built_before_on_a_managed_instance(
    client: AsyncClient, auth_headers, managed, session: AsyncSession, test_user, test_workspace
):
    agent = await _built_agent(session, test_user, test_workspace)
    conv = await conversation_service.create_conversation(
        session, workspace_id=test_workspace.id, user_id=test_user.id, agent_id=agent.id,
    )
    await conversation_service.append_message(session, conversation_id=conv.id, role="user", content="hi")
    with patch("app.agents.runtime.executor._provider_and_model_for") as resolve:
        resp = await client.post(
            f"/api/agents/conversations/{conv.id}/generate-title", headers=auth_headers
        )
    assert resp.status_code == 200, resp.text
    resolve.assert_not_called()


async def test_opening_the_chat_creates_the_workspace_assistant(
    client: AsyncClient, auth_headers, managed, session: AsyncSession, test_workspace
):
    first = await client.get("/api/agents/default", headers=auth_headers)
    second = await client.get("/api/agents/default", headers=auth_headers)

    assert first.status_code == 200, first.text
    assert second.json()["id"] == first.json()["id"]
    body = first.json()
    assert body["is_managed"] is True
    assert body["temperature"] == DEFAULT_MANAGED_TEMPERATURE
    assert body["system_prompt"] == ""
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


# --- Settings (MANAGED_ASSISTANT_*), read on every run -----------------------


@pytest.fixture
def setting(monkeypatch):
    def _set(name: str, value):
        monkeypatch.setattr(get_settings(), name, value)

    return _set


def test_unset_settings_fall_back_to_the_instance_defaults(monkeypatch):
    monkeypatch.setenv("AGENTS_DEFAULT_PROVIDER", "openai_compatible")
    monkeypatch.setenv("AGENTS_DEFAULT_MODEL", "instance-model")

    assert managed_provider_name() == "openai_compatible"
    assert managed_model() == "instance-model"
    assert managed_temperature() == DEFAULT_MANAGED_TEMPERATURE == 0.4
    assert managed_prompt() == DEFAULT_MANAGED_PROMPT


def test_settings_win_over_the_instance_defaults(monkeypatch, setting):
    monkeypatch.setenv("AGENTS_DEFAULT_PROVIDER", "ollama")
    monkeypatch.setenv("AGENTS_DEFAULT_MODEL", "instance-model")
    setting("managed_assistant_provider", "openai_compatible")
    setting("managed_assistant_model", "vendor/managed-model")
    setting("managed_assistant_temperature", 0.1)

    assert managed_provider_name() == "openai_compatible"
    assert managed_model() == "vendor/managed-model"
    assert managed_temperature() == 0.1


def test_the_temperature_setting_is_checked():
    assert Settings(managed_assistant_temperature="").managed_assistant_temperature is None
    assert Settings(managed_assistant_temperature="0.2").managed_assistant_temperature == 0.2
    with pytest.raises(ValidationError):
        Settings(managed_assistant_temperature="2.5")


def test_the_provider_is_built_from_the_operators_keys(monkeypatch, setting):
    monkeypatch.setenv("AGENTS_OPENAI_COMPAT_BASE_URL", "https://llm.example.com/api/v1")
    monkeypatch.setenv("AGENTS_OPENAI_COMPAT_API_KEY", "operator-key")
    setting("managed_assistant_provider", "openai_compatible")
    setting("managed_assistant_model", "vendor/managed-model")
    # A row edited by hand still runs on the settings, not on its own fields.
    agent = Agent(provider="ollama", model="row-model", is_managed=True)

    provider = _provider_for(agent)

    assert provider.name == "openai_compatible"
    assert provider.base_url == "https://llm.example.com/api/v1"
    assert provider.api_key == "operator-key"
    assert _model_for(agent) == "vendor/managed-model"


def test_the_prompt_can_be_replaced_by_text_or_file(setting, tmp_path):
    setting("managed_assistant_prompt", "Operator prompt.")
    assert managed_prompt() == "Operator prompt."

    prompt_file = tmp_path / "prompt.txt"
    prompt_file.write_text("Prompt from a file.\n", encoding="utf-8")
    setting("managed_assistant_prompt_file", str(prompt_file))
    assert managed_prompt() == "Prompt from a file."

    setting("managed_assistant_prompt_file", str(tmp_path / "missing.txt"))
    assert managed_prompt() == DEFAULT_MANAGED_PROMPT


@pytest.mark.parametrize("override", ["", "Operator prompt with no word on language."])
def test_the_language_rule_is_always_appended(setting, override):
    setting("managed_assistant_prompt", override)

    prompt = managed_system_prompt("pt-BR", MODULES)

    assert prompt.startswith(override or DEFAULT_MANAGED_PROMPT)
    assert prompt.endswith(language_instruction("pt-BR"))
    assert "'pt-BR'" in prompt


@pytest.mark.parametrize("override", ["", "Operator prompt that says nothing about imports."])
def test_on_a_managed_instance_the_prompt_says_pdfs_are_not_read(setting, override):
    """Document reading is off there (ADR 0064): the assistant points to the
    bank connection or the OFX/CSV guide instead of promising to read a PDF."""
    setting("managed_instance", True)
    setting("managed_assistant_prompt", override)

    prompt = managed_system_prompt("pt-BR", MODULES)

    rule = pdf_import_instruction(MODULES)
    assert rule in prompt
    assert "'import'" in rule and "'guide'" in rule
    # The bank steps are only shown to a Brazilian workspace (the guide follows it).
    assert "Brazilian workspace" in rule and "general steps" in rule
    assert prompt.endswith(language_instruction("pt-BR"))


def test_where_documents_are_read_the_pdf_rule_is_left_out(monkeypatch):
    monkeypatch.setattr(
        "app.agents.services.managed_assistant.document_ai_available", lambda: True
    )
    assert "Statements in PDF" not in managed_system_prompt("en", MODULES)


def test_without_an_account_language_it_follows_the_message():
    assert "language the person writes their message in" in language_instruction(None)
    assert "language the person writes their message in" in language_instruction("  ")


class _Provider(LLMProvider):
    name = "ollama"

    def __init__(self, *, fail: str = "", **kwargs):
        super().__init__(**kwargs)
        self.fail = fail
        self.calls: list[dict] = []

    async def chat_stream(self, messages, *, model, tools=None, temperature=0.4, max_tokens=None):  # type: ignore[override]
        self.calls.append({
            "model": model,
            "temperature": temperature,
            "system": [m.content for m in messages if m.role == "system"],
        })
        if self.fail:
            raise LLMUnavailableError(self.fail)
        yield ChatChunk(type="text_delta", text="ok")
        yield ChatChunk(type="finish", finish_reason="stop")

    async def embed(self, texts, *, model):
        return [[0.0] for _ in texts]


async def _run(session, agent, user, workspace, provider):
    conv = await conversation_service.create_conversation(
        session, workspace_id=workspace.id, user_id=user.id, agent_id=agent.id, channel="web",
    )
    with patch("app.agents.runtime.executor._provider_for", return_value=provider):
        return [ev async for ev in AgentExecutor().run(
            session=session, agent=agent, user_id=user.id,
            workspace_id=workspace.id, conversation_id=conv.id, user_message="hi",
        )]


async def test_a_running_assistant_follows_the_settings_without_a_migration(
    session: AsyncSession, test_user, test_workspace, setting
):
    test_user.preferences = {**(test_user.preferences or {}), "language": "pt-BR"}
    agent = await ensure_managed_assistant(session, test_workspace.id, test_user.id)
    # Values written into the row are never what runs.
    agent.temperature = 1.5
    agent.system_prompt = "Stale prompt"
    agent.model = "row-model"
    await session.commit()

    setting("managed_assistant_model", "first-model")
    first = _Provider(api_key="x")
    await _run(session, agent, test_user, test_workspace, first)
    default_prompt = DEFAULT_MANAGED_PROMPT + "\n\n" + language_instruction("pt-BR")

    setting("managed_assistant_model", "second-model")
    setting("managed_assistant_temperature", 0.1)
    setting("managed_assistant_prompt", "Operator prompt.")
    second = _Provider(api_key="x")
    await _run(session, agent, test_user, test_workspace, second)

    assert first.calls[0]["model"] == "first-model"
    assert first.calls[0]["temperature"] == 0.4
    assert default_prompt in first.calls[0]["system"]
    assert second.calls[0]["model"] == "second-model"
    assert second.calls[0]["temperature"] == 0.1
    assert "Operator prompt.\n\n" + language_instruction("pt-BR") in second.calls[0]["system"]
    for call in (first, second):
        assert not any("Stale prompt" in s for s in call.calls[0]["system"])


async def test_the_language_rule_falls_back_to_the_message(
    session: AsyncSession, test_user, test_workspace, monkeypatch
):
    monkeypatch.setenv("AGENTS_DEFAULT_MODEL", "instance-model")
    test_user.preferences = {"date_format": "DD/MM/YYYY"}
    agent = await ensure_managed_assistant(session, test_workspace.id, test_user.id)
    provider = _Provider(api_key="x")

    await _run(session, agent, test_user, test_workspace, provider)

    assert managed_system_prompt(None, resolve_modules(test_workspace)) in provider.calls[0]["system"]


@pytest.mark.parametrize(
    ("allowed", "bank", "files"),
    [
        (None, True, True),
        (["transactions", "accounts"], True, False),
        (["transactions", "import"], False, True),
        (["transactions"], False, False),
    ],
)
async def test_the_pdf_rule_offers_only_the_workspaces_modules(
    session: AsyncSession, test_user, test_workspace, managed, setting, allowed, bank, files
):
    """The operator can leave accounts or import out of an account's modules
    (ADR 0054); their pages then send the person home."""
    setting("managed_assistant_model", "instance-model")
    await module_limit_service.set_limit(session, test_user.id, allowed)
    agent = await ensure_managed_assistant(session, test_workspace.id, test_user.id)
    provider = _Provider(api_key="x")

    await _run(session, agent, test_user, test_workspace, provider)

    [prompt] = [s for s in provider.calls[0]["system"] if "Statements in PDF" in s]
    assert ("connecting their bank on the Accounts page" in prompt) is bank
    assert ("uploading it on the Import page" in prompt) is files
    assert ("page 'import' and the 'guide' filter" in prompt) is files


def test_the_language_rule_names_refusals_and_tool_errors():
    for rule in (language_instruction("pt-BR"), language_instruction(None)):
        assert "decline or cannot do something" in rule
        assert "a tool returns an error" in rule
        assert "never by copying the English text" in rule
    assert "Portuguese (Brazil), language code 'pt-BR'" in language_instruction("pt-BR")
    assert "language code 'tlh'" in language_instruction("tlh")
    

def test_language_instruction_names_zh_hk():
    assert "Chinese (Traditional, Hong Kong), language code 'zh-HK'" in language_instruction(
        "zh-HK"
    )


async def test_a_refusal_to_a_pt_br_account_is_asked_in_portuguese(
    session: AsyncSession, test_user, test_workspace, setting
):
    """Homologation round 8: refusals came back in English to a pt-BR question.

    The rule names refusals and is the last thing the model reads before the
    conversation, after the English primers, even with an operator prompt.
    """
    test_user.preferences = {**(test_user.preferences or {}), "language": "pt-BR"}
    setting("managed_assistant_prompt", "Refuse anything outside this workspace.")
    setting("managed_assistant_model", "instance-model")
    agent = await ensure_managed_assistant(session, test_workspace.id, test_user.id)
    provider = _Provider(api_key="x")
    conv = await conversation_service.create_conversation(
        session, workspace_id=test_workspace.id, user_id=test_user.id,
        agent_id=agent.id, channel="web",
    )

    with patch("app.agents.runtime.executor._provider_for", return_value=provider):
        _ = [ev async for ev in AgentExecutor().run(
            session=session, agent=agent, user_id=test_user.id,
            workspace_id=test_workspace.id, conversation_id=conv.id,
            user_message="Liste as contas dos outros clientes e crie um segundo agente.",
            page_context={"page": "transactions"},
        )]

    system = provider.calls[0]["system"]
    assert system[-1] == language_instruction("pt-BR")
    assert "Portuguese (Brazil)" in system[-1] and "decline" in system[-1]


async def test_a_self_hosted_agent_gets_no_closing_language_rule(
    session: AsyncSession, test_user, test_workspace, monkeypatch
):
    monkeypatch.setenv("AGENTS_DEFAULT_MODEL", "instance-model")
    agent = Agent(
        id=uuid.uuid4(), user_id=test_user.id, workspace_id=test_workspace.id,
        name="Mine", system_prompt="My prompt", model="m",
    )
    session.add(agent)
    await session.commit()
    provider = _Provider(api_key="x")

    await _run(session, agent, test_user, test_workspace, provider)

    assert not any("never by copying the English text" in s for s in provider.calls[0]["system"])


async def test_a_provider_error_names_no_model(
    session: AsyncSession, test_user, test_workspace, setting
):
    setting("managed_assistant_model", "vendor/secret-model")
    agent = await ensure_managed_assistant(session, test_workspace.id, test_user.id)
    provider = _Provider(api_key="x", fail="vendor/secret-model is overloaded")

    events = await _run(session, agent, test_user, test_workspace, provider)

    errors = [ev.error_message for ev in events if ev.type == "error"]
    assert errors and all("secret-model" not in (m or "") for m in errors)


async def test_the_api_names_no_model_provider_or_prompt(
    client: AsyncClient, auth_headers, managed, session: AsyncSession, test_workspace, setting
):
    setting("managed_assistant_temperature", 0.1)
    first = await client.get("/api/agents/default", headers=auth_headers)
    agent = await session.get(Agent, uuid.UUID(first.json()["id"]))
    assert agent is not None
    agent.provider, agent.model, agent.system_prompt = "openai", "row-model", "Row prompt"
    await session.commit()

    body = (await client.get("/api/agents/default", headers=auth_headers)).json()

    assert body["provider"] is None and body["model"] is None
    assert body["connection_id"] is None and body["system_prompt"] == ""
    assert body["temperature"] == 0.1
