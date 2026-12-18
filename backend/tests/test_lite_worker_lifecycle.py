import os
from pathlib import Path
import subprocess

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/lite/worker-on-demand.sh"


@pytest.fixture
def fake_docker(tmp_path, monkeypatch):
    executable = tmp_path / "docker"
    executable.write_text("""#!/usr/bin/env bash
case "$1" in
  inspect) printf '%s\n' "$WORKER_STATE" ;;
  exec) printf '%s\n' "$QUEUE_DEPTH" ;;
  start|stop) printf '%s\n' "$*" >> "$ACTION_LOG" ;;
  *) exit 2 ;;
esac
""")
    executable.chmod(0o755)
    log = tmp_path / "actions"
    log.touch()
    monkeypatch.setenv("ACTION_LOG", str(log))
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    return log


@pytest.mark.parametrize(
    ("state", "depth", "expected"),
    [
        ("no false", "2", "start test-lite-celery-worker-1\n"),
        ("no true", "0", "stop --time -1 test-lite-celery-worker-1\n"),
        ("no false", "0", ""),
        ("no true", "1", ""),
    ],
)
def test_idle_worker_lifecycle(fake_docker, monkeypatch, state, depth, expected):
    monkeypatch.setenv("WORKER_STATE", state)
    monkeypatch.setenv("QUEUE_DEPTH", depth)
    subprocess.run(["bash", str(SCRIPT), "test-lite"], check=True, timeout=5)
    assert fake_docker.read_text() == expected


@pytest.mark.parametrize(
    ("state", "depth"),
    [("unless-stopped true", "0"), ("no true", "ERR broker unavailable")],
)
def test_unsafe_worker_state_leaves_container_alone(fake_docker, monkeypatch, state, depth):
    monkeypatch.setenv("WORKER_STATE", state)
    monkeypatch.setenv("QUEUE_DEPTH", depth)
    result = subprocess.run(["bash", str(SCRIPT), "test-lite"], check=False, capture_output=True, timeout=5)
    assert result.returncode != 0
    assert fake_docker.read_text() == ""
