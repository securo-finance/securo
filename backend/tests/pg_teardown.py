"""Teardown statements for the PostgreSQL tests that survive autovacuum.

`DROP SCHEMA ... CASCADE` and `DROP OWNED BY` lock every table of a test's
schema one after another. Autovacuum may be working on one of those tables
at that moment, and Postgres then answers one side with a deadlock
(SQLSTATE 40P01). The statements only clean up, so they run again in a
fresh transaction instead of failing the test.
"""
from __future__ import annotations

import asyncio

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

DEADLOCK_DETECTED = "40P01"
ATTEMPTS = 5


def _is_deadlock(error: DBAPIError) -> bool:
    return getattr(error.orig, "sqlstate", None) == DEADLOCK_DETECTED


async def run_teardown(engine: AsyncEngine, *statements: str) -> None:
    """Run the statements in one transaction, again on a deadlock."""
    for attempt in range(1, ATTEMPTS + 1):
        try:
            async with engine.begin() as conn:
                for statement in statements:
                    await conn.exec_driver_sql(statement)
            return
        except DBAPIError as error:
            if attempt == ATTEMPTS or not _is_deadlock(error):
                raise
            await asyncio.sleep(0.1 * attempt)
