from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from httpx import ASGITransport, AsyncClient

from app.core.config import Settings
from app.core.metrics import HTTPMetricsMiddleware, Metrics


def test_metrics_flag_defaults_to_off():
    assert Settings(_env_file=None).metrics_enabled is False


async def test_http_metrics_bound_labels_and_exclude_probes():
    app = FastAPI()
    metrics = Metrics()
    app.add_middleware(HTTPMetricsMiddleware, metrics=metrics, component="api")

    @app.get("/api/transactions/{transaction_id}")
    def transaction(transaction_id: str):
        return {"transaction_id": transaction_id}

    @app.get("/api/health")
    def health():
        return {"status": "healthy"}

    @app.get("/api/dashboard/summary")
    def failing():
        raise ValueError("private exception message")

    @app.get("/api/agents/stream")
    def stream():
        return StreamingResponse(iter(["data: complete\n\n"]), media_type="text/event-stream")

    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        assert (await client.get("/api/transactions/private-token")).status_code == 200
        assert (await client.get("/private-token")).status_code == 404
        assert (await client.get("/api/health")).status_code == 200
        assert (await client.get("/api/dashboard/summary")).status_code == 500
        assert (await client.get("/api/agents/stream")).status_code == 200

    registry = metrics.registry
    request = "securo_http_requests_total"
    assert registry.get_sample_value(request, {
        "component": "api", "route": "transactions", "method": "GET", "status_class": "2xx",
    }) == 1
    assert registry.get_sample_value(request, {
        "component": "api", "route": "unmatched", "method": "GET", "status_class": "4xx",
    }) == 1
    assert registry.get_sample_value(request, {
        "component": "api", "route": "dashboard_summary", "method": "GET", "status_class": "5xx",
    }) == 1
    assert registry.get_sample_value("securo_http_in_flight_requests", {"component": "api"}) == 0
    assert registry.get_sample_value("securo_http_stream_duration_seconds_count", {
        "component": "api", "route": "agents",
    }) == 1
    requests = next(family for family in registry.collect() if family.name == "securo_http_requests")
    assert sum(sample.value for sample in requests.samples if sample.name == request) == 4
    assert "private-token" not in repr(requests.samples)
