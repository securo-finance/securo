"""Startup sync dispatch: one per startup, whatever the number of API processes."""
from __future__ import annotations

from unittest.mock import patch

import pytest

from app import main


class _SetNxRedis:
    """Enough of Redis for SET NX EX: keeps keys, ignores expiry."""

    def __init__(self) -> None:
        self.keys: dict[str, str] = {}

    async def set(self, key, value, nx=False, ex=None):
        if nx and key in self.keys:
            return None
        self.keys[key] = value
        return True

    async def delete(self, key):
        return 1 if self.keys.pop(key, None) is not None else 0


@pytest.mark.asyncio
async def test_only_the_first_process_dispatches_the_startup_sync():
    redis = _SetNxRedis()

    async def _get_redis():
        return redis

    with patch("app.core.redis.get_redis", _get_redis), \
         patch.object(main, "_startup_generation", return_value="boot:1:100"), \
         patch("app.worker.celery_app.send_task") as send_task:
        # Four API processes starting together, as with WEB_CONCURRENCY=4.
        for _ in range(4):
            await main._dispatch_startup_sync()

    send_task.assert_called_once_with("app.tasks.sync_tasks.sync_all_connections")
    assert f"{main.STARTUP_SYNC_CLAIM_KEY}:boot:1:100" in redis.keys


@pytest.mark.asyncio
async def test_a_restart_within_the_claim_expiry_still_dispatches():
    """The claim belongs to one start: the next start sweeps again."""
    redis = _SetNxRedis()

    async def _get_redis():
        return redis

    with patch("app.core.redis.get_redis", _get_redis), \
         patch("app.worker.celery_app.send_task") as send_task:
        with patch.object(main, "_startup_generation", return_value="boot:1:100"):
            await main._dispatch_startup_sync()
            await main._dispatch_startup_sync()
        # Restarted a minute later: new supervisor, keys not yet expired.
        with patch.object(main, "_startup_generation", return_value="boot:1:6100"):
            await main._dispatch_startup_sync()
            await main._dispatch_startup_sync()

    assert send_task.call_count == 2


@pytest.mark.asyncio
async def test_a_failed_dispatch_gives_the_claim_back():
    redis = _SetNxRedis()

    async def _get_redis():
        return redis

    with patch("app.core.redis.get_redis", _get_redis), \
         patch.object(main, "_startup_generation", return_value="boot:1:100"), \
         patch(
             "app.worker.celery_app.send_task",
             side_effect=[ConnectionError("broker down"), None],
         ) as send_task:
        await main._dispatch_startup_sync()
        assert redis.keys == {}
        # A sibling still starting claims it and sends; the claim then stays.
        await main._dispatch_startup_sync()
        await main._dispatch_startup_sync()

    assert send_task.call_count == 2
    assert f"{main.STARTUP_SYNC_CLAIM_KEY}:boot:1:100" in redis.keys


def test_processes_of_one_start_share_a_generation_and_a_new_start_does_not():
    gen = main._startup_generation()
    if gen is None:
        pytest.skip("no /proc on this platform")
    # Same process asked twice: same start, same id.
    assert main._startup_generation() == gen
    with patch("multiprocessing.parent_process") as parent:
        parent.return_value.pid = 1
        first = main._startup_generation()
        with patch.object(main, "_process_start_ticks", return_value="999999999"):
            restarted = main._startup_generation()
    assert first != restarted


def test_reads_the_start_time_past_a_command_name_with_spaces():
    stat = "42 (uvicorn worker) S 1 " + " ".join(str(n) for n in range(2, 60))
    fields = stat.rsplit(")", 1)[-1].split()
    with patch("builtins.open", lambda *a, **k: __import__("io").StringIO(stat)):
        assert main._process_start_ticks(42) == fields[19]


@pytest.mark.asyncio
async def test_startup_sync_still_dispatches_when_redis_is_down():
    async def _down():
        raise ConnectionError("redis unreachable")

    with patch("app.core.redis.get_redis", _down), \
         patch.object(main, "_startup_generation", return_value="boot:1:100"), \
         patch("app.worker.celery_app.send_task") as send_task:
        await main._dispatch_startup_sync()

    send_task.assert_called_once_with("app.tasks.sync_tasks.sync_all_connections")


@pytest.mark.asyncio
async def test_manual_only_mode_does_not_claim_or_dispatch_startup_sync(monkeypatch):
    monkeypatch.setattr(main.get_settings(), "bank_sync_automatic_enabled", False)
    with (
        patch.object(main, "_claim_startup_sync") as claim,
        patch("app.worker.celery_app.send_task") as send_task,
    ):
        await main._dispatch_startup_sync()

    claim.assert_not_called()
    send_task.assert_not_called()
