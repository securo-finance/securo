"""A runner that accepts the connection and never answers must not stall the catalog.

The catalog asks `runner.reachable()` before it lists plugins with code. When
the cached answer has expired, the probe has to give up well before the 2 s a
screen can wait, and requests that arrive together share one `/health` call.
"""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app.plugins import runner

RUNNER_TOKEN = "runner-token-for-tests-0123456789abcdef"


@pytest.fixture(autouse=True)
def _reset_cache():
    runner.reset_reachability_cache()
    yield
    runner.reset_reachability_cache()


def _configure(monkeypatch, url: str) -> None:
    settings = SimpleNamespace(plugins_runner_url=url, plugins_runner_token=RUNNER_TOKEN)
    monkeypatch.setattr(runner, "get_settings", lambda: settings)


@pytest.mark.asyncio
async def test_a_hung_runner_is_given_up_on_within_the_screen_budget(monkeypatch):
    """A socket that accepts and never answers, as an overloaded runner does."""
    held: list[asyncio.StreamWriter] = []

    async def accept_and_hang(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        held.append(writer)

    server = await asyncio.start_server(accept_and_hang, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    _configure(monkeypatch, f"http://127.0.0.1:{port}")
    try:
        started = time.monotonic()
        assert await runner.reachable() is False
        elapsed = time.monotonic() - started
    finally:
        for writer in held:
            writer.close()
        server.close()
        await server.wait_closed()

    # The catalog itself takes ~0.8 s; the probe leaves it under 2 s.
    assert elapsed < 1.2, elapsed


@pytest.mark.asyncio
async def test_requests_that_arrive_together_share_one_health_call(monkeypatch):
    _configure(monkeypatch, "http://plugins-runner:8090")
    release = asyncio.Event()
    calls: list[float] = []

    async def slow_health(request: httpx.Request) -> httpx.Response:
        calls.append(time.monotonic())
        await release.wait()
        raise httpx.ReadTimeout("timed out", request=request)

    class SlowClient(runner.RunnerClient):
        def __init__(self, transport_: Any = None):
            super().__init__(transport=httpx.MockTransport(slow_health))

    monkeypatch.setattr(runner, "RunnerClient", SlowClient)

    pending = [asyncio.create_task(runner.reachable()) for _ in range(30)]
    await asyncio.sleep(0.05)
    release.set()
    results = await asyncio.gather(*pending)

    assert results == [False] * 30
    assert len(calls) == 1

    # The answer is cached for the next window: no new call.
    assert await runner.reachable() is False
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_a_cancelled_request_does_not_cancel_the_shared_probe(monkeypatch):
    _configure(monkeypatch, "http://plugins-runner:8090")
    release = asyncio.Event()
    calls = 0

    async def health(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        await release.wait()
        return httpx.Response(200, json={"status": "ok"})

    class GatedClient(runner.RunnerClient):
        def __init__(self, transport_: Any = None):
            super().__init__(transport=httpx.MockTransport(health))

    monkeypatch.setattr(runner, "RunnerClient", GatedClient)

    first = asyncio.create_task(runner.reachable())
    second = asyncio.create_task(runner.reachable())
    await asyncio.sleep(0.05)
    first.cancel()
    release.set()

    assert await second is True
    with pytest.raises(asyncio.CancelledError):
        await first
    assert calls == 1
    assert await runner.reachable() is True
    assert calls == 1
