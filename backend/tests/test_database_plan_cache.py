"""The plan each statement is planned with, and where the setting must not go.

PostgreSQL planned the report statements once and reused the plan for every
call. A plan sized for an average call ran a report about twice as slow on an
instance with a large history (issue #584), so the application engine asks for
a plan built with the values of the call that runs it.
"""
from app.core.database import asyncpg_connect_args


def test_asyncpg_connects_with_custom_plans():
    """The setting reaches an asyncpg connection as a PostgreSQL server setting."""

    args = asyncpg_connect_args("postgresql+asyncpg://securo:secret@db:5432/securo", True)

    assert args == {"server_settings": {"plan_cache_mode": "force_custom_plan"}}


def test_jit_off_reaches_the_connection():
    """A database still running JIT compiled the larger plans of the
    transaction list with shared parts and spent more time compiling than
    running (#663). The API turns it off on its own connections."""

    args = asyncpg_connect_args("postgresql+asyncpg://securo:secret@db:5432/securo", True, jit=False)

    assert args == {"server_settings": {"plan_cache_mode": "force_custom_plan", "jit": "off"}}
    assert asyncpg_connect_args("postgresql+asyncpg://securo:secret@db:5432/securo", False, jit=False) == {
        "server_settings": {"jit": "off"}
    }


def test_jit_is_off_unless_the_instance_asks_for_it(monkeypatch):
    """Off by default, like the bundled database; DB_JIT=on (the value the
    Compose files pass) keeps the server's own. A local backend/.env must not
    decide the default, so no env file is read."""
    from app.core.config import Settings

    def db_jit() -> bool:
        return Settings(_env_file=None, _secrets_dir=None).db_jit

    monkeypatch.delenv("DB_JIT", raising=False)
    assert db_jit() is False
    monkeypatch.setenv("DB_JIT", "on")
    assert db_jit() is True
    monkeypatch.setenv("DB_JIT", "off")
    assert db_jit() is False


def test_turned_off_sends_no_server_setting():
    """Off keeps whatever the server is configured with, which is what an
    instance behind a connection pooler needs: a pooler may refuse a startup
    parameter it does not know."""

    assert asyncpg_connect_args("postgresql+asyncpg://securo:secret@db:5432/securo", False) == {}
    assert asyncpg_connect_args("postgresql+asyncpg://securo:secret@db:5432/securo", False, jit=True) == {}


def test_other_databases_never_receive_a_postgres_setting():
    """The setting belongs to PostgreSQL. The test database is SQLite, and a
    PostgreSQL URL on another driver would hand the argument to that driver."""

    assert asyncpg_connect_args("sqlite+aiosqlite:///:memory:", True) == {}
    assert asyncpg_connect_args("sqlite://", True) == {}
    assert asyncpg_connect_args("postgresql+psycopg://securo:secret@db:5432/securo", True) == {}
    assert asyncpg_connect_args("sqlite+aiosqlite:///:memory:", True, jit=False) == {}
