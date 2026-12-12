"""alembic/env.py hands DATABASE_URL to alembic's ConfigParser, where "%" is
interpolation syntax. A percent-encoded password (docs/deploy-render.md) must
still run the migrations."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parent.parent

_SCRIPT = """
from alembic import command
from alembic.config import Config

cfg = Config("alembic.ini")
command.upgrade(cfg, "base:001", sql=True)
print("URL=" + cfg.get_main_option("sqlalchemy.url"))
"""


@pytest.mark.parametrize("password", ["p%40ss", "100%25", "plain"])
def test_migrations_accept_a_percent_encoded_password(password):
    url = f"postgresql+asyncpg://securo:{password}@localhost:5432/securo"
    env = {**os.environ, "DATABASE_URL": url, "SECRET_KEY": "test-" + "k" * 40}
    # Offline (--sql) mode runs env.py without reaching a database.
    result = subprocess.run(
        [sys.executable, "-c", _SCRIPT],
        cwd=BACKEND,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    # The URL alembic connects with is the one given, not the escaped form.
    assert f"URL={url}" in result.stdout
