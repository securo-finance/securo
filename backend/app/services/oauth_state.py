"""OAuth state store backed by Redis.

When an OAuth-redirect provider (e.g. Enable Banking) hands the browser
off to a bank consent page, the browser comes back with `?code=...&state=...`.
We need to know which workspace/user/provider that flow belonged to and
what flow params (country, institution) were chosen. Stash that here,
keyed by an unguessable token, and consume it exactly once on callback.
"""
from __future__ import annotations

import json
import secrets
from datetime import datetime, timezone
from typing import Any, Optional

from app.core.redis import get_redis

STATE_KEY_PREFIX = "oauth_state:"
STATE_TTL_SECONDS = 600  # 10 minutes


async def store_state(payload: dict[str, Any]) -> str:
    """Persist OAuth flow context and return an opaque state token.

    The caller embeds the token in the OAuth `state` query param; the
    provider echoes it back on redirect.
    """
    state = secrets.token_urlsafe(32)
    body = dict(payload)
    body.setdefault("created_at", datetime.now(timezone.utc).isoformat())
    redis = await get_redis()
    await redis.set(f"{STATE_KEY_PREFIX}{state}", json.dumps(body), ex=STATE_TTL_SECONDS)
    return state


def _decode_state(raw: Any) -> Optional[dict[str, Any]]:
    if raw is None:
        return None
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


async def peek_state(state: str) -> Optional[dict[str, Any]]:
    """Read OAuth state without consuming it (e.g., before acquiring a lock)."""
    if not isinstance(state, str) or not state:
        return None
    redis = await get_redis()
    key = f"{STATE_KEY_PREFIX}{state}"
    return _decode_state(await redis.get(key))


async def consume_state(state: str) -> Optional[dict[str, Any]]:
    """One-shot retrieval — deletes the key in the same round trip."""
    if not isinstance(state, str) or not state:
        return None
    redis = await get_redis()
    key = f"{STATE_KEY_PREFIX}{state}"
    return _decode_state(await redis.getdel(key))
