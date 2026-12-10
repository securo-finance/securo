"""Agent runs that outlive the request that started them (ADR 0068).

A run is one agent turn: started by a chat message (and, later, by a
routine), executed by a background task with a database session of its own,
and followed by any number of browsers through a Redis stream of its events.
The browser going away does not stop it; a stop request does.

Redis keys, all expiring after RUN_TTL_SECONDS:
- ``agentrun:{id}``          hash: conversation, workspace, user, status, heartbeat
- ``agentrun:{id}:events``   stream of the run's events, in order
- ``agentrun:{id}:cancel``   set when someone asked the run to stop
- ``agentconv:{id}:run``     the conversation's run while one is going
- ``agentuser:{user}:{workspace}:runs``  the person's runs going in a workspace,
  so the app can show that the agent is at work and on what
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from dataclasses import asdict
from typing import Any, AsyncIterator, Callable, Optional

from app.agents.runtime.executor import AgentExecutor, ExecutorEvent

logger = logging.getLogger(__name__)

RUN_TTL_SECONDS = 6 * 3600
STREAM_MAXLEN = 5000
HEARTBEAT_SECONDS = 5
# A run whose heartbeat is older than this lost its process (a restart).
STALE_AFTER_SECONDS = 30
# How long a follower waits for the next event before checking the run.
# Below redis-py's default socket timeout (5 s), or the blocking read itself
# times out.
FOLLOW_BLOCK_MS = 2_000

ACTIVE = ("running",)
FINAL = ("done", "failed", "cancelled", "interrupted")

CHAT_FAILED = "Something went wrong while answering. Try again."
RUN_CANCELLED = "Stopped."
RUN_INTERRUPTED = "The answer was interrupted when the server restarted. Ask again to continue."


def _key(run_id: str) -> str:
    return f"agentrun:{run_id}"


def _events(run_id: str) -> str:
    return f"agentrun:{run_id}:events"


def _cancel(run_id: str) -> str:
    return f"agentrun:{run_id}:cancel"


def _conv(conversation_id: str) -> str:
    return f"agentconv:{conversation_id}:run"


def _mine(user_id: str, workspace_id: str) -> str:
    return f"agentuser:{user_id}:{workspace_id}:runs"


async def _redis():
    from app.core.redis import get_redis

    return await get_redis()


def _session_factory():
    """The database sessions a run opens; tests point it at their database."""
    from app.core.database import async_session_maker

    return async_session_maker()


class RunAlreadyGoing(Exception):
    """The conversation has a run that has not ended."""

    def __init__(self, run_id: str):
        super().__init__(run_id)
        self.run_id = run_id


# Strong references to the running tasks: asyncio only keeps weak ones.
_tasks: set[asyncio.Task] = set()


def event_payload(event: ExecutorEvent) -> dict[str, Any]:
    return {k: v for k, v in asdict(event).items() if v is not None}


async def publish(run_id: str, payload: dict[str, Any]) -> str:
    r = await _redis()
    entry_id = await r.xadd(
        _events(run_id), {"data": json.dumps(payload, default=str)}, maxlen=STREAM_MAXLEN, approximate=True,
    )
    await r.expire(_events(run_id), RUN_TTL_SECONDS)
    return entry_id


async def run_info(run_id: str) -> Optional[dict[str, str]]:
    """The run's record, with a stale running run read as interrupted."""
    r = await _redis()
    info = await r.hgetall(_key(run_id))
    if not info:
        return None
    if info.get("status") in ACTIVE:
        beat = float(info.get("heartbeat") or 0)
        if time.time() - beat > STALE_AFTER_SECONDS:
            info["status"] = "interrupted"
    return info


async def active_run(conversation_id: uuid.UUID) -> Optional[dict[str, str]]:
    """The run going in this conversation, if any (and still alive)."""
    r = await _redis()
    run_id = await r.get(_conv(str(conversation_id)))
    if not run_id:
        return None
    info = await run_info(run_id)
    if not info or info.get("status") not in ACTIVE:
        return None
    return {"run_id": run_id, **info}


async def runs_of(user_id: uuid.UUID, workspace_id: uuid.UUID) -> list[dict[str, str]]:
    """The person's runs going in this workspace, oldest first. Runs that
    ended or lost their process are dropped from the set as they are seen."""
    r = await _redis()
    mine = _mine(str(user_id), str(workspace_id))
    going: list[dict[str, str]] = []
    for run_id in await r.smembers(mine):
        info = await run_info(run_id)
        if not info or info.get("status") not in ACTIVE:
            await r.srem(mine, run_id)
            continue
        going.append({"run_id": run_id, **info})
    return sorted(going, key=lambda i: float(i.get("started") or 0))


async def request_cancel(run_id: str) -> None:
    r = await _redis()
    await r.set(_cancel(run_id), "1", ex=RUN_TTL_SECONDS)


async def _set_status(run_id: str, status: str) -> None:
    r = await _redis()
    await r.hset(_key(run_id), mapping={"status": status, "updated": str(time.time())})


async def start_run(
    *,
    conversation_id: uuid.UUID,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    trigger: str,
    execute: Callable[[], AsyncIterator[ExecutorEvent]],
    agent_id: Optional[uuid.UUID] = None,
    label: str = "",
) -> str:
    """Register a run and start it in the background; returns its id.

    `execute` yields the executor's events; it opens whatever it needs (its
    own database session) since the request that started it may be gone.
    """
    r = await _redis()
    run_id = str(uuid.uuid4())
    now = str(time.time())
    await r.hset(_key(run_id), mapping={
        "conversation_id": str(conversation_id),
        "workspace_id": str(workspace_id),
        "user_id": str(user_id),
        "trigger": trigger,
        "status": "running",
        "started": now,
        "heartbeat": now,
        "agent_id": str(agent_id or ""),
        # What it was asked, short: shown while it works.
        "label": label[:140],
        "activity": "thinking",
    })
    await r.expire(_key(run_id), RUN_TTL_SECONDS)
    # Claim the conversation in one step (SET NX), with the run's record
    # already written: a rival send that lands now finds a live run and is
    # refused, so two sends at once cannot start two runs. A marker left by
    # a run that ended or lost its process does not hold the conversation.
    conv_key = _conv(str(conversation_id))
    try:
        await _claim(r, conv_key, conversation_id, run_id)
    except BaseException:
        await r.delete(_key(run_id))
        raise
    mine = _mine(str(user_id), str(workspace_id))

    async def setup() -> None:
        await r.sadd(mine, run_id)
        await r.expire(mine, RUN_TTL_SECONDS)
        await publish(run_id, {"type": "conversation", "conversation_id": str(conversation_id)})
        await publish(run_id, {"type": "run", "run_id": run_id})
        # Alive again before the last look, then make sure the claim is
        # still ours: a setup slow enough for another send to take the
        # conversation over must not start a second run beside it.
        await r.hset(_key(run_id), mapping={"heartbeat": str(time.time())})
        holder = await r.get(conv_key)
        if holder != run_id:
            raise RunAlreadyGoing(holder or "")

    try:
        # Bounded below the stale window, so this run never looks gone
        # before its heartbeat takes over.
        await asyncio.wait_for(setup(), timeout=LOST_AFTER_SECONDS)
    except BaseException:
        # Setup failed after the claim: give the conversation back (only if
        # it is still ours), or later sends would be refused until this run
        # looked stale.
        await _quietly(_release(r, conv_key, run_id))
        await _quietly(r.delete(_key(run_id)))
        raise

    task = asyncio.create_task(_execute(run_id, conversation_id, execute, mine))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return run_id


# A run that could not beat for this long stops itself, before others read
# it as gone (STALE_AFTER_SECONDS) and a second run may start beside it.
LOST_AFTER_SECONDS = STALE_AFTER_SECONDS - 3 * HEARTBEAT_SECONDS


# Replace the conversation's marker only if it still holds the stale run we
# checked: two sends that both found it stale cannot both take it over.
_SWAP = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then
  return 0
end
local status = redis.call('HGET', KEYS[2], 'status')
local beat = tonumber(redis.call('HGET', KEYS[2], 'heartbeat') or '0')
if status == 'running' and tonumber(ARGV[4]) - beat <= tonumber(ARGV[5]) then
  return 0
end
redis.call('SET', KEYS[1], ARGV[2], 'EX', ARGV[3])
return 1
"""
# Delete the marker only if it is still this run's.
_RELEASE = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""
CLAIM_ATTEMPTS = 5


async def _claim(r: Any, conv_key: str, conversation_id: uuid.UUID, run_id: str) -> None:
    """Make `run_id` the conversation's one run, or raise RunAlreadyGoing."""
    for _ in range(CLAIM_ATTEMPTS):
        if await r.set(conv_key, run_id, nx=True, ex=RUN_TTL_SECONDS):
            return
        holder = await r.get(conv_key)
        if holder is None:
            continue  # freed meanwhile: try the plain claim again
        if await active_run(conversation_id):
            raise RunAlreadyGoing(holder)
        # The holder's death is checked again inside the swap: one that came
        # back to life (a fresh heartbeat) since we looked keeps its claim.
        if await r.eval(
            _SWAP, 2, conv_key, _key(holder), holder, run_id, RUN_TTL_SECONDS, time.time(), STALE_AFTER_SECONDS
        ):
            return
        # Someone else took the stale marker first: look again.
    holder = await r.get(conv_key)
    raise RunAlreadyGoing(holder or "")


async def _release(r: Any, conv_key: str, run_id: str) -> None:
    await r.eval(_RELEASE, 1, conv_key, run_id)


async def _heartbeat(run_id: str, worker: asyncio.Task, why: dict[str, str]) -> None:
    """Keeps the run marked alive, and stops it when someone asked to. A
    Redis hiccup skips a beat instead of ending the watch, so Stop still
    reaches the run once Redis answers again; a run that cannot beat long
    enough to look gone stops, so it never runs beside another. `why`
    says which it was (`stop` or `lost`); any other cancel is a shutdown."""
    async def beat_once() -> bool:
        r = await _redis()
        await r.hset(_key(run_id), "heartbeat", str(time.time()))
        return bool(await r.get(_cancel(run_id)))

    last_ok = time.monotonic()
    while not worker.done():
        try:
            # A call that hangs counts as a failed beat, so the deadline
            # below holds whatever the client's own socket timeout is.
            stop = await asyncio.wait_for(beat_once(), timeout=HEARTBEAT_SECONDS)
            last_ok = time.monotonic()
            if stop:
                why["reason"] = "stop"
                worker.cancel()
                return
        except Exception:  # noqa: BLE001 -- keep watching whatever Redis said
            logger.warning("heartbeat of run %s failed; retrying", run_id)
            if time.monotonic() - last_ok > LOST_AFTER_SECONDS:
                why["reason"] = "lost"
                worker.cancel()
                return
        await asyncio.sleep(HEARTBEAT_SECONDS)


def activity_of(event: ExecutorEvent) -> Optional[str]:
    """What the run is doing after this event, for the "at work" indicator."""
    if event.type == "text_delta":
        return "writing"
    if event.type == "tool_call" and event.tool_name:
        return f"tool:{event.tool_name}"
    if event.type == "tool_result":
        return "thinking"
    return None


async def _quietly(op: Any) -> None:
    """A best-effort Redis write: Redis may be the thing that failed."""
    try:
        await op
    except Exception:  # noqa: BLE001
        logger.warning("could not record the end of a run")


async def _execute(
    run_id: str,
    conversation_id: uuid.UUID,
    execute: Callable[[], AsyncIterator[ExecutorEvent]],
    mine: Optional[str] = None,
) -> None:
    from app.core.operation_metrics import agent_first_output, agent_result

    status = "done"
    started = time.perf_counter()
    reported_error = False

    async def pump() -> None:
        nonlocal reported_error
        ended = False
        output_seen = False
        doing = "thinking"
        r = await _redis()
        async for event in execute():
            await publish(run_id, event_payload(event))
            if event.type == "error":
                reported_error = True
            if not output_seen and event.type in {"text_delta", "tool_call"}:
                output_seen = True
                agent_first_output(time.perf_counter() - started)
            ended = ended or event.type == "done"
            now_doing = activity_of(event)
            # Written only when it changes: a long answer is many deltas.
            if now_doing and now_doing != doing:
                doing = now_doing
                await r.hset(_key(run_id), "activity", doing)
        # Followers stop at `done`: a run always ends with one.
        if not ended:
            await publish(run_id, {"type": "done", "finish_reason": "stop"})

    worker = asyncio.create_task(pump())
    why: dict[str, str] = {}
    beat = asyncio.create_task(_heartbeat(run_id, worker, why))
    try:
        await worker
    except asyncio.CancelledError:
        if why.get("reason") == "stop":
            status = "cancelled"
            await _quietly(publish(run_id, {"type": "error", "error_code": "cancelled", "error_message": RUN_CANCELLED}))
            await _quietly(publish(run_id, {"type": "done", "finish_reason": "cancelled"}))
        else:
            # Lost touch with Redis, or the server shutting down: followers
            # read it as interrupted, not as a Stop nobody pressed.
            status = "interrupted"
            await _quietly(publish(run_id, {"type": "error", "error_code": "interrupted", "error_message": RUN_INTERRUPTED}))
            await _quietly(publish(run_id, {"type": "done", "finish_reason": "error"}))
            if not why:
                raise  # this task itself was cancelled: let it end cancelled
    except Exception:  # noqa: BLE001 -- the run must end visibly whatever broke
        status = "failed"
        logger.exception("agent run %s failed in conversation %s", run_id, conversation_id)
        await publish(run_id, {"type": "error", "error_code": "unknown", "error_message": CHAT_FAILED})
        await publish(run_id, {"type": "done", "finish_reason": "error"})
    finally:
        beat.cancel()
        metric_status = "failed" if reported_error and status == "done" else status
        agent_result(metric_status, time.perf_counter() - started)
        await _quietly(_finish(run_id, conversation_id, status, mine))


async def _finish(run_id: str, conversation_id: uuid.UUID, status: str, mine: Optional[str]) -> None:
    """Record the end. Each step on its own: a failed status write must not
    leave the conversation held (409 on the next send) or the run listed."""
    await _quietly(_set_status(run_id, status))
    await _quietly(_release(await _redis(), _conv(str(conversation_id)), run_id))
    if mine:
        await _quietly(_srem(mine, run_id))


async def _srem(key: str, member: str) -> None:
    r = await _redis()
    await r.srem(key, member)


async def follow(run_id: str, after: Optional[str] = None) -> AsyncIterator[tuple[str, dict[str, Any]]]:
    """The run's events from the start (or after `after`) until it ends.

    Yields (event id, payload). Ends after the run's `done`, or with an
    interrupted notice when the run lost its process.
    """
    from redis.exceptions import ConnectionError as RedisConnectionError
    from redis.exceptions import TimeoutError as RedisTimeoutError

    r = await _redis()
    last = after or "0-0"
    while True:
        try:
            batch = await r.xread({_events(run_id): last}, block=FOLLOW_BLOCK_MS, count=200)
        except (RedisTimeoutError, RedisConnectionError):
            # A slow or dropped read: wait a moment and read again from the
            # last event, rather than leave the follower hanging.
            logger.warning("reading run %s events failed; retrying", run_id)
            await asyncio.sleep(0.5)
            continue
        entries = batch[0][1] if batch else []
        for entry_id, fields in entries:
            last = entry_id
            payload = json.loads(fields["data"])
            yield entry_id, payload
            if payload.get("type") == "done":
                return
        if not entries:
            info = await run_info(run_id)
            if info is None or info.get("status") in FINAL:
                if info is not None and info.get("status") == "interrupted":
                    yield last, {"type": "error", "error_code": "interrupted", "error_message": RUN_INTERRUPTED}
                    yield last, {"type": "done", "finish_reason": "interrupted"}
                return


def sse(entry_id: str, payload: dict[str, Any]) -> bytes:
    kind = payload.get("type", "message")
    body = {k: v for k, v in payload.items() if k != "type"}
    return f"id: {entry_id}\nevent: {kind}\ndata: {json.dumps(body, default=str)}\n\n".encode()


def chat_executor(
    *,
    agent_id: uuid.UUID,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    conversation_id: uuid.UUID,
    user_message: str,
    channel: str,
    page_context: Optional[dict[str, Any]],
    instance_llm: bool,
    attachments: Any,
    bind_user_id: Optional[uuid.UUID] = None,
) -> Callable[[], AsyncIterator[ExecutorEvent]]:
    """What a chat message runs: the executor in a session of its own.

    The session is bound to the workspace like the request's was (row
    security), with the same user scope: the person for a signed-in session,
    none for an access token, which sees nothing shared from elsewhere.
    """

    async def execute() -> AsyncIterator[ExecutorEvent]:
        from app.agents.services import agent_service
        from app.core.row_security import bind_workspace

        async with _session_factory() as session:
            await bind_workspace(session, workspace_id, bind_user_id)
            agent = await agent_service.get_agent(session, agent_id, workspace_id)
            if agent is None:
                yield ExecutorEvent(type="error", error_code="not_found", error_message="agent not found")
                yield ExecutorEvent(type="done", finish_reason="error")
                return
            async for event in AgentExecutor().run(
                session=session,
                agent=agent,
                user_id=user_id,
                workspace_id=workspace_id,
                conversation_id=conversation_id,
                user_message=user_message,
                channel=channel,
                page_context=page_context,
                instance_llm=instance_llm,
                attachments=attachments,
            ):
                yield event

    return execute
