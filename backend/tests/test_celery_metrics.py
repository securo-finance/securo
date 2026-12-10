import os
import subprocess
import sys

from prometheus_client import CollectorRegistry, multiprocess

from app.core.celery_metrics import queue_age
from app.core.metrics_process import prepare_directory
from app.core.queue_metrics import queue_keys


def test_queue_wait_starts_when_task_is_eligible():
    assert queue_age(100, None, 140) == 40
    assert queue_age(100, "1970-01-01T00:02:10+00:00", 140) == 10
    assert queue_age(150, None, 140) is None
    assert queue_age(100, "1970-01-01T00:02:10", 140) is None


def test_queue_priority_lists_and_prefix():
    assert queue_keys("celery", {"global_keyprefix": "test:", "priority_steps": [0, 3]}) == [
        "test:celery",
        "test:celery\x06\x163",
    ]


def test_two_processes_record_and_then_reset_metrics(tmp_path):
    prepare_directory(tmp_path)
    marker = tmp_path / "keep-this"
    marker.touch()
    command = [
        sys.executable,
        "-c",
        "from prometheus_client import Counter; Counter('securo_test_total', 'test').inc()",
    ]
    env = {**os.environ, "PROMETHEUS_MULTIPROC_DIR": str(tmp_path)}
    for _ in range(2):
        subprocess.run(command, env=env, check=True, timeout=10)
    registry = CollectorRegistry()
    multiprocess.MultiProcessCollector(registry, path=str(tmp_path))
    assert registry.get_sample_value("securo_test_total") == 2
    prepare_directory(tmp_path)
    assert registry.get_sample_value("securo_test_total") is None
    assert marker.exists()
