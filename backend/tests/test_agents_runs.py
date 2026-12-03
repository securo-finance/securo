"""Agent runs outlive the request that started them (ADR 0068)."""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agents.runtime import runs
from app.agents.runtime.executor import ExecutorEvent

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _quick_follow(monkeypatch):
    # A follower checks on the run after this long without an event.
    monkeypatch.setattr(runs, "FOLLOW_BLOCK_MS", 50)


def _events(*texts: str, gate: asyncio.Event | None = None, forever: bool = False):
    async def execute():
        if gate is not None:
            await gate.wait()
        for text in texts:
            yield ExecutorEvent(type="text_delta", text=text)
        while forever:
            await asyncio.sleep(0.01)
        yield ExecutorEvent(type="done", finish_reason="stop")

    return execute


async def _start(execute, *, conversation_id=None, workspace_id=None):
    return await runs.start_run(
        conversation_id=conversation_id or uuid.uuid4(),
        workspace_id=workspace_id or uuid.uuid4(),
        user_id=uuid.uuid4(),
        trigger="chat",
        execute=execute,
    )


async def _until(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if await predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached")


async def _status(run_id):
    return (await runs.run_info(run_id) or {}).get("status")


async def _collect(run_id, after=None):
    return [p async for _, p in runs.follow(run_id, after)]


async def test_a_run_finishes_without_anyone_following_it():
    conv = uuid.uuid4()
    run_id = await _start(_events("Hello ", "there"), conversation_id=conv)
    await _until(lambda: _done(run_id))
    assert await runs.active_run(conv) is None

    events = await _collect(run_id)
    assert [e["type"] for e in events] == ["conversation", "run", "text_delta", "text_delta", "done"]
    assert "".join(e.get("text", "") for e in events) == "Hello there"


async def _done(run_id):
    return await _status(run_id) == "done"


async def test_a_follower_can_pick_up_after_the_last_event_it_saw():
    run_id = await _start(_events("a", "b", "c"))
    await _until(lambda: _done(run_id))
    seen = [(i, p) async for i, p in runs.follow(run_id)]
    third_id = seen[2][0]
    rest = await _collect(run_id, after=third_id)
    assert [e.get("text") for e in rest if e["type"] == "text_delta"] == ["b", "c"]


async def test_one_run_at_a_time_per_conversation():
    conv = uuid.uuid4()
    gate = asyncio.Event()
    first = await _start(_events("x", gate=gate), conversation_id=conv)
    going = await runs.active_run(conv)
    assert going is not None and going["run_id"] == first
    with pytest.raises(runs.RunAlreadyGoing):
        await _start(_events("y"), conversation_id=conv)
    gate.set()
    await _until(lambda: _done(first))
    # Ended: the conversation takes a new message.
    second = await _start(_events("y"), conversation_id=conv)
    await _until(lambda: _done(second))


async def test_a_stop_ends_the_run_as_cancelled(monkeypatch):
    monkeypatch.setattr(runs, "HEARTBEAT_SECONDS", 0.01)
    conv = uuid.uuid4()
    run_id = await _start(_events("working", forever=True), conversation_id=conv)
    await runs.request_cancel(run_id)
    await _until(lambda: _is(run_id, "cancelled"))
    events = await _collect(run_id)
    assert events[-2] == {"type": "error", "error_code": "cancelled", "error_message": runs.RUN_CANCELLED}
    assert events[-1] == {"type": "done", "finish_reason": "cancelled"}
    assert await runs.active_run(conv) is None


async def _is(run_id, status):
    return await _status(run_id) == status


async def test_a_run_that_lost_its_process_reads_as_interrupted():
    from app.core.redis import get_redis

    r = await get_redis()
    run_id = str(uuid.uuid4())
    await r.hset(f"agentrun:{run_id}", mapping={
        "workspace_id": str(uuid.uuid4()), "status": "running", "heartbeat": str(time.time() - 120),
    })
    assert await _status(run_id) == "interrupted"
    events = await _collect(run_id)
    assert events[-2]["error_code"] == "interrupted"
    assert events[-1] == {"type": "done", "finish_reason": "interrupted"}


async def test_a_failing_run_ends_with_a_plain_error():
    async def execute():
        raise RuntimeError("SELECT secret FROM somewhere")
        yield  # an async generator

    run_id = await _start(execute)
    await _until(lambda: _is(run_id, "failed"))
    events = await _collect(run_id)
    assert {"type": "error", "error_code": "unknown", "error_message": runs.CHAT_FAILED} in events
    assert "secret" not in json.dumps(events)


# --- HTTP ------------------------------------------------------------------


def _chat_patches(run):
    agent = MagicMock()
    agent.is_managed = False
    conv = MagicMock(id=uuid.uuid4(), agent_id=None)
    return conv, [
        patch("app.agents.api.chat.agent_service.get_agent", AsyncMock(return_value=agent)),
        patch("app.agents.api.chat.managed_assistant.refuse_other_agents_on_managed_instance"),
        patch("app.agents.api.chat.uses_instance_connection", AsyncMock(return_value=False)),
        patch("app.agents.api.chat.quota_service.check_assistant_message", AsyncMock()),
        patch("app.agents.api.chat.conversation_service.create_conversation", AsyncMock(return_value=conv)),
        patch("app.agents.runtime.runs.AgentExecutor.run", run),
    ]


async def test_the_chat_answers_with_the_run_and_refuses_a_second_message(client, auth_headers):
    gate = asyncio.Event()

    async def run(self, **kwargs):
        await gate.wait()
        yield ExecutorEvent(type="text_delta", text="Hi")
        yield ExecutorEvent(type="done", finish_reason="stop")

    conv, patches = _chat_patches(run)
    for p in patches:
        p.start()
    try:
        # The first message's stream is not read: as if the browser left.
        first = asyncio.create_task(client.post(
            f"/api/agents/{uuid.uuid4()}/chat", json={"content": "hello"}, headers=auth_headers,
        ))
        await _until(lambda: _has_run(conv.id))
        second = await client.post(
            f"/api/agents/{uuid.uuid4()}/chat", json={"content": "again"}, headers=auth_headers,
        )
        assert second.status_code == 409
        assert second.json()["detail"] == "The agent is still answering in this conversation"
        gate.set()
        resp = await first
    finally:
        for p in patches:
            p.stop()
    assert resp.status_code == 200
    assert "event: run" in resp.text and "event: done" in resp.text
    assert '"text": "Hi"' in resp.text


async def _has_run(conv_id):
    return await runs.active_run(conv_id) is not None


async def test_another_workspace_cannot_follow_or_stop_a_run(client, auth_headers):
    run_id = await _start(_events("private"), workspace_id=uuid.uuid4())
    assert (await client.get(f"/api/agents/runs/{run_id}/events", headers=auth_headers)).status_code == 404
    assert (await client.post(f"/api/agents/runs/{run_id}/cancel", headers=auth_headers)).status_code == 404


async def test_a_run_in_the_workspace_is_followed_and_reported(
    client, auth_headers, test_workspace, session, test_user, test_agent,
):
    from app.agents.services import conversation_service

    conv = await conversation_service.create_conversation(
        session, workspace_id=test_workspace.id, user_id=test_user.id, agent_id=test_agent.id, channel="web",
    )
    gate = asyncio.Event()
    run_id = await _start(_events("shared", gate=gate), conversation_id=conv.id, workspace_id=test_workspace.id)

    going = await client.get(f"/api/agents/conversations/{conv.id}/run", headers=auth_headers)
    assert going.json() == {"run_id": run_id, "status": "running"}

    gate.set()
    followed = await client.get(f"/api/agents/runs/{run_id}/events", headers=auth_headers)
    assert followed.status_code == 200
    assert '"text": "shared"' in followed.text
    assert followed.text.startswith("id: ")

    await _until(lambda: _done(run_id))
    ended = await client.get(f"/api/agents/conversations/{conv.id}/run", headers=auth_headers)
    assert ended.json() == {"run_id": None, "status": None}


async def test_a_failed_read_is_retried_not_dropped(monkeypatch, _mock_redis):
    from redis.exceptions import TimeoutError as RedisTimeoutError

    run_id = await _start(_events("still here"))
    await _until(lambda: _done(run_id))
    r = _mock_redis
    real = r.xread.side_effect
    calls = {"n": 0}

    async def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RedisTimeoutError("Timeout reading from redis")
        return await real(*args, **kwargs)

    monkeypatch.setattr(runs.asyncio, "sleep", _no_sleep)
    r.xread.side_effect = flaky
    events = await _collect(run_id)
    assert any(e.get("text") == "still here" for e in events)
    assert events[-1]["type"] == "done"


async def _no_sleep(_seconds):
    return None
