"""End-to-end-style executor tests with a scripted LLM and a fake MCP.

These exercise the full agent runtime — turn loop, tool dispatch, message
persistence, usage logging, error classification — without ever hitting a
real LLM or MCP server.

Pattern:
  - `_ScriptedProvider` yields a predetermined sequence of ChatChunks.
  - `_FakeMCP` exposes one synthetic tool and records calls.
  - We patch `_provider_for` and pass our fake MCP into AgentExecutor.
"""
import uuid
from copy import deepcopy
from typing import AsyncIterator
from unittest.mock import patch

import pytest
from sqlalchemy import select
from sqlalchemy.orm.attributes import set_committed_value

from app.agents.mcp.client import MCPRegistry, ToolHandle
from app.agents.models.agent import Agent
from app.agents.models.conversation import Conversation, Message
from app.agents.models.usage import LlmUsage
from app.agents.providers.base import (
    ChatChunk,
    LLMAuthError,
    LLMProvider,
    Usage,
)
from app.agents.runtime.executor import AgentExecutor, ExecutorEvent
from app.agents.services import conversation_service


pytestmark = pytest.mark.asyncio


# --- Fakes -----------------------------------------------------------------


class _ScriptedProvider(LLMProvider):
    """Yields chunks from a list of "turns". Each turn is a list of chunks
    that simulate one model round. The provider iterates turns across
    successive chat_stream() calls."""

    name = "openai"  # match cost-table key for usage tests

    def __init__(self, turns: list[list[ChatChunk]]):
        super().__init__(api_key="x")
        self._turns = list(turns)
        self.requests = []

    async def chat_stream(  # type: ignore[override]
        self, messages, *, model, tools=None, temperature=0.4, max_tokens=None
    ) -> AsyncIterator[ChatChunk]:
        self.requests.append(deepcopy(messages))
        if not self._turns:
            # No more scripted turns — emit a generic finish.
            yield ChatChunk(type="finish", finish_reason="stop")
            return
        turn = self._turns.pop(0)
        for c in turn:
            yield c

    async def embed(self, texts, *, model):
        return [[0.0] * 4 for _ in texts]


class _FakeMCP(MCPRegistry):
    """In-process MCPRegistry that doesn't open any sockets. Discovers a
    single tool and records every call() invocation."""

    def __init__(self, *, tools: list[ToolHandle], canned_result: dict | None = None):
        # Skip parent __init__ so we don't try to construct real clients.
        self._tools = tools
        self._canned = canned_result or {"ok": True, "data": {"items": [{"hello": "world"}]}, "text": "ok"}
        self.calls: list[tuple[str, dict]] = []

    def server_names(self):
        return ["securo"]

    async def discover(self, *, workspace_id=None, user_id, conversation_id=None, agent_id=None):
        return list(self._tools)

    async def call(self, *, wire_name, arguments, workspace_id=None, user_id, conversation_id=None, agent_id=None):
        self.calls.append((wire_name, arguments))
        return self._canned


# --- Helpers --------------------------------------------------------------


def _patch_provider(p: LLMProvider):
    return patch("app.agents.runtime.executor._provider_for", return_value=p)


async def _drain(executor: AgentExecutor, **kwargs) -> list[ExecutorEvent]:
    return [ev async for ev in executor.run(**kwargs)]


# --- Tests ----------------------------------------------------------------


async def test_simple_text_response_no_tools(session, test_user, test_agent: Agent, test_conversation: Conversation):
    """LLM returns a plain answer; no tool calls."""
    provider = _ScriptedProvider([[
        ChatChunk(type="text_delta", text="Hello "),
        ChatChunk(type="text_delta", text="world!"),
        ChatChunk(type="usage", usage=Usage(input_tokens=10, output_tokens=4)),
        ChatChunk(type="finish", finish_reason="stop"),
    ]])

    executor = AgentExecutor(mcp=_FakeMCP(tools=[]))
    with _patch_provider(provider):
        events = await _drain(
            executor,
            session=session,
            agent=test_agent,
            user_id=test_user.id,
            conversation_id=test_conversation.id,
            user_message="hi",
        )

    text_events = [e for e in events if e.type == "text_delta"]
    assert "".join(e.text or "" for e in text_events) == "Hello world!"
    assert events[-1].type == "done"
    assert events[-1].finish_reason == "stop"

    # Persisted: user msg + assistant msg.
    msgs = (await session.execute(
        select(Message).where(Message.conversation_id == test_conversation.id).order_by(Message.ordinal)
    )).scalars().all()
    roles = [m.role for m in msgs]
    assert roles == ["user", "assistant"]
    assert msgs[1].content == "Hello world!"
    assert msgs[1].input_tokens == 10
    assert msgs[1].output_tokens == 4


async def test_usage_row_recorded(session, test_user, test_agent, test_conversation):
    provider = _ScriptedProvider([[
        ChatChunk(type="text_delta", text="ok"),
        ChatChunk(type="usage", usage=Usage(input_tokens=100, output_tokens=20)),
        ChatChunk(type="finish", finish_reason="stop"),
    ]])
    executor = AgentExecutor(mcp=_FakeMCP(tools=[]))
    with _patch_provider(provider):
        await _drain(
            executor,
            session=session,
            agent=test_agent,
            user_id=test_user.id,
            conversation_id=test_conversation.id,
            user_message="hi",
        )
    rows = (await session.execute(
        select(LlmUsage).where(LlmUsage.conversation_id == test_conversation.id)
    )).scalars().all()
    assert len(rows) == 1
    assert rows[0].input_tokens == 100
    assert rows[0].output_tokens == 20
    assert rows[0].provider == "openai"
    # gpt-4o-mini rates: (0.15, 0.60) per 1M.
    assert rows[0].cost_usd is not None
    assert float(rows[0].cost_usd) > 0


@pytest.mark.parametrize("signature", [None, "opaque-signature+/=="])
async def test_tool_call_dispatch_and_result_persisted(session, test_user, test_agent, test_conversation, signature):
    """LLM emits a tool call; executor runs it via fake MCP and feeds the
    result back; second turn returns a plain answer."""
    tools = [ToolHandle(server="securo", name="list_accounts", description="d", parameters={"type": "object"})]
    fake_mcp = _FakeMCP(tools=tools, canned_result={
        "ok": True, "data": {"items": [{"id": "a1", "name": "Checking"}]}, "text": "1 account",
    })

    provider = _ScriptedProvider([
        # Turn 1: emit a tool call.
        [
            ChatChunk(type="tool_call_start", tool_call_id="t1", tool_name="securo__list_accounts"),
            ChatChunk(type="tool_call_args_delta", tool_call_id="t1", args_delta="{}"),
            ChatChunk(type="tool_call_end", tool_call_id="t1", thought_signature=signature),
            ChatChunk(type="usage", usage=Usage(input_tokens=20, output_tokens=5)),
            ChatChunk(type="finish", finish_reason="tool_calls"),
        ],
        # Turn 2: respond with the result.
        [
            ChatChunk(type="text_delta", text="You have 1 account."),
            ChatChunk(type="usage", usage=Usage(input_tokens=30, output_tokens=8)),
            ChatChunk(type="finish", finish_reason="stop"),
        ],
    ])

    executor = AgentExecutor(mcp=fake_mcp)
    with _patch_provider(provider):
        events = await _drain(
            executor,
            session=session,
            agent=test_agent,
            user_id=test_user.id,
            conversation_id=test_conversation.id,
            user_message="how many accounts?",
        )

    # Event stream: tool_call → tool_result → text_delta → done.
    types = [e.type for e in events]
    assert "tool_call" in types
    assert "tool_result" in types
    assert types[-1] == "done"

    # MCP got called with the right wire name.
    assert fake_mcp.calls == [("securo__list_accounts", {})]

    # DB state: user, assistant(turn1, with tool_calls), tool, assistant(turn2, with text).
    msgs = (await session.execute(
        select(Message).where(Message.conversation_id == test_conversation.id).order_by(Message.ordinal)
    )).scalars().all()
    roles = [m.role for m in msgs]
    assert roles == ["user", "assistant", "tool", "assistant"]
    assert msgs[1].tool_calls and msgs[1].tool_calls[0]["name"] == "securo__list_accounts"
    assert msgs[3].content == "You have 1 account."

    # Two usage rows, one per provider call.
    usage_rows = (await session.execute(
        select(LlmUsage).where(LlmUsage.conversation_id == test_conversation.id)
    )).scalars().all()
    assert len(usage_rows) == 2

    saved_call = msgs[1].tool_calls[0]
    if signature is None:
        assert "thought_signature" not in saved_call
    else:
        assert saved_call["thought_signature"] == signature
    replayed = [tc for m in provider.requests[1] for tc in m.tool_calls]
    assert replayed[0].thought_signature == signature

    # Start a separate request so history is reconstructed from persisted JSON.
    session.expire(msgs[1])
    with _patch_provider(provider):
        await _drain(
            executor, session=session, agent=test_agent, user_id=test_user.id,
            conversation_id=test_conversation.id, user_message="thanks",
        )
    restored = [tc for m in provider.requests[2] for tc in m.tool_calls]
    assert restored[0].thought_signature == signature


async def test_provider_auth_error_surfaced_as_friendly_message(
    session, test_user, test_agent, test_conversation
):
    """An LLMAuthError becomes an error event with code=auth, not a 500."""

    class _BoomProvider(LLMProvider):
        name = "openai"

        async def chat_stream(self, *args, **kwargs):  # type: ignore[override]
            raise LLMAuthError("missing key")
            yield  # unreachable, makes this a generator

        async def embed(self, texts, *, model):
            return []

    executor = AgentExecutor(mcp=_FakeMCP(tools=[]))
    with _patch_provider(_BoomProvider()):
        events = await _drain(
            executor,
            session=session,
            agent=test_agent,
            user_id=test_user.id,
            conversation_id=test_conversation.id,
            user_message="hi",
        )

    err = next((e for e in events if e.type == "error"), None)
    assert err is not None
    assert err.error_code == "auth"
    done = next((e for e in events if e.type == "done"), None)
    assert done is not None and done.finish_reason == "error"


async def test_no_model_configured_yields_config_error(session, test_user, test_conversation):
    """An agent without model and without AGENTS_DEFAULT_MODEL should bail
    early with a config error rather than calling the provider."""
    bare_agent = Agent(
        id=uuid.uuid4(),
        user_id=test_user.id,
        name="Bare",
        provider="openai",
        model=None,  # the missing piece
    )
    session.add(bare_agent)
    await session.commit()

    # Reuse the existing conversation but switch its agent to the bare one.
    test_conversation.agent_id = bare_agent.id
    await session.commit()

    executor = AgentExecutor(mcp=_FakeMCP(tools=[]))
    # Provider doesn't matter here — should never be called.
    provider = _ScriptedProvider([])
    with _patch_provider(provider), patch.dict("os.environ", {"AGENTS_DEFAULT_MODEL": ""}, clear=False):
        events = await _drain(
            executor,
            session=session,
            agent=bare_agent,
            user_id=test_user.id,
            conversation_id=test_conversation.id,
            user_message="hi",
        )
    err = next((e for e in events if e.type == "error"), None)
    assert err is not None and err.error_code == "config"


async def test_per_agent_tool_whitelist_filters_discovery(
    session, test_user, test_agent, test_conversation
):
    """If the agent has explicit tool whitelist rows, the executor only
    sends the enabled ones to the LLM."""
    from app.agents.services import agent_service

    # Discover 2 tools, but only enable one.
    tools = [
        ToolHandle(server="securo", name="list_accounts", description="", parameters={"type": "object"}),
        ToolHandle(server="securo", name="list_categories", description="", parameters={"type": "object"}),
    ]
    fake_mcp = _FakeMCP(tools=tools)
    await agent_service.replace_tool_enablement(
        session, test_agent.id,
        [("securo", "list_accounts", True), ("securo", "list_categories", False)],
    )

    captured_tool_names: list[str] = []

    class _Capture(_ScriptedProvider):
        async def chat_stream(self, messages, *, model, tools=None, temperature=0.4, max_tokens=None):
            captured_tool_names.extend([t.name for t in (tools or [])])
            async for c in super().chat_stream(messages, model=model, tools=tools, temperature=temperature, max_tokens=max_tokens):
                yield c

    provider = _Capture([[
        ChatChunk(type="text_delta", text="ok"),
        ChatChunk(type="finish", finish_reason="stop"),
    ]])

    executor = AgentExecutor(mcp=fake_mcp)
    with _patch_provider(provider):
        await _drain(
            executor,
            session=session,
            agent=test_agent,
            user_id=test_user.id,
            conversation_id=test_conversation.id,
            user_message="hi",
        )

    # The runtime's own show_page (ADR 0073) is no server tool: no list filters it.
    assert captured_tool_names == ["securo__list_accounts", "show_page"]


async def test_tool_result_passed_to_llm_in_full(session, test_user, test_agent, test_conversation):
    """Regression: the executor used to truncate the tool result text to
    1500 chars before feeding it back to the model, causing the LLM to
    report "truncated" rows for any list response over a few items.
    The LLM must see the full structured payload."""
    big_items = [{"id": f"id-{i}", "description": f"Transaction number {i}", "amount": i * 10} for i in range(20)]
    fake_mcp = _FakeMCP(
        tools=[ToolHandle(server="securo", name="list_transactions", description="d", parameters={"type": "object"})],
        canned_result={
            "ok": True,
            "data": {"items": big_items, "total": 20},
            "text": "long unused text",
        },
    )

    captured_tool_messages: list[str] = []

    class _Capture(_ScriptedProvider):
        async def chat_stream(self, messages, *, model, tools=None, temperature=0.4, max_tokens=None):
            captured_tool_messages.extend([m.content for m in messages if m.role == "tool"])
            async for c in super().chat_stream(messages, model=model, tools=tools, temperature=temperature, max_tokens=max_tokens):
                yield c

    provider = _Capture([
        # Turn 1: emit a tool call.
        [
            ChatChunk(type="tool_call_start", tool_call_id="t1", tool_name="securo__list_transactions"),
            ChatChunk(type="tool_call_args_delta", tool_call_id="t1", args_delta="{}"),
            ChatChunk(type="tool_call_end", tool_call_id="t1"),
            ChatChunk(type="finish", finish_reason="tool_calls"),
        ],
        # Turn 2: text reply.
        [
            ChatChunk(type="text_delta", text="ok"),
            ChatChunk(type="finish", finish_reason="stop"),
        ],
    ])

    executor = AgentExecutor(mcp=fake_mcp)
    with _patch_provider(provider):
        await _drain(
            executor,
            session=session,
            agent=test_agent,
            user_id=test_user.id,
            conversation_id=test_conversation.id,
            user_message="list me everything",
        )

    assert captured_tool_messages, "executor should have fed a tool message into turn 2"
    last = captured_tool_messages[-1]
    # Every item must appear in the LLM-facing content — no silent truncation.
    for i in range(20):
        assert f"Transaction number {i}" in last, (
            f"item {i} missing from tool message of length {len(last)} — likely truncation regression"
        )


async def test_auto_context_primer_prepended_when_enabled(session, test_user, test_agent, test_conversation, test_account):
    """Captures the system messages the provider sees and verifies the
    primer is the first one when auto_context=True (default), with the
    agent's own system_prompt right after."""
    captured: dict[str, list] = {"system": []}

    class _Capture(_ScriptedProvider):
        async def chat_stream(self, messages, *, model, tools=None, temperature=0.4, max_tokens=None):
            captured["system"] = [m.content for m in messages if m.role == "system"]
            async for c in super().chat_stream(messages, model=model, tools=tools, temperature=temperature, max_tokens=max_tokens):
                yield c

    provider = _Capture([[
        ChatChunk(type="text_delta", text="ok"),
        ChatChunk(type="finish", finish_reason="stop"),
    ]])
    executor = AgentExecutor(mcp=_FakeMCP(tools=[]))
    test_agent.auto_context = True
    test_agent.system_prompt = "You are helpful."
    await session.commit()

    with _patch_provider(provider):
        await _drain(
            executor,
            session=session,
            agent=test_agent,
            user_id=test_user.id,
            conversation_id=test_conversation.id,
            user_message="hi",
        )
    sys_msgs = captured["system"]
    # Stack: guardrail [0] + identity primer [1] + agent system_prompt [2] + auto-context [3]
    # + the app's pages [4] (a web conversation, ADR 0073).
    assert len(sys_msgs) == 6, f"expected guardrail + identity + agent prompt + auto-context + pages + language, got {len(sys_msgs)}"
    assert "never by copying the English text" in sys_msgs[-1]  # language rule closes (ADR 0084)
    assert "show_page" in sys_msgs[4]
    assert "Runtime rules" in sys_msgs[0]
    assert "propose_" in sys_msgs[0]
    assert "Securo" in sys_msgs[1]            # identity primer mentions the product
    assert sys_msgs[2] == "You are helpful."
    assert "Context for this conversation" in sys_msgs[3]
    assert "test@example.com" in sys_msgs[3]  # uses test_user fixture's email
    assert "Conta Corrente" in sys_msgs[3]    # account name from fixture


async def test_auto_context_primer_skipped_when_disabled(session, test_user, test_agent, test_conversation):
    captured: dict[str, list] = {"system": []}

    class _Capture(_ScriptedProvider):
        async def chat_stream(self, messages, *, model, tools=None, temperature=0.4, max_tokens=None):
            captured["system"] = [m.content for m in messages if m.role == "system"]
            async for c in super().chat_stream(messages, model=model, tools=tools, temperature=temperature, max_tokens=max_tokens):
                yield c

    provider = _Capture([[
        ChatChunk(type="text_delta", text="ok"),
        ChatChunk(type="finish", finish_reason="stop"),
    ]])
    executor = AgentExecutor(mcp=_FakeMCP(tools=[]))
    test_agent.auto_context = False
    test_agent.system_prompt = "Just the agent prompt."
    await session.commit()

    with _patch_provider(provider):
        await _drain(
            executor,
            session=session,
            agent=test_agent,
            user_id=test_user.id,
            conversation_id=test_conversation.id,
            user_message="hi",
        )
    sys_msgs = captured["system"]
    # Guardrail [0] + identity [1] + agent prompt [2] + pages [3]; no auto-context primer.
    assert len(sys_msgs) == 5
    assert "never by copying the English text" in sys_msgs[-1]  # language rule closes (ADR 0084)
    assert "Runtime rules" in sys_msgs[0]
    assert "Securo" in sys_msgs[1]
    assert sys_msgs[2] == "Just the agent prompt."


async def test_runtime_guardrail_always_present_even_with_no_agent_prompt(session, test_user, test_agent, test_conversation):
    """Even when the user gave their agent no system_prompt and disabled
    auto_context, the runtime guardrail must still be there."""
    captured: dict[str, list] = {"system": []}

    class _Capture(_ScriptedProvider):
        async def chat_stream(self, messages, *, model, tools=None, temperature=0.4, max_tokens=None):
            captured["system"] = [m.content for m in messages if m.role == "system"]
            async for c in super().chat_stream(messages, model=model, tools=tools, temperature=temperature, max_tokens=max_tokens):
                yield c

    provider = _Capture([[ChatChunk(type="text_delta", text="ok"), ChatChunk(type="finish", finish_reason="stop")]])
    executor = AgentExecutor(mcp=_FakeMCP(tools=[]))
    test_agent.auto_context = False
    test_agent.system_prompt = ""
    await session.commit()

    with _patch_provider(provider):
        await _drain(
            executor, session=session, agent=test_agent,
            user_id=test_user.id, conversation_id=test_conversation.id,
            user_message="hi",
        )
    sys_msgs = captured["system"]
    # Guardrail [0] + identity primer [1] are the irreducible minimum,
    # always present even when the user gave no system_prompt and turned
    # auto-context off; a web conversation adds the app's pages [2].
    assert len(sys_msgs) == 4
    assert "never by copying the English text" in sys_msgs[-1]  # language rule closes (ADR 0084)
    assert "Runtime rules" in sys_msgs[0]
    assert "propose_" in sys_msgs[0]
    assert "Securo" in sys_msgs[1]


async def test_max_iterations_terminates_runaway_agent(session, test_user, test_agent, test_conversation):
    """If the LLM keeps emitting tool calls forever, executor stops at
    MAX_ITERS and emits a max_iterations error."""
    tools = [ToolHandle(server="securo", name="loop_tool", description="", parameters={"type": "object"})]
    fake_mcp = _FakeMCP(tools=tools)

    # Same tool-call turn repeated indefinitely.
    def _looping_turn():
        return [
            ChatChunk(type="tool_call_start", tool_call_id=f"t{uuid.uuid4().hex[:6]}", tool_name="securo__loop_tool"),
            ChatChunk(type="tool_call_args_delta", tool_call_id="t1", args_delta="{}"),
            ChatChunk(type="tool_call_end", tool_call_id="t1"),
            ChatChunk(type="finish", finish_reason="tool_calls"),
        ]

    provider = _ScriptedProvider([_looping_turn() for _ in range(20)])
    executor = AgentExecutor(mcp=fake_mcp)
    with _patch_provider(provider):
        events = await _drain(
            executor,
            session=session,
            agent=test_agent,
            user_id=test_user.id,
            conversation_id=test_conversation.id,
            user_message="loop forever",
        )

    err = next((e for e in events if e.type == "error"), None)
    done = next((e for e in events if e.type == "done"), None)
    assert err is not None and err.error_code == "max_iterations"
    assert done is not None and done.finish_reason == "max_iterations"


async def test_history_window_never_opens_on_an_orphaned_tool_result(
    session, test_user, test_agent, test_conversation,
):
    """A turn with parallel tool calls has an odd number of rows, so the
    history window can start on a tool result whose assistant call was cut
    off. Providers reject that, so the replay must start at a user message."""
    test_agent.max_history_messages = 3  # window of 3 * 2 + 2 = 8 rows
    await session.commit()

    async def add(role, content="", **kw):
        await conversation_service.append_message(
            session, conversation_id=test_conversation.id, role=role, content=content, **kw,
        )

    await add("user", "q0")
    await add("assistant", tool_calls=[
        {"id": "c1", "name": "securo__list_accounts", "arguments": {}},
        {"id": "c2", "name": "securo__list_budgets", "arguments": {}},
    ])
    await add("tool", "{}", tool_result={"tool_call_id": "c1"})
    await add("tool", "{}", tool_result={"tool_call_id": "c2"})
    await add("assistant", "a0")
    for i in (1, 2):
        await add("user", f"q{i}")
        await add("assistant", f"a{i}")

    provider = _ScriptedProvider([[
        ChatChunk(type="text_delta", text="ok"),
        ChatChunk(type="finish", finish_reason="stop"),
    ]])
    with _patch_provider(provider):
        await _drain(
            AgentExecutor(mcp=_FakeMCP(tools=[])),
            session=session,
            agent=test_agent,
            user_id=test_user.id,
            conversation_id=test_conversation.id,
            user_message="new question",
        )

    replayed = [m for m in provider.requests[0] if m.role != "system"]
    assert [(m.role, m.content) for m in replayed] == [
        ("user", "q1"), ("assistant", "a1"),
        ("user", "q2"), ("assistant", "a2"),
        ("user", "new question"),
    ]


async def test_provider_receives_stable_conversation_session_id(
    session, test_user, test_agent: Agent, test_conversation: Conversation
):
    """The executor hands the provider the conversation id, so backends
    that route on a per-conversation session id can send it as a header."""
    provider = _ScriptedProvider([[
        ChatChunk(type="text_delta", text="ok"),
        ChatChunk(type="finish", finish_reason="stop"),
    ]])
    with _patch_provider(provider):
        await _drain(
            AgentExecutor(mcp=_FakeMCP(tools=[])),
            session=session,
            agent=test_agent,
            user_id=test_user.id,
            conversation_id=test_conversation.id,
            user_message="hi",
        )
    assert provider.session_id == str(test_conversation.id)


# --- Tool access: the agent's list is enforced on calls, not only on what
# --- the model is shown.


def _calls_tool(name: str, args: str = "{}") -> list[list[ChatChunk]]:
    return [
        [
            ChatChunk(type="tool_call_start", tool_call_id="t1", tool_name=name),
            ChatChunk(type="tool_call_args_delta", tool_call_id="t1", args_delta=args),
            ChatChunk(type="tool_call_end", tool_call_id="t1"),
            ChatChunk(type="finish", finish_reason="tool_calls"),
        ],
        [ChatChunk(type="text_delta", text="done"), ChatChunk(type="finish", finish_reason="stop")],
    ]


def _handles(*names: str) -> list[ToolHandle]:
    return [ToolHandle(server="securo", name=n, description="", parameters={"type": "object"}) for n in names]


async def _run(session, test_user, agent, conversation, mcp, tool_name, args="{}"):
    provider = _ScriptedProvider(_calls_tool(tool_name, args))
    with _patch_provider(provider):
        return await _drain(
            AgentExecutor(mcp=mcp), session=session, agent=agent, user_id=test_user.id,
            conversation_id=conversation.id, user_message="go",
        )


@pytest.mark.parametrize("args", ['{"months":12}{}', '{"months":'])
async def test_tool_is_not_called_with_arguments_that_are_not_one_object(
    session, test_user, test_agent, test_conversation, args
):
    """Two glued calls (#1318) or a cut-off object used to reach the tool as
    `{"_raw": ...}` and fail inside it. The model gets the reason instead."""
    from app.agents.services import agent_service

    await agent_service.replace_tool_enablement(session, test_agent.id, [("securo", "list_accounts", True)])
    mcp = _FakeMCP(tools=_handles("list_accounts"))
    await _run(session, test_user, test_agent, test_conversation, mcp, "securo__list_accounts", args)

    assert mcp.calls == []
    rows = (await session.execute(
        select(Message).where(Message.conversation_id == test_conversation.id, Message.role == "tool")
    )).scalars().all()
    assert len(rows) == 1
    assert rows[0].tool_result["ok"] is False
    assert "must be one JSON object" in rows[0].content


@pytest.mark.parametrize("name", ["securo__delete_account", "delete_account"])
async def test_disabled_tool_is_not_called_even_if_the_model_names_it(
    session, test_user, test_agent, test_conversation, name
):
    from app.agents.services import agent_service

    await agent_service.replace_tool_enablement(
        session, test_agent.id,
        [("securo", "list_accounts", True), ("securo", "delete_account", False)],
    )
    mcp = _FakeMCP(tools=_handles("list_accounts", "delete_account"))
    events = await _run(session, test_user, test_agent, test_conversation, mcp, name)

    assert mcp.calls == []
    result = next(e for e in events if e.type == "tool_result")
    assert result.tool_result["ok"] is False


async def test_bare_tool_name_resolves_to_the_announced_tool(
    session, test_user, test_agent, test_conversation
):
    from app.agents.services import agent_service

    await agent_service.replace_tool_enablement(session, test_agent.id, [("securo", "list_accounts", True)])
    mcp = _FakeMCP(tools=_handles("list_accounts"))
    await _run(session, test_user, test_agent, test_conversation, mcp, "list_accounts")
    assert mcp.calls == [("securo__list_accounts", {})]


async def test_agent_created_with_no_tools_cannot_call_any(
    session, test_user, test_workspace, test_conversation
):
    from app.agents.schemas.agent import AgentCreate
    from app.agents.services import agent_service

    agent = await agent_service.create_agent(
        session, test_workspace.id, test_user.id,
        AgentCreate(name="No tools", model="gpt-4o-mini", tools=[]),
        discovered=[("securo", "list_accounts")],
    )
    test_conversation.agent_id = agent.id
    await session.commit()
    mcp = _FakeMCP(tools=_handles("list_accounts"))
    await _run(session, test_user, agent, test_conversation, mcp, "securo__list_accounts")
    assert mcp.calls == []


async def test_tool_added_after_creation_is_not_callable(
    session, test_user, test_workspace, test_conversation
):
    from app.agents.schemas.agent import AgentCreate
    from app.agents.services import agent_service

    agent = await agent_service.create_agent(
        session, test_workspace.id, test_user.id,
        AgentCreate(name="Early", model="gpt-4o-mini"),
        discovered=[("securo", "list_accounts")],
    )
    test_conversation.agent_id = agent.id
    await session.commit()
    mcp = _FakeMCP(tools=_handles("list_accounts", "delete_account"))
    await _run(session, test_user, agent, test_conversation, mcp, "securo__delete_account")
    assert mcp.calls == []
    assert await agent_service.allowed_tool_pairs(session, agent.id) == {("securo", "list_accounts")}


async def test_agent_without_a_tool_list_keeps_every_tool(
    session, test_user, test_agent, test_conversation
):
    """Agents from before tool lists were explicit (the migration leaves
    them uninitialized) get every tool they could already use recorded on
    their first turn."""
    from app.agents.services import agent_service

    assert test_agent.tools_initialized is False
    mcp = _FakeMCP(tools=_handles("list_accounts", "list_budgets"))
    await _run(session, test_user, test_agent, test_conversation, mcp, "securo__list_budgets")

    assert mcp.calls == [("securo__list_budgets", {})]
    assert test_agent.tools_initialized is True
    assert await agent_service.allowed_tool_pairs(session, test_agent.id) == {
        ("securo", "list_accounts"), ("securo", "list_budgets"),
    }


async def test_partial_discovery_is_not_recorded_as_the_tool_list(
    session, test_user, test_agent, test_conversation
):
    """With a server down, an uninitialized agent still runs with what was
    found, but nothing is written: the missing server's tools come back
    enabled once it answers."""
    from app.agents.services import agent_service

    mcp = _FakeMCP(tools=_handles("list_accounts"))
    mcp.unreachable = ("other",)
    await _run(session, test_user, test_agent, test_conversation, mcp, "securo__list_accounts")

    assert mcp.calls == [("securo__list_accounts", {})]
    assert test_agent.tools_initialized is False
    assert await agent_service.allowed_tool_pairs(session, test_agent.id) == set()


async def test_initialization_seen_late_keeps_the_saved_list(session, test_user, test_agent):
    """Two requests can discover at once, or the owner can save a list while
    a turn is discovering. A request that still sees the agent as
    uninitialized must not add rows over the list already written, nor fail
    on rows that already exist."""
    from sqlalchemy import update

    from app.agents.services import agent_service

    assert test_agent.tools_initialized is False
    # The owner saves a list in another request; this request's copy of the
    # agent still says uninitialized.
    await session.execute(
        update(Agent).where(Agent.id == test_agent.id).values(tools_initialized=True)
        .execution_options(synchronize_session=False)
    )
    await session.commit()
    await agent_service.replace_tool_enablement(
        session, test_agent.id, [("securo", "list_accounts", False)]
    )
    # The stale copy: what this request loaded, without a pending write.
    set_committed_value(test_agent, "tools_initialized", False)

    await agent_service.initialize_tools(
        session, test_agent, [("securo", "list_accounts"), ("securo", "list_budgets")]
    )

    assert test_agent.tools_initialized is True
    rows = {(r.server, r.tool_name, r.enabled) for r in await agent_service.list_tools(session, test_agent.id)}
    assert rows == {("securo", "list_accounts", False)}


async def test_initialization_runs_once(session, test_user, test_agent):
    from app.agents.services import agent_service

    await agent_service.initialize_tools(session, test_agent, [("securo", "list_accounts")])
    # A second request with a stale copy, without a pending write.
    set_committed_value(test_agent, "tools_initialized", False)
    await agent_service.initialize_tools(
        session, test_agent, [("securo", "list_accounts"), ("securo", "list_budgets")]
    )

    assert await agent_service.allowed_tool_pairs(session, test_agent.id) == {("securo", "list_accounts")}


async def test_losing_the_initialization_claim_ends_the_transaction(session, test_user, test_agent):
    """hold_active locks the workspace row until the transaction ends. A
    request that loses the claim must end it before returning: the executor
    goes on to stream the model's answer, and a suspension would wait on the
    lock all that time."""
    from app.agents.services import agent_service

    await agent_service.initialize_tools(session, test_agent, [("securo", "list_accounts")])
    # A second request with a stale copy, without a pending write.
    set_committed_value(test_agent, "tools_initialized", False)
    await session.execute(select(Agent.id).where(Agent.id == test_agent.id))
    claim_transaction = session.sync_session.get_transaction()
    assert claim_transaction is not None and claim_transaction.is_active

    await agent_service.initialize_tools(
        session, test_agent, [("securo", "list_accounts"), ("securo", "list_budgets")]
    )

    assert not claim_transaction.is_active
    assert test_agent.tools_initialized is True
    assert await agent_service.allowed_tool_pairs(session, test_agent.id) == {("securo", "list_accounts")}


async def test_tool_list_records_a_server_named_by_a_long_url(session, test_user, test_agent):
    """An extra server registered without an alias is named by its URL."""
    from app.agents.services import agent_service

    server = "https://mcp.example.com/" + "a" * 100 + "/mcp"
    await agent_service.initialize_tools(session, test_agent, [(server, "ping")])

    assert await agent_service.allowed_tool_pairs(session, test_agent.id) == {(server, "ping")}


async def test_the_prompt_offers_a_breakdown_and_no_pie():
    # Securo draws no pies (#2403): the parts of a total are a breakdown, drawn
    # as ranked bars. The chat still draws a pie from a chat saved before.
    from app.agents.runtime.executor import _RUNTIME_GUARDRAIL

    assert "line | bar | area | breakdown" in _RUNTIME_GUARDRAIL
    assert '{"type":"breakdown","data":[{"name":"Food","value":500}' in _RUNTIME_GUARDRAIL
    assert '"type":"pie"' not in _RUNTIME_GUARDRAIL
    assert "| pie" not in _RUNTIME_GUARDRAIL
