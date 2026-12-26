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


async def test_what_a_run_is_doing_is_listed_for_its_person_only(client, auth_headers, test_user, test_workspace):
    gate = asyncio.Event()

    async def execute():
        yield ExecutorEvent(type="tool_call", tool_name="securo__list_transactions", tool_args={})
        await gate.wait()
        yield ExecutorEvent(type="text_delta", text="Here")
        yield ExecutorEvent(type="done", finish_reason="stop")

    run_id = await runs.start_run(
        conversation_id=uuid.uuid4(), workspace_id=test_workspace.id, user_id=test_user.id,
        trigger="chat", execute=execute, label="Weekend spending?",
    )
    # Someone else's run in the same workspace is not listed.
    await _start(_events("theirs", gate=asyncio.Event()), workspace_id=test_workspace.id)

    async def doing(what):
        items = (await client.get("/api/agents/runs/active", headers=auth_headers)).json()["items"]
        return len(items) == 1 and items[0]["activity"] == what

    await _until(lambda: doing("tool:securo__list_transactions"))
    items = (await client.get("/api/agents/runs/active", headers=auth_headers)).json()["items"]
    assert items[0]["run_id"] == run_id and items[0]["label"] == "Weekend spending?"

    gate.set()
    await _until(lambda: _done(run_id))
    assert (await client.get("/api/agents/runs/active", headers=auth_headers)).json()["items"] == []


async def test_activity_follows_the_events():
    assert runs.activity_of(ExecutorEvent(type="text_delta", text="x")) == "writing"
    assert runs.activity_of(ExecutorEvent(type="tool_call", tool_name="t", tool_args={})) == "tool:t"
    assert runs.activity_of(ExecutorEvent(type="tool_result", tool_name="t")) == "thinking"
    assert runs.activity_of(ExecutorEvent(type="done")) is None


# --- unread answers ----------------------------------------------------------


async def _conversation_with_answer(session, test_workspace, test_user, test_agent):
    from app.agents.services import conversation_service

    conv = await conversation_service.create_conversation(
        session, workspace_id=test_workspace.id, user_id=test_user.id, agent_id=test_agent.id, channel="web",
    )
    await conversation_service.append_message(session, conversation_id=conv.id, role="user", content="Weekend?")
    await conversation_service.append_message(session, conversation_id=conv.id, role="assistant", content="Mostly food.")
    return conv


async def test_an_answer_not_seen_yet_is_unread_until_the_chat_shows_it(
    client, auth_headers, session, test_workspace, test_user, test_agent,
):
    conv = await _conversation_with_answer(session, test_workspace, test_user, test_agent)
    unread = (await client.get("/api/agents/conversations/unread", headers=auth_headers)).json()
    assert unread["count"] == 1
    assert unread["items"][0]["conversation_id"] == str(conv.id)

    r = await client.post(f"/api/agents/conversations/{conv.id}/read", headers=auth_headers)
    assert r.status_code == 204
    assert (await client.get("/api/agents/conversations/unread", headers=auth_headers)).json()["count"] == 0


async def test_reading_counts_only_up_to_the_answer_shown(
    client, auth_headers, session, test_workspace, test_user, test_agent,
):
    from app.agents.services import conversation_service

    conv = await _conversation_with_answer(session, test_workspace, test_user, test_agent)
    shown = (await conversation_service.list_messages(session, conv.id))[-1]
    # Another browser finishes a second answer before this one's receipt lands.
    await conversation_service.append_message(session, conversation_id=conv.id, role="user", content="And food?")
    await conversation_service.append_message(session, conversation_id=conv.id, role="assistant", content="Mostly lunch.")

    r = await client.post(f"/api/agents/conversations/{conv.id}/read", json={"through": str(shown.id)}, headers=auth_headers)
    assert r.status_code == 204
    assert (await client.get("/api/agents/conversations/unread", headers=auth_headers)).json()["count"] == 1

    # A late receipt for an earlier message does not move the mark back.
    first = (await conversation_service.list_messages(session, conv.id))[0]
    newest = (await conversation_service.list_messages(session, conv.id))[-1]
    await client.post(f"/api/agents/conversations/{conv.id}/read", json={"through": str(newest.id)}, headers=auth_headers)
    await client.post(f"/api/agents/conversations/{conv.id}/read", json={"through": str(first.id)}, headers=auth_headers)
    assert (await client.get("/api/agents/conversations/unread", headers=auth_headers)).json()["count"] == 0

    # A message of another conversation is refused.
    r = await client.post(f"/api/agents/conversations/{conv.id}/read", json={"through": str(uuid.uuid4())}, headers=auth_headers)
    assert r.status_code == 404


async def test_an_answer_still_being_written_is_working_not_unread(
    client, auth_headers, session, test_workspace, test_user, test_agent,
):
    conv = await _conversation_with_answer(session, test_workspace, test_user, test_agent)
    gate = asyncio.Event()
    run_id = await runs.start_run(
        conversation_id=conv.id, workspace_id=test_workspace.id, user_id=test_user.id,
        trigger="chat", execute=_events("more", gate=gate),
    )
    assert (await client.get("/api/agents/conversations/unread", headers=auth_headers)).json()["count"] == 0
    gate.set()
    await _until(lambda: _done(run_id))
    assert (await client.get("/api/agents/conversations/unread", headers=auth_headers)).json()["count"] == 1


async def test_only_the_owner_reading_counts(
    client, auth_headers, viewer_auth_headers, session, test_workspace, test_user, test_agent,
):
    conv = await _conversation_with_answer(session, test_workspace, test_user, test_agent)
    # Another member opening it marks nothing, and has nothing unread of it.
    assert (await client.post(f"/api/agents/conversations/{conv.id}/read", headers=viewer_auth_headers)).status_code == 204
    assert (await client.get("/api/agents/conversations/unread", headers=viewer_auth_headers)).json()["count"] == 0
    assert (await client.get("/api/agents/conversations/unread", headers=auth_headers)).json()["count"] == 1


# --- review hardening ----------------------------------------------------------


async def test_two_sends_at_once_start_one_run():
    conv = uuid.uuid4()
    gate = asyncio.Event()
    results = await asyncio.gather(
        _start(_events("a", gate=gate), conversation_id=conv),
        _start(_events("b", gate=gate), conversation_id=conv),
        return_exceptions=True,
    )
    started = [r for r in results if isinstance(r, str)]
    refused = [r for r in results if isinstance(r, runs.RunAlreadyGoing)]
    assert len(started) == 1 and len(refused) == 1
    going = await runs.active_run(conv)
    assert going is not None and going["run_id"] == started[0]
    gate.set()
    await _until(lambda: _done(started[0]))


async def test_a_malformed_cursor_is_refused_up_front(client, auth_headers, test_workspace):
    run_id = await _start(_events("x"), workspace_id=test_workspace.id)
    r = await client.get(f"/api/agents/runs/{run_id}/events?after=garbage", headers=auth_headers)
    assert r.status_code == 422
    r = await client.get(f"/api/agents/runs/{run_id}/events?after=\u0661\u0662\u0663", headers=auth_headers)
    assert r.status_code == 422
    too_big = 2**64
    r = await client.get(f"/api/agents/runs/{run_id}/events?after={too_big}-0", headers=auth_headers)
    assert r.status_code == 422


async def test_stop_still_works_after_a_redis_hiccup_in_the_heartbeat(monkeypatch, _mock_redis):
    monkeypatch.setattr(runs, "HEARTBEAT_SECONDS", 0.01)
    real = _mock_redis.hset.side_effect
    calls = {"n": 0}

    async def flaky_hset(key, field=None, value=None, mapping=None):
        if field == "heartbeat":
            calls["n"] += 1
            if calls["n"] == 1:
                raise ConnectionError("redis went away")
        return await real(key, field, value, mapping)

    _mock_redis.hset.side_effect = flaky_hset
    run_id = await _start(_events("working", forever=True))
    await _until(lambda: _beats(calls))
    await runs.request_cancel(run_id)
    await _until(lambda: _is(run_id, "cancelled"))


async def _beats(calls):
    return calls["n"] >= 2


async def test_the_run_session_carries_the_requests_row_security_scope(monkeypatch):
    bound = []

    async def fake_bind(session, workspace_id, user_id=None):
        bound.append((workspace_id, user_id))

    monkeypatch.setattr("app.core.row_security.bind_workspace", fake_bind)
    monkeypatch.setattr("app.agents.services.agent_service.get_agent", AsyncMock(return_value=None))
    ws, user = uuid.uuid4(), uuid.uuid4()
    execute = runs.chat_executor(
        agent_id=uuid.uuid4(), workspace_id=ws, user_id=user, conversation_id=uuid.uuid4(),
        user_message="hi", channel="web", page_context=None, instance_llm=False, attachments=None,
        bind_user_id=user,
    )
    events = [e async for e in execute()]
    assert bound == [(ws, user)]
    assert events[0].error_code == "not_found"


async def test_a_send_racing_the_claim_finds_the_live_run_and_is_refused(_mock_redis):
    """The record exists before the claim, so a rival that overwrote nothing
    still sees a live run and is refused, and leaves no record behind."""
    conv = uuid.uuid4()
    gate = asyncio.Event()
    first = await _start(_events("a", gate=gate), conversation_id=conv)
    with pytest.raises(runs.RunAlreadyGoing):
        await _start(_events("b"), conversation_id=conv)
    store = _mock_redis.hgetall.side_effect.__self__
    records = [k for k in store.hashes if k.startswith("agentrun:")]
    assert records == [f"agentrun:{first}"]
    gate.set()
    await _until(lambda: _done(first))


async def test_a_run_that_cannot_beat_stops_before_it_looks_gone(monkeypatch, _mock_redis):
    monkeypatch.setattr(runs, "HEARTBEAT_SECONDS", 0.01)
    monkeypatch.setattr(runs, "LOST_AFTER_SECONDS", 0.05)
    real = _mock_redis.hset.side_effect

    async def no_beats(key, field=None, value=None, mapping=None):
        if field == "heartbeat":
            raise ConnectionError("redis went away")
        return await real(key, field, value, mapping)

    _mock_redis.hset.side_effect = no_beats
    run_id = await _start(_events("working", forever=True))
    await _until(lambda: _is(run_id, "interrupted"))


async def test_two_sends_over_a_stale_marker_start_one_run(_mock_redis, monkeypatch):
    """A marker left by a run that lost its process: two sends both find it
    stale, and only one may take it over."""
    conv = uuid.uuid4()
    await _mock_redis.set(runs._conv(str(conv)), "dead-run")
    real_active = runs.active_run

    async def slow_active(conversation_id):
        # Both sends have looked and found the marker stale before either
        # acts on it: the window where an unconditional overwrite let both in.
        found = await real_active(conversation_id)
        await asyncio.sleep(0.01)
        return found

    monkeypatch.setattr(runs, "active_run", slow_active)
    gate = asyncio.Event()
    results = await asyncio.gather(
        _start(_events("a", gate=gate), conversation_id=conv),
        _start(_events("b", gate=gate), conversation_id=conv),
        return_exceptions=True,
    )
    started = [x for x in results if isinstance(x, str)]
    assert len(started) == 1, results
    going = await runs.active_run(conv)
    assert going is not None and going["run_id"] == started[0]
    gate.set()
    await _until(lambda: _done(started[0]))


async def test_a_setup_failure_after_the_claim_gives_the_conversation_back(_mock_redis, monkeypatch):
    conv = uuid.uuid4()
    real = _mock_redis.sadd.side_effect

    async def broken(*a, **k):
        raise ConnectionError("redis went away")

    _mock_redis.sadd.side_effect = broken
    with pytest.raises(ConnectionError):
        await _start(_events("a"), conversation_id=conv)
    _mock_redis.sadd.side_effect = real
    assert await _mock_redis.get(runs._conv(str(conv))) is None
    run_id = await _start(_events("b"), conversation_id=conv)
    await _until(lambda: _done(run_id))


async def test_a_shutdown_cancel_reads_as_interrupted_not_stopped():
    before = set(runs._tasks)
    run_id = await _start(_events("working", forever=True))
    (task,) = runs._tasks - before
    await asyncio.sleep(0.05)  # under way, as at a real shutdown
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    info = await runs.run_info(run_id)
    assert info is not None and info["status"] == "interrupted"


async def test_a_failed_status_write_still_frees_the_conversation(_mock_redis, monkeypatch):
    conv = uuid.uuid4()
    real = _mock_redis.hset.side_effect

    async def no_status(key, field=None, value=None, mapping=None):
        if mapping and "status" in mapping and mapping["status"] != "running":
            raise ConnectionError("redis went away")
        return await real(key, field, value, mapping)

    _mock_redis.hset.side_effect = no_status
    run_id = await _start(_events("a"), conversation_id=conv)
    await _until(lambda: _marker_gone(_mock_redis, conv))
    _mock_redis.hset.side_effect = real
    assert run_id


async def _marker_gone(redis, conv):
    return await redis.get(runs._conv(str(conv))) is None


async def test_a_heartbeat_stuck_in_redis_still_stops_the_run_in_time(monkeypatch, _mock_redis):
    """A beat that hangs (a long socket timeout) counts as failed, so the
    run stops before it can look gone while still working."""
    monkeypatch.setattr(runs, "HEARTBEAT_SECONDS", 0.01)
    monkeypatch.setattr(runs, "LOST_AFTER_SECONDS", 0.05)
    real = _mock_redis.hset.side_effect

    async def hangs(key, field=None, value=None, mapping=None):
        if field == "heartbeat":
            await asyncio.Event().wait()
        return await real(key, field, value, mapping)

    _mock_redis.hset.side_effect = hangs
    run_id = await _start(_events("working", forever=True))
    await _until(lambda: _is(run_id, "interrupted"))


async def test_a_slow_setup_that_lost_its_claim_does_not_start(_mock_redis):
    """Setup stalls after the claim; meanwhile another send takes the
    conversation over. The slow one must not start beside it."""
    conv = uuid.uuid4()
    real = _mock_redis.sadd.side_effect
    stalled = asyncio.Event()
    go_on = asyncio.Event()

    async def slow_sadd(*a, **k):
        stalled.set()
        await go_on.wait()
        return await real(*a, **k)

    _mock_redis.sadd.side_effect = slow_sadd
    slow = asyncio.create_task(_start(_events("slow"), conversation_id=conv))
    await stalled.wait()
    # Another process took the conversation over meanwhile.
    await _mock_redis.set(runs._conv(str(conv)), "other-run")
    go_on.set()
    with pytest.raises(runs.RunAlreadyGoing):
        await slow
    _mock_redis.sadd.side_effect = real
    assert await _mock_redis.get(runs._conv(str(conv))) == "other-run"


async def test_a_setup_that_stalls_past_the_window_gives_up(_mock_redis, monkeypatch):
    monkeypatch.setattr(runs, "LOST_AFTER_SECONDS", 0.05)
    conv = uuid.uuid4()
    real = _mock_redis.sadd.side_effect

    async def hangs(*a, **k):
        await asyncio.Event().wait()

    _mock_redis.sadd.side_effect = hangs
    with pytest.raises(asyncio.TimeoutError):
        await _start(_events("a"), conversation_id=conv)
    _mock_redis.sadd.side_effect = real
    assert await _mock_redis.get(runs._conv(str(conv))) is None


async def test_a_holder_that_comes_back_to_life_keeps_its_claim(_mock_redis, monkeypatch):
    """A send reads the holder as stale; before it swaps, the holder beats
    again. The swap sees the fresh heartbeat and leaves the claim alone."""
    conv = uuid.uuid4()
    gate = asyncio.Event()
    holder = await _start(_events("a", gate=gate), conversation_id=conv)
    store = _mock_redis.hgetall.side_effect.__self__
    store.hashes[f"agentrun:{holder}"]["heartbeat"] = "0"  # looks gone

    real_active = runs.active_run

    async def revives(conversation_id):
        found = await real_active(conversation_id)
        # It was read as stale; now it beats again, before the swap.
        store.hashes[f"agentrun:{holder}"]["heartbeat"] = str(time.time())
        return found

    monkeypatch.setattr(runs, "active_run", revives)
    with pytest.raises(runs.RunAlreadyGoing):
        await _start(_events("b"), conversation_id=conv)
    assert await _mock_redis.get(runs._conv(str(conv))) == holder
    gate.set()
    await _until(lambda: _done(holder))
