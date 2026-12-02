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


@pytest.mark.asyncio
async def test_only_the_first_process_dispatches_the_startup_sync():
    redis = _SetNxRedis()

    async def _get_redis():
        return redis

    with patch("app.core.redis.get_redis", _get_redis), \
         patch("app.worker.celery_app.send_task") as send_task:
        # Four API processes starting together, as with WEB_CONCURRENCY=4.
        for _ in range(4):
            await main._dispatch_startup_sync()

    send_task.assert_called_once_with("app.tasks.sync_tasks.sync_all_connections")
    assert main.STARTUP_SYNC_CLAIM_KEY in redis.keys


@pytest.mark.asyncio
async def test_startup_sync_still_dispatches_when_redis_is_down():
    async def _down():
        raise ConnectionError("redis unreachable")

    with patch("app.core.redis.get_redis", _down), \
         patch("app.worker.celery_app.send_task") as send_task:
        await main._dispatch_startup_sync()

    send_task.assert_called_once_with("app.tasks.sync_tasks.sync_all_connections")
