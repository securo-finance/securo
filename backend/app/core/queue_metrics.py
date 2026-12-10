"""Observe Redis ready lists using a fixed set of keys and no message reads."""

import logging
from threading import Event, Thread
from urllib.parse import urlsplit

from celery import Celery
from kombu.transport.redis import PRIORITY_STEPS
from prometheus_client import Gauge
from redis import Redis
from redis.exceptions import RedisError

from app.core.config import Settings
from app.core.metrics import get_metrics

logger = logging.getLogger(__name__)


def queue_keys(queue: str, options: dict) -> list[str]:
    prefix = options.get("global_keyprefix", "")
    separator = options.get("sep", "\x06\x16")
    steps = options.get("priority_steps", PRIORITY_STEPS)
    return [prefix + (f"{queue}{separator}{priority}" if priority else queue) for priority in steps]


def start_queue_observer(app: Celery, settings: Settings) -> None:
    url = settings.metrics_queue_redis_url.get_secret_value() or app.conf.broker_url
    if not isinstance(url, str) or urlsplit(url).scheme not in {"redis", "rediss"}:
        logger.warning("Queue metrics require a Redis broker URL")
        return
    keys = queue_keys(app.conf.task_default_queue, app.conf.broker_transport_options)
    registry = get_metrics().registry
    depth = Gauge("securo_celery_queue_ready_messages", "Ready messages in the default queue priority lists.",
                  registry=registry)
    up = Gauge("securo_celery_queue_observer_up", "Whether the last ready queue observation succeeded.",
               registry=registry)
    freshness = Gauge("securo_celery_queue_last_success_timestamp_seconds", "Last successful queue observation.",
                      registry=registry)

    def poll() -> None:
        wait = Event()
        with Redis.from_url(url, socket_timeout=2, socket_connect_timeout=2) as redis:
            while True:
                try:
                    with redis.pipeline(transaction=False) as pipe:
                        for key in keys:
                            pipe.llen(key)
                        depth.set(sum(pipe.execute()))
                    up.set(1)
                    freshness.set_to_current_time()
                except RedisError:
                    up.set(0)
                wait.wait(30)

    Thread(target=poll, name="securo-queue-metrics", daemon=True).start()
