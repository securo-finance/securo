"""Record operational outcomes at the app boundary without business data labels."""

from collections.abc import Callable
from functools import lru_cache, wraps
from typing import ParamSpec

from app.core.config import get_settings
from app.core.metrics_settings import get_local_metrics_settings

_BANKS = frozenset({"pluggy", "enable_banking", "simplefin"})
_ACCOUNT_TYPES = frozenset({"checking", "savings", "credit_card", "investment", "loan", "wallet"})
_RESOURCES = frozenset({"accounts", "bills", "transactions", "holdings"})
_SYNC_OUTCOMES = frozenset({
    "fetched", "empty", "partial", "rate_limited", "error", "expired",
    "action_required", "refreshed", "skipped", "empty_card_feed_with_bills",
})
_FORMATS = frozenset({"csv", "ofx", "qif", "camt", "pdf"})
_RPC_METHODS = frozenset({"initialize", "tools/list", "tools/call", "ping", "server/discover"})
P = ParamSpec("P")


def _record(fn: Callable[P, None]) -> Callable[P, None]:
    @wraps(fn)
    def guarded(*args: P.args, **kwargs: P.kwargs) -> None:
        if get_settings().metrics_enabled:
            from app.core.metrics import record_sample

            with record_sample():
                fn(*args, **kwargs)

    return guarded


@lru_cache(maxsize=1)
def _collectors():
    from prometheus_client import Counter, Histogram

    from app.core.metrics import get_metrics

    registry = get_metrics().registry
    return (
        Counter(
            "securo_bank_sync_resource_total", "Bank resource observations during a sync.",
            ("provider", "resource", "account_type", "outcome"), registry=registry,
        ),
        Counter(
            "securo_bank_sync_attempts_total", "Bank sync outcomes recorded by the service.",
            ("provider", "outcome"), registry=registry,
        ),
        Histogram(
            "securo_bank_sync_duration_seconds", "Elapsed duration of a bank sync attempt.",
            ("provider",), buckets=(0.1, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300), registry=registry,
        ),
        Counter(
            "securo_import_rows_total", "Rows accounted for by committed imports.",
            ("format", "outcome"), registry=registry,
        ),
        Counter(
            "securo_backup_results_total", "Outcomes from scheduled application backups.",
            ("outcome",), registry=registry,
        ),
        Counter(
            "securo_mcp_calls_total", "MCP operations and RPC outcomes.",
            ("method", "outcome"), registry=registry,
        ),
        Histogram(
            "securo_mcp_call_duration_seconds", "MCP operation duration.",
            ("method",), registry=registry,
        ),
        Counter(
            "securo_plugin_egress_connections_total", "Plugin egress handshake outcomes.",
            ("outcome",), registry=registry,
        ),
    )


def _bank(provider: str) -> str:
    return provider if provider in _BANKS else "plugin" if provider.startswith("plugin:") else "other"


@_record
def bank_resource(provider: str, resource: str, account_type: str, outcome: str) -> None:
    samples, *_ = _collectors()
    samples.labels(
        _bank(provider),
        resource if resource in _RESOURCES else "other",
        account_type if account_type in _ACCOUNT_TYPES else "other",
        outcome if outcome in _SYNC_OUTCOMES else "other",
    ).inc()


@_record
def bank_result(provider: str, outcome: str, seconds: float) -> None:
    _, counts, duration, *_ = _collectors()
    safe_provider = _bank(provider)
    counts.labels(safe_provider, outcome if outcome in _SYNC_OUTCOMES else "other").inc()
    duration.labels(safe_provider).observe(seconds)


@_record
def imported_rows(detected_format: str, imported: int, skipped: int, excluded: int) -> None:
    _, _, _, counts, *_ = _collectors()
    label = detected_format.lower()
    label = label if label in _FORMATS else "other"
    for outcome, count in (("imported", imported), ("skipped", skipped), ("excluded", excluded)):
        counts.labels(label, outcome).inc(count)


@_record
def backup_results(created: int, skipped: int, errors: int) -> None:
    _, _, _, _, counts, *_ = _collectors()
    for outcome, count in (("created", created), ("skipped", skipped), ("error", errors)):
        counts.labels(outcome).inc(count)


@_record
def mcp_result(method: str, failed: bool, seconds: float) -> None:
    _, _, _, _, _, counts, duration, _ = _collectors()
    method = method if method in _RPC_METHODS else "other"
    counts.labels(method, "error" if failed else "success").inc()
    duration.labels(method).observe(seconds)


def egress_result(status: int) -> None:
    if get_local_metrics_settings().metrics_enabled:
        from app.core.metrics import record_sample

        with record_sample():
            *_, counts = _collectors()
            outcome = {
                200: "accepted", 400: "invalid", 403: "policy_denied",
                405: "invalid", 407: "unauthorized", 502: "unreachable",
            }.get(status, "other")
            counts.labels(outcome).inc()


@lru_cache(maxsize=1)
def _agent_metrics():
    from prometheus_client import Counter, Histogram

    from app.core.metrics import get_metrics

    registry = get_metrics().registry
    return (
        Counter("securo_agent_runs_total", "Agent runs by outcome.", ("outcome",), registry=registry),
        Histogram(
            "securo_agent_run_duration_seconds", "Agent run duration.",
            buckets=(0.1, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300), registry=registry,
        ),
        Histogram("securo_agent_first_output_seconds", "Time to the first text or tool event.", registry=registry),
    )


@_record
def agent_result(status: str, seconds: float) -> None:
    counts, duration, _ = _agent_metrics()
    status = status if status in {"done", "failed", "cancelled", "interrupted"} else "other"
    counts.labels(status).inc()
    duration.observe(seconds)


@_record
def agent_first_output(seconds: float) -> None:
    _, _, first_output = _agent_metrics()
    first_output.observe(seconds)
