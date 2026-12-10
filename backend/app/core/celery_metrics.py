"""Separate scheduler, broker publication, and worker attempt observations."""

import logging
from datetime import datetime
from functools import lru_cache
from time import perf_counter, time

from celery import Celery, signals
from prometheus_client import Counter, Gauge, Histogram, start_http_server

from app.core.config import Settings
from app.core.metrics import get_metrics, record_sample

logger = logging.getLogger(__name__)

_PUBLISHED = "securo_metrics_published_at"
_JOB = "securo_metrics_job"
_OUTCOMES = {"SUCCESS": "success", "FAILURE": "failure", "RETRY": "retry", "REVOKED": "revoked"}
_TASKS = frozenset({
    "backfill_primary_amounts", "categorize_workspace", "detect_recurring_on_new_transactions",
    "extract_document", "first_look", "ingest_doc", "refresh_pluggy_item_status",
    "run_agent_routine", "run_plugin_routines", "sync_plugin_connection", "sync_single_connection",
})


class CeleryMetrics:
    def __init__(self) -> None:
        metrics = get_metrics()
        registry = metrics.registry
        self.published = Counter(
            "securo_celery_publications_total", "Broker publish attempts.",
            ("task", "outcome"), registry=registry,
        )
        self.started = Counter(
            "securo_celery_task_started_total", "Celery task attempts that started.",
            ("task",), registry=registry,
        )
        self.completed = Counter(
            "securo_celery_task_attempts_total", "Celery task attempts with a terminal result.",
            ("task", "outcome"), registry=registry,
        )
        self.duration = Histogram(
            "securo_celery_task_duration_seconds", "Celery attempt duration.",
            ("task",), buckets=(0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300),
            registry=registry,
        )
        self.queue_wait = Histogram(
            "securo_celery_queue_wait_seconds", "Time from eligibility for pickup to task start.",
            ("queue",), buckets=(0.1, 0.5, 1, 2.5, 5, 15, 30, 60, 120, 600), registry=registry,
        )
        self.beat_last_publish = None if metrics.multiprocess else Gauge(
            "securo_celery_beat_last_publish_timestamp_seconds", "Last successful Beat publish.",
            ("job",), registry=registry,
        )


@lru_cache(maxsize=1)
def _metrics() -> CeleryMetrics:
    return CeleryMetrics()


def task_label(app: Celery, name: str | None) -> str:
    name = name or ""
    leaf = name.rsplit(".", 1)[-1]
    known = any(entry["task"] == name for entry in app.conf.beat_schedule.values())
    internal = name.startswith(("app.tasks.", "app.agents.tasks."))
    return leaf if internal and (known or leaf in _TASKS) else "other"


def queue_age(published: object, eta: object, now: float) -> float | None:
    if not isinstance(published, (float, int)) or not 0 < published <= now:
        return None
    if eta:
        try:
            scheduled = datetime.fromisoformat(str(eta))
            if scheduled.tzinfo is None:
                return None
            published = max(published, scheduled.timestamp())
        except (ValueError, OverflowError, OSError):
            return None
    return now - published if published <= now else None


class MeasuredCelery(Celery):
    def send_task(self, name, *args, **kwargs):
        try:
            return super().send_task(name, *args, **kwargs)
        except Exception:
            with record_sample():
                _metrics().published.labels(task_label(self, name), "error").inc()
            raise


def install_celery_metrics(app: Celery, settings: Settings) -> None:
    is_beat = False
    declared_jobs = frozenset(app.conf.beat_schedule)
    for job, entry in app.conf.beat_schedule.items():
        options = entry.setdefault("options", {})
        options.setdefault("headers", {})[_JOB] = job

    def start_beat_listener(**_kwargs):
        nonlocal is_beat
        is_beat = True
        try:
            start_http_server(settings.metrics_port, settings.metrics_host, get_metrics().registry)
        except OSError:
            logger.exception("Could not start the Celery Beat metrics listener")
        if settings.metrics_queue_depth_enabled:
            from app.core.queue_metrics import start_queue_observer

            start_queue_observer(app, settings)

    def before_publish(headers=None, **_kwargs):
        if headers is not None:
            headers[_PUBLISHED] = time()

    def after_publish(sender=None, headers=None, **_kwargs):
        metrics = _metrics()
        metrics.published.labels(task_label(app, sender), "success").inc()
        job = (headers or {}).get(_JOB)
        if is_beat and isinstance(job, str) and job in declared_jobs and metrics.beat_last_publish is not None:
            metrics.beat_last_publish.labels(job).set_to_current_time()

    def task_started(sender=None, **_kwargs):
        if sender is None:
            return
        request = sender.request
        request._securo_started = perf_counter()
        metrics = _metrics()
        metrics.started.labels(task_label(app, sender.name)).inc()
        headers = request.headers or {}
        age = queue_age(headers.get(_PUBLISHED), request.eta, time())
        if age is not None:
            routing_key = (request.delivery_info or {}).get("routing_key")
            # Only the configured default queue is a label. Other routes can
            # be user controlled and are collected in one fixed bucket.
            queue = "default" if routing_key == app.conf.task_default_queue else "other"
            metrics.queue_wait.labels(queue).observe(age)

    def task_finished(sender=None, state=None, **_kwargs):
        if sender is None:
            return
        started = getattr(sender.request, "_securo_started", None)
        if started is None:
            return
        metrics = _metrics()
        task = task_label(app, sender.name)
        metrics.completed.labels(task, _OUTCOMES.get(state, "other")).inc()
        metrics.duration.labels(task).observe(perf_counter() - started)

    signals.beat_init.connect(start_beat_listener, weak=False)
    signals.before_task_publish.connect(before_publish, weak=False)
    signals.after_task_publish.connect(after_publish, weak=False)
    signals.task_prerun.connect(task_started, weak=False)
    signals.task_postrun.connect(task_finished, weak=False)
