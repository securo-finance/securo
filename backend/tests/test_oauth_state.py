"""Tests for the Redis-backed OAuth state store."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from app.services import oauth_state


class _FakeRedis:
    """In-process Redis stand-in supporting set/get/getdel."""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self.store[key] = value

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def getdel(self, key: str) -> str | None:
        return self.store.pop(key, None)


@pytest.fixture
def fake_redis():
    redis = _FakeRedis()
    with patch.object(oauth_state, "get_redis", AsyncMock(return_value=redis)):
        yield redis


@pytest.mark.asyncio
async def test_store_then_consume_round_trips(fake_redis):
    payload = {
        "user_id": "u1",
        "workspace_id": "w1",
        "provider": "enable_banking",
        "flow_params": {"country": "DE", "institution_name": "Revolut"},
    }
    state = await oauth_state.store_state(payload)
    assert isinstance(state, str) and len(state) > 20

    consumed = await oauth_state.consume_state(state)
    assert consumed is not None
    assert consumed["user_id"] == "u1"
    assert consumed["flow_params"]["country"] == "DE"
    assert "created_at" in consumed


@pytest.mark.asyncio
async def test_consume_is_one_shot(fake_redis):
    state = await oauth_state.store_state({"user_id": "u"})
    first = await oauth_state.consume_state(state)
    second = await oauth_state.consume_state(state)
    assert first is not None
    assert second is None


@pytest.mark.asyncio
async def test_consume_unknown_state_returns_none(fake_redis):
    assert await oauth_state.consume_state("does-not-exist") is None


@pytest.mark.asyncio
async def test_consume_empty_state_returns_none(fake_redis):
    assert await oauth_state.consume_state("") is None


@pytest.mark.asyncio
async def test_peek_reads_without_consuming(fake_redis):
    assert await oauth_state.peek_state("") is None
    assert await oauth_state.peek_state("does-not-exist") is None
    state = await oauth_state.store_state({"user_id": "u1"})
    first_peek = await oauth_state.peek_state(state)
    second_peek = await oauth_state.peek_state(state)
    assert first_peek is not None and first_peek["user_id"] == "u1"
    assert second_peek == first_peek
    consumed = await oauth_state.consume_state(state)
    assert consumed == first_peek
    assert await oauth_state.peek_state(state) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", ["{not-json", "null", "[]", "123", '"plain-string"'])
async def test_corrupt_or_non_dict_payloads_return_none(fake_redis, raw):
    key = f"{oauth_state.STATE_KEY_PREFIX}bad-state"
    fake_redis.store[key] = raw
    assert await oauth_state.peek_state("bad-state") is None
    assert await oauth_state.consume_state("bad-state") is None
    assert key not in fake_redis.store
