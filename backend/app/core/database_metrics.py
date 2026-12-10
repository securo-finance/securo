"""SQLAlchemy observations with no SQL text or parameters in the registry."""

from time import perf_counter

from prometheus_client import Gauge
from sqlalchemy import event
from sqlalchemy.engine import Engine, ExceptionContext, ExecutionContext
from sqlalchemy.exc import TimeoutError
from sqlalchemy.pool import AsyncAdaptedQueuePool, PoolProxiedConnection

from app.core.metrics import get_metrics, record_sample, request_db_timing

_VERBS = frozenset({"select", "insert", "update", "delete", "with", "set"})


class MeasuredAsyncPool(AsyncAdaptedQueuePool):
    def connect(self) -> PoolProxiedConnection:
        metrics = get_metrics()
        started = perf_counter()
        try:
            return super().connect()
        except TimeoutError:
            with record_sample():
                metrics.db_pool_timeouts.inc()
            raise
        finally:
            with record_sample():
                metrics.db_acquire.observe(perf_counter() - started)


def instrument_database(engine: Engine) -> None:
    metrics = get_metrics()

    @event.listens_for(engine, "before_cursor_execute")
    def before_cursor(_conn, _cursor, statement, _parameters, context, _executemany):
        verb = next(iter(statement.lstrip().split(maxsplit=1)), "").lower()
        context._securo_observation = (perf_counter(), verb if verb in _VERBS else "other")

    def record(context: ExecutionContext | None, outcome: str) -> None:
        start = getattr(context, "_securo_observation", None)
        if context is None or start is None:
            return
        delattr(context, "_securo_observation")
        timestamp, operation = start
        seconds = perf_counter() - timestamp
        with record_sample():
            metrics.db_queries.labels(operation, outcome).inc()
            metrics.db_query_duration.labels(operation).observe(seconds)
        timing = request_db_timing.get()
        if timing is not None:
            timing.queries += 1
            timing.seconds += seconds

    @event.listens_for(engine, "after_cursor_execute")
    def after_cursor(_conn, _cursor, _statement, _parameters, context, _executemany):
        record(context, "success")

    @event.listens_for(engine, "handle_error")
    def handle_error(context: ExceptionContext):
        record(context.execution_context, "error")

    pool = engine.pool
    if isinstance(pool, MeasuredAsyncPool) and not metrics.multiprocess:
        connections = Gauge(
            "securo_db_pool_connections", "Open database connections held by the API pool.",
            ("state",), registry=metrics.registry,
        )
        connections.labels("idle").set_function(pool.checkedin)
        connections.labels("checked_out").set_function(pool.checkedout)
