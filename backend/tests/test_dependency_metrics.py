from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import DBAPIError

from app.core import database_metrics, dependency_metrics, metrics


def test_sqlalchemy_metrics_count_attempts_and_hide_sql(monkeypatch):
    registry = metrics.Metrics()
    monkeypatch.setattr(database_metrics, "get_metrics", lambda: registry)
    engine = create_engine("sqlite://")
    database_metrics.instrument_database(engine)
    timing = metrics.DatabaseTiming()
    token = metrics.request_db_timing.set(timing)
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 'sensitive-data'"))
            with pytest.raises(DBAPIError):
                connection.execute(text("SELECT * FROM private_table"))
    finally:
        metrics.request_db_timing.reset(token)
        engine.dispose()
    assert timing.queries == 2
    assert timing.seconds >= 0
    assert registry.registry.get_sample_value(
        "securo_db_queries_total", {"operation": "select", "outcome": "success"},
    ) == 1
    assert registry.registry.get_sample_value(
        "securo_db_queries_total", {"operation": "select", "outcome": "error"},
    ) == 1
    assert "private_table" not in repr(list(registry.registry.collect()))


async def test_dependency_metrics_preserve_timeout(monkeypatch):
    registry = metrics.Metrics()
    monkeypatch.setattr(dependency_metrics, "get_settings", lambda: SimpleNamespace(metrics_enabled=True))
    monkeypatch.setattr(metrics, "get_metrics", lambda: registry)

    @dependency_metrics.observe_dependency("pluggy", "transactions")
    async def fetch():
        raise httpx.ReadTimeout("sensitive-provider-url")

    with pytest.raises(httpx.ReadTimeout):
        await fetch()
    assert registry.registry.get_sample_value("securo_dependency_requests_total", {
        "dependency": "pluggy", "operation": "transactions", "outcome": "timeout",
    }) == 1
    assert "sensitive-provider-url" not in repr(list(registry.registry.collect()))
