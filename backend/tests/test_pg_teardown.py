"""The PostgreSQL teardown runs again after a deadlock with autovacuum."""
from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any, cast

import pytest
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from tests import pg_teardown
from tests.pg_teardown import run_teardown

pytestmark = pytest.mark.asyncio


class _PgError(Exception):
    def __init__(self, sqlstate: str):
        super().__init__(sqlstate)
        self.sqlstate = sqlstate


class _Engine:
    """Fails the first statements with the given SQLSTATEs, then succeeds."""

    def __init__(self, *failures: str):
        self.failures = list(failures)
        self.committed: list[list[str]] = []

    @asynccontextmanager
    async def begin(self):
        ran: list[str] = []
        engine = self

        class _Conn:
            async def exec_driver_sql(self, statement: str) -> None:
                if engine.failures:
                    raise DBAPIError(statement, None, cast(Any, _PgError(engine.failures.pop(0))))
                ran.append(statement)

        yield _Conn()
        self.committed.append(ran)


@pytest.fixture(autouse=True)
def _no_wait(monkeypatch):
    async def _sleep(_seconds):
        return None

    monkeypatch.setattr(pg_teardown.asyncio, "sleep", _sleep)


async def test_a_deadlock_runs_the_statements_again():
    engine = _Engine("40P01", "40P01")
    await run_teardown(cast(AsyncEngine, engine), "DROP OWNED BY r", "DROP ROLE r")
    assert engine.committed == [["DROP OWNED BY r", "DROP ROLE r"]]


async def test_other_errors_are_not_retried():
    engine = _Engine("42704")
    with pytest.raises(DBAPIError):
        await run_teardown(cast(AsyncEngine, engine), "DROP ROLE r")
    assert engine.committed == []


async def test_a_deadlock_that_keeps_coming_back_fails():
    engine = _Engine(*["40P01"] * pg_teardown.ATTEMPTS)
    with pytest.raises(DBAPIError):
        await run_teardown(cast(AsyncEngine, engine), "DROP ROLE r")
    assert engine.committed == []
