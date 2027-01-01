"""Actions: what a plugin's widget has the plugin's code work out, after something the person did in it (ADR 0116).

An action gets what the widget sends and the inputs its manifest names, read
at that moment, and its answer goes back to the widget. It reads the plugin's
store, and one the manifest says `saves` may write to it too (ADR 0118): what
it asks to keep is saved all together once it answered, where the widget's
data came from, after checking once more that it may be. Nothing else of it
is kept.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any, Literal

from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import redis as redis_client
from app.core.app_clock import app_today
from app.core.config import get_settings
from app.models.user import User
from app.models.workspace import WorkspaceMember
from app.models.workspace_plugin import WorkspacePlugin
from app.plugins import runner, storage
from app.plugins.manifest import WidgetAction, parse_manifest
from app.services.plugin_report_service import read_inputs
from app.services.workspace_service import is_workspace_manager
from app.services.workspace_status_service import account_write_refusal, hold_active

logger = logging.getLogger(__name__)

#: Seconds an action may take, waiting for the plugin included: someone is looking at the screen.
TIMEOUT = 15
MAX_ARGS = 64 * 1024
MAX_ANSWER = 256 * 1024
#: Actions of one plugin that one person may have under way, over all their tabs: more would fill the line for everybody.
MAX_UNDER_WAY = 3
#: The longest text shown of what a plugin refuses.
MAX_REFUSAL = 500

Problem = Literal["refused", "failed", "slow", "busy", "updated", "gone", "unavailable", "conflict", "full", "forbidden"]


class ActionFailed(Exception):
    """An action without an answer. `refused` has the plugin's own words for the person; any other message is for the
    plugin's author, and Securo's page has a sentence of its own for it."""

    def __init__(self, problem: Problem, message: str):
        super().__init__(message)
        self.problem: Problem = problem
        self.message = message


async def run_action(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    plugin_id: str,
    key: str,
    *,
    commit: str,
    args: Any,
    lang: str,
    saves: bool = False,
) -> bytes:
    """Run an action of the release a widget was opened with, and give its answer, as JSON.

    `saves` says which route asked: an action that saves runs only through the one with the write gate.
    """
    if len(_json(args, "what the widget sent")) > MAX_ARGS:
        raise ActionFailed("failed", f"an action takes at most {MAX_ARGS // 1024} KB")
    record, action = await _declared(session, workspace_id, plugin_id, key, commit)
    if action.saves != saves:
        raise ActionFailed("failed", f"action {key} {'saves' if action.saves else 'only calculates'}: ask for it as such")
    store = storage.Access(session, workspace_id, plugin_id, writable=action.saves, release=True)
    if not runner.configured():
        raise ActionFailed("unavailable", "plugins with code need the plugin runner (the `plugins` profile)")
    # Before Redis is asked: should it hang, no action holds a database connection meanwhile.
    await session.commit()
    async with _under_way(user_id, plugin_id):
        user = await session.get(User, user_id)
        currency = user.primary_currency if user else get_settings().default_currency
        params = {
            "action": key,
            "args": args,
            "today": app_today().isoformat(),
            "currency": currency,
            "lang": lang,
            "data": await read_inputs(session, workspace_id, user_id, action.inputs, currency),
        }
        # Many may wait for one plugin: without this, each would hold a database connection meanwhile.
        await session.commit()
        try:
            answer = _json(await _call(session, record, key, params, store), "the answer")
        except Exception:
            # Putting lost code back and looking again ask the database: no connection stays held while Redis is asked
            # to take the action off the list.
            with contextlib.suppress(Exception):  # a query the timer cut off may refuse it: the error to report is this one
                await session.rollback()
            raise
    # The plugin may have been updated, switched off or removed since. Then its answer no longer counts.
    await _declared(session, workspace_id, plugin_id, key, commit)
    if len(answer) > MAX_ANSWER:
        raise ActionFailed("failed", f"an action answers with at most {MAX_ANSWER // 1024} KB")
    if store.writes:
        await _save(session, workspace_id, user_id, plugin_id, (record.id, commit), store)
    return answer


async def _save(
    session: AsyncSession,
    workspace_id: uuid.UUID,
    user_id: uuid.UUID,
    plugin_id: str,
    installed: tuple[uuid.UUID, str],
    store: storage.Access,
) -> None:
    """What the action asked to keep, all of it or nothing, once it is clear that it may still be kept.

    The workspace is held first: a suspension of it or of the account that
    created it, a change of role or a removal waits for this save, or has been
    seen by it.
    `installed` is the plugin's row and release the widget ran: the row itself
    is refreshed in place by what is read now.
    """
    try:
        if not await hold_active(session, [workspace_id]):
            raise ActionFailed("forbidden", "the workspace is suspended")
        if not await _may_write(session, workspace_id, user_id):
            raise ActionFailed("forbidden", "this person can no longer change the workspace")
        now = await storage.installed_for_saving(session, workspace_id, plugin_id)
        # Removed and installed again is another plugin: its store started afresh.
        if now is None or now.id != installed[0] or not now.enabled:
            raise ActionFailed("gone", "the plugin was removed, or switched off, while the action ran")
        if now.commit != installed[1]:
            raise ActionFailed("updated", "the plugin was updated while the action ran")
        await storage.save(session, workspace_id, plugin_id, store.writes)
    except (ActionFailed, storage.StoreRefused, storage.StoreConflict) as exc:
        await session.rollback()
        if isinstance(exc, ActionFailed):
            raise
        if isinstance(exc, storage.StoreConflict):
            raise ActionFailed("conflict", "a value was saved, or deleted, elsewhere after the widget read it") from None
        raise ActionFailed("full" if isinstance(exc, storage.StoreFull) else "failed", store.mask(str(exc))) from None
    await session.commit()


async def _declared(
    session: AsyncSession, workspace_id: uuid.UUID, plugin_id: str, key: str, commit: str
) -> tuple[WorkspacePlugin, WidgetAction]:
    """The action as the workspace has it installed right now, at the widget's own release."""
    record = await session.scalar(
        select(WorkspacePlugin)
        .where(
            WorkspacePlugin.workspace_id == workspace_id,
            WorkspacePlugin.plugin_id == plugin_id,
            WorkspacePlugin.enabled.is_(True),
        )
        .execution_options(populate_existing=True)
    )
    if record is None or not record.manifest:
        raise ActionFailed("gone", "the plugin isn't installed in this workspace, or is switched off")
    if record.commit != commit:
        raise ActionFailed("updated", "the widget is from another release than the one installed")
    action = next((a for a in parse_manifest(record.manifest).actions if a.key == key), None)
    if action is None:
        raise ActionFailed("failed", f"the manifest has no such action: {key}")
    return record, action


async def _may_write(session: AsyncSession, workspace_id: uuid.UUID, user_id: uuid.UUID) -> bool:
    """Whether the person may change the workspace now: read afresh, never from what the request loaded at its start.

    A change of role or manager holds the workspace, which the caller holds already. The account (a closing, ADR 0059)
    is read without holding it, as routines read it: the suspension of an account holds its row and then the
    workspaces, while other changes hold a workspace and then write a member's row, so a lock on it here would
    deadlock with one or the other.
    """
    user = await session.scalar(select(User).where(User.id == user_id).execution_options(populate_existing=True))
    if user is None or account_write_refusal(user) is not None:
        return False
    role = await session.scalar(
        select(WorkspaceMember.role).where(WorkspaceMember.workspace_id == workspace_id, WorkspaceMember.user_id == user_id)
    )
    if role is not None:
        return role in ("owner", "editor")
    return await is_workspace_manager(session, workspace_id, user_id)


@asynccontextmanager
async def _under_way(user_id: uuid.UUID, plugin_id: str) -> AsyncGenerator[None]:
    """Counts the action among the person's own, and refuses one too many.

    In Redis, so that it holds over all web processes. An entry whose process
    died stops counting once its action would be over anyway.
    """
    key, member, now = f"plugin_actions:{user_id}:{plugin_id}", uuid.uuid4().hex, time.time()
    lasts = TIMEOUT * 2
    try:
        redis = await redis_client.get_redis()
        pipe = redis.pipeline()
        pipe.zremrangebyscore(key, 0, now)
        pipe.zadd(key, {member: now + lasts})
        pipe.zcard(key)
        pipe.expire(key, lasts)
        under_way = (await pipe.execute())[2]
    except RedisError as exc:
        raise ActionFailed("unavailable", "Redis can't be reached") from exc
    try:
        if under_way > MAX_UNDER_WAY:
            raise ActionFailed("busy", f"this person already has {MAX_UNDER_WAY} actions of the plugin under way")
        yield
    finally:
        try:
            await redis.zrem(key, member)
        except RedisError:
            logger.warning("Couldn't take a finished plugin action off the list; it expires by itself")


async def _call(
    session: AsyncSession, record: WorkspacePlugin, key: str, params: dict[str, Any], store: storage.Access
) -> Any:
    workspace_id, plugin_id, commit = record.workspace_id, record.plugin_id, record.commit

    async def call(timeout: int = TIMEOUT) -> Any:
        async with runner.RunnerClient() as client:
            return await client.call(
                plugin_id, "action", params, securo={"workspace_id": str(workspace_id), "action": key},
                commit=commit, timeout=timeout, queue="actions", store=store,
            )

    def out_of_time() -> ActionFailed:
        logger.warning("Action %s of plugin %s didn't run: no time left after putting its code back", key, plugin_id)
        return ActionFailed("slow", f"no answer within {TIMEOUT} seconds, putting the plugin's code back included")

    # Putting lost code back and asking again count towards the same seconds: someone is waiting for the answer.
    deadline = time.monotonic() + TIMEOUT
    try:
        try:
            return await call()
        except runner.RunnerRefused as exc:
            if exc.status != 404:
                raise
            # The runner lost this commit (a new volume): put it back once, as a view does.
            from app.plugins.connections import _reinstall

            if deadline - time.monotonic() <= 0:
                raise out_of_time() from None
            try:
                async with asyncio.timeout(deadline - time.monotonic()):
                    restored = await _reinstall(session, record)
            except TimeoutError:
                raise out_of_time() from None
            if not restored:
                # Because it was updated or removed while the action waited? Then that is what to say.
                await _declared(session, workspace_id, plugin_id, key, commit)
                raise
            # It asked the database: no connection may stay held while the plugin works.
            await session.commit()
            left = int(deadline - time.monotonic())
            if left < 1:
                raise out_of_time() from None
            # Only what is left: the runner stops a slow plugin by itself, and still gets to delete its folder.
            return await call(left)
    except runner.PluginCallFailed as exc:
        if exc.kind == "Refused" and exc.message.strip():
            raise ActionFailed("refused", store.mask(exc.message).strip()[:MAX_REFUSAL]) from None
        # By its kind only: the message may hold what the person typed. The kind is the plugin's to name too.
        kind = exc.kind if exc.kind.isidentifier() and len(exc.kind) <= 64 else "Error"
        logger.warning("Action %s of plugin %s failed: %s", key, plugin_id, kind)
        if exc.kind == "Timeout":
            raise ActionFailed("slow", f"no answer within {TIMEOUT} seconds, waiting for the plugin included") from None
        raise ActionFailed("failed", "the plugin's code raised an error") from None
    except runner.RunnerTimedOut:
        logger.warning("Action %s of plugin %s: the runner didn't answer in time", key, plugin_id)
        raise ActionFailed("slow", "the plugin runner didn't answer in time") from None
    except (runner.RunnerUnavailable, runner.RunnerRefused) as exc:
        logger.warning("Action %s of plugin %s didn't run: %s", key, plugin_id, exc)
        raise ActionFailed("unavailable", "the plugin runner can't run it right now") from None


def _json(value: Any, what: str) -> bytes:
    """A value as the JSON it travels as."""
    try:
        return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    except (ValueError, RecursionError):
        raise ActionFailed("failed", f"{what} isn't plain JSON") from None
