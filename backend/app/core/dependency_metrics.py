"""Time a bounded dependency operation without exposing its arguments."""

import asyncio
from collections.abc import Awaitable, Callable
from functools import wraps
from time import perf_counter
from typing import ParamSpec, TypeVar

import httpx
from redis.exceptions import TimeoutError as RedisTimeout

from app.core.config import get_settings

P = ParamSpec("P")
T = TypeVar("T")


def _outcome(error: Exception) -> str:
    if isinstance(error, (TimeoutError, httpx.TimeoutException, RedisTimeout)):
        return "timeout"
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        if status == 429:
            return "rate_limited"
        if status in {401, 403}:
            return "auth_error"
        if status >= 500:
            return "unavailable"
        return "rejected"
    return "error"


def observe_dependency(dependency: str, operation: str):
    def decorate(fn: Callable[P, Awaitable[T]]) -> Callable[P, Awaitable[T]]:
        if not get_settings().metrics_enabled:
            return fn

        @wraps(fn)
        async def observe(*args: P.args, **kwargs: P.kwargs) -> T:
            from app.core.metrics import get_metrics, record_sample

            started = perf_counter()
            outcome = "success"
            try:
                return await fn(*args, **kwargs)
            except asyncio.CancelledError:
                outcome = "cancelled"
                raise
            except Exception as exc:
                outcome = _outcome(exc)
                raise
            finally:
                with record_sample():
                    metrics = get_metrics()
                    metrics.dependencies.labels(dependency, operation, outcome).inc()
                    metrics.dependency_duration.labels(dependency, operation).observe(perf_counter() - started)

        return observe

    return decorate
