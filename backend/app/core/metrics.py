"""Opt-in, local-only metrics shared by Securo's Python entry points."""

import asyncio
import logging
import os
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import lru_cache
from time import perf_counter

from prometheus_client import CollectorRegistry, Counter, GCCollector, Gauge, Histogram, PlatformCollector
from prometheus_client import ProcessCollector, start_http_server
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.metrics_settings import MetricsSettings

logger = logging.getLogger(__name__)


@lru_cache(maxsize=1)
def _report_write_failure() -> None:
    logger.warning("Unable to record a metrics sample")


@contextmanager
def record_sample() -> Generator[None]:
    """Keep a broken local metrics volume from changing the app outcome."""
    try:
        yield
    except (OSError, ValueError):
        _report_write_failure()

_DURATIONS = (0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30)
_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})
_EXCLUDED_PATHS = frozenset({"/api/health", "/health", "/metrics"})
_ROUTES = {
    "/api/dashboard/summary": "dashboard_summary",
    "/api/dashboard/spending-by-category": "dashboard_spending",
    "/api/dashboard/balance-history": "dashboard_balance_history",
    "/api/reports/category-statement": "report_category_statement",
    "/api/reports/income-expenses": "report_income_expenses",
    "/api/reports/net-worth": "report_net_worth",
    "/api/reports/cash-flow": "report_cash_flow",
    "/api/budgets/vs-actual": "budget_vs_actual",
    "/mcp": "mcp",
    "/plugins/{owner}/{name}/call": "plugin_invoke",
    "/plugins/{owner}/{name}": "plugin_registration",
    "/plugins": "plugins",
}
_GROUPS = {
    "accounts", "agents", "attachments", "backups", "budgets", "connections", "dashboard",
    "import", "invoices", "plugins", "recurring-transactions", "reports", "rules", "transactions", "workspaces",
}


@dataclass
class DatabaseTiming:
    queries: int = 0
    seconds: float = 0


request_db_timing: ContextVar[DatabaseTiming | None] = ContextVar("securo_db_timing", default=None)


def route_group(scope: Scope) -> str:
    # Use the matched route template. Unknown paths and unrecognized routes
    # use fixed buckets even when a URL contains a token or account ID.
    path = getattr(scope.get("route"), "path", None)
    if not path:
        return "unmatched"
    if path in _ROUTES:
        return _ROUTES[path]
    group = path.removeprefix("/api/").split("/", 1)[0]
    return group if group in _GROUPS else "other"


class Metrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        self.multiprocess = bool(os.environ.get("PROMETHEUS_MULTIPROC_DIR"))
        if not self.multiprocess:
            GCCollector(registry=self.registry)
            PlatformCollector(registry=self.registry)
            ProcessCollector(registry=self.registry)
        self.requests = Counter(
            "securo_http_requests_total", "HTTP requests by response class.",
            ("component", "route", "method", "status_class"), registry=self.registry,
        )
        self.duration = Histogram(
            "securo_http_request_duration_seconds", "Completed non-streaming HTTP request duration.",
            ("component", "route"), buckets=_DURATIONS, registry=self.registry,
        )
        self.interruptions = Counter(
            "securo_http_interrupted_responses_total", "HTTP requests with an interrupted response.",
            ("component", "route", "reason"), registry=self.registry,
        )
        self.stream_duration = Histogram(
            "securo_http_stream_duration_seconds", "Time spent serving an HTTP stream.",
            ("component", "route"), buckets=(*_DURATIONS, 60, 120, 300), registry=self.registry,
        )
        self.in_flight = None if self.multiprocess else Gauge(
            "securo_http_in_flight_requests", "HTTP requests currently in progress.",
            ("component",), registry=self.registry,
        )
        self.loop_lag = Histogram(
            "securo_runtime_event_loop_lag_seconds", "Delay of an asyncio timer.",
            ("component",), buckets=(0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 5),
            registry=self.registry,
        )
        self.db_queries = Counter(
            "securo_db_queries_total", "Statements sent to the database.",
            ("operation", "outcome"), registry=self.registry,
        )
        self.db_query_duration = Histogram(
            "securo_db_query_duration_seconds", "Driver statement duration.",
            ("operation",), registry=self.registry,
        )
        self.db_queries_per_request = Histogram(
            "securo_db_queries_per_request", "Statements issued during an HTTP request.",
            ("component", "route"), buckets=(0, 1, 2, 4, 8, 16, 32, 64, 128), registry=self.registry,
        )
        self.db_time_per_request = Histogram(
            "securo_db_time_per_request_seconds", "Cumulative statement time during an HTTP request.",
            ("component", "route"), buckets=_DURATIONS, registry=self.registry,
        )
        self.db_acquire = Histogram(
            "securo_db_pool_acquire_duration_seconds", "Pool acquisition including connection and pre-ping.",
            registry=self.registry,
        )
        self.db_pool_timeouts = Counter(
            "securo_db_pool_timeouts_total", "Database connection pool timeouts.", registry=self.registry,
        )
        self.dependencies = Counter(
            "securo_dependency_requests_total", "Dependency operations by outcome.",
            ("dependency", "operation", "outcome"), registry=self.registry,
        )
        self.dependency_duration = Histogram(
            "securo_dependency_request_duration_seconds", "Dependency operation duration.",
            ("dependency", "operation"), buckets=_DURATIONS, registry=self.registry,
        )


@lru_cache(maxsize=1)
def get_metrics() -> Metrics:
    return Metrics()


class HTTPMetricsMiddleware:
    def __init__(self, app: ASGIApp, metrics: Metrics, component: str) -> None:
        self.app = app
        self.metrics = metrics
        self.component = component

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] in _EXCLUDED_PATHS:
            await self.app(scope, receive, send)
            return

        status = None
        streaming = False
        completed = False
        reason = None
        started = perf_counter()
        db_timing = DatabaseTiming()
        db_token = request_db_timing.set(db_timing)
        in_flight = self.metrics.in_flight
        if in_flight is not None:
            with record_sample():
                in_flight.labels(self.component).inc()

        async def observe_receive() -> Message:
            nonlocal reason
            message = await receive()
            if message["type"] == "http.disconnect" and not completed:
                reason = "disconnect"
            return message

        async def observe_send(message: Message) -> None:
            nonlocal status, streaming, completed
            await send(message)
            if message["type"] == "http.response.start":
                status = message["status"]
                streaming = any(
                    k.lower() == b"content-type" and v.startswith(b"text/event-stream")
                    for k, v in message.get("headers", ())
                )
            elif message["type"] == "http.response.pathsend" or (
                message["type"] == "http.response.body" and not message.get("more_body", False)
            ):
                completed = True

        try:
            await self.app(scope, observe_receive, observe_send)
        except asyncio.CancelledError:
            reason = "cancelled"
            raise
        except Exception:
            reason = "error"
            if status is None:
                status = 500
            raise
        finally:
            request_db_timing.reset(db_token)
            route = route_group(scope)
            method = scope["method"] if scope["method"] in _METHODS else "other"
            status_class = f"{status // 100}xx" if status and 100 <= status <= 599 else "none"
            with record_sample():
                self.metrics.requests.labels(self.component, route, method, status_class).inc()
                if reason is not None and not completed:
                    self.metrics.interruptions.labels(self.component, route, reason).inc()
                if streaming:
                    self.metrics.stream_duration.labels(self.component, route).observe(perf_counter() - started)
                elif completed:
                    self.metrics.duration.labels(self.component, route).observe(perf_counter() - started)
                    self.metrics.db_queries_per_request.labels(self.component, route).observe(db_timing.queries)
                    self.metrics.db_time_per_request.labels(self.component, route).observe(db_timing.seconds)
                if in_flight is not None:
                    in_flight.labels(self.component).dec()


async def _sample_loop_lag(metrics: Metrics, component: str) -> None:
    loop = asyncio.get_running_loop()
    lag = metrics.loop_lag.labels(component)
    while True:
        deadline = loop.time() + 5
        await asyncio.sleep(5)
        lag.observe(max(0, loop.time() - deadline))


@asynccontextmanager
async def metrics_listener(settings: MetricsSettings, component: str) -> AsyncGenerator[None]:
    metrics = get_metrics()
    server = None
    if not metrics.multiprocess:
        try:
            server, _thread = start_http_server(settings.metrics_port, settings.metrics_host, metrics.registry)
        except OSError:
            logger.exception("Could not start the metrics listener")
    sampler = asyncio.create_task(_sample_loop_lag(metrics, component))
    try:
        yield
    finally:
        sampler.cancel()
        await asyncio.gather(sampler, return_exceptions=True)
        if server is not None:
            await asyncio.to_thread(server.shutdown)
            server.server_close()
