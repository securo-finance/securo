"""A pooler that refuses plan_cache_mode must not take the API down.

PgBouncer in transaction mode refuses unknown startup parameters, and the
setting is on by default since issue #584. The engine retries once without it,
warns, and keeps connecting without it.
"""
import logging

import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.database import connect_without_refused_session_settings, refuses_session_setting


class ProtocolViolationError(Exception):
    """Stands in for asyncpg's error of the same name."""


def _engine_behind_refusing_pooler(attempts: list[dict], refused: str = "plan_cache_mode"):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")

    # What asyncpg_connect_args hands the driver on PostgreSQL.
    @event.listens_for(engine.sync_engine, "do_connect")
    def _with_plan_setting(dialect, conn_rec, cargs, cparams):
        cparams["server_settings"] = {"plan_cache_mode": "force_custom_plan", "jit": "off"}

    real_connect = engine.dialect.connect

    def pooler_connect(*cargs, **cparams):
        attempts.append(dict(cparams))
        if "server_settings" in cparams:
            raise ProtocolViolationError(f"unsupported startup parameter: {refused}")
        return real_connect(*cargs, **cparams)

    engine.dialect.connect = pooler_connect  # type: ignore[method-assign]
    connect_without_refused_session_settings(engine)
    return engine


@pytest.mark.asyncio
async def test_connects_without_the_setting_when_the_pooler_refuses_it(caplog):
    attempts: list[dict] = []
    engine = _engine_behind_refusing_pooler(attempts)
    try:
        with caplog.at_level(logging.WARNING, logger="app.core.database"):
            async with engine.connect() as connection:
                assert await connection.scalar(text("select 1")) == 1
        assert [("server_settings" in a) for a in attempts] == [True, False]
        assert "plan_cache_mode" in caplog.text
        assert "DB_JIT=on" in caplog.text

        # Later connections go straight without it, with no new warning.
        caplog.clear()
        await engine.dispose()
        async with engine.connect() as connection:
            assert await connection.scalar(text("select 1")) == 1
        assert [("server_settings" in a) for a in attempts] == [True, False, False]
        assert caplog.text == ""
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_a_refused_jit_drops_the_settings_too():
    """PgBouncer names the first parameter it does not know, which may be jit
    (#663): the engine connects again without either setting."""
    attempts: list[dict] = []
    engine = _engine_behind_refusing_pooler(attempts, refused="jit")
    try:
        async with engine.connect() as connection:
            assert await connection.scalar(text("select 1")) == 1
        assert [("server_settings" in a) for a in attempts] == [True, False]
    finally:
        await engine.dispose()


def test_only_a_refusal_of_the_setting_triggers_the_retry():
    assert refuses_session_setting(
        ProtocolViolationError("unsupported startup parameter: plan_cache_mode")
    )
    assert refuses_session_setting(
        Exception('unrecognized configuration parameter "plan_cache_mode"')
    )
    assert refuses_session_setting(ProtocolViolationError("unsupported startup parameter: jit"))
    assert not refuses_session_setting(Exception("password authentication failed"))
    assert not refuses_session_setting(Exception("unsupported startup parameter: search_path"))
