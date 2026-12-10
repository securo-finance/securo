from types import SimpleNamespace

from prometheus_client import generate_latest

from app.core import metrics, operation_metrics


def test_operation_labels_are_bounded_and_count_only_rows(monkeypatch):
    registry = metrics.Metrics()
    monkeypatch.setattr(operation_metrics, "get_settings", lambda: SimpleNamespace(metrics_enabled=True))
    monkeypatch.setattr(metrics, "get_metrics", lambda: registry)
    operation_metrics._collectors.cache_clear()
    try:
        operation_metrics.bank_resource("pluggy", "transactions", "credit_card", "empty_card_feed_with_bills")
        operation_metrics.bank_resource("plugin:custom-provider", "private-resource", "private-account", "err-secret")
        operation_metrics.imported_rows("csv", 8, 2, 1)
        operation_metrics.backup_results(2, 0, 1)
        operation_metrics.mcp_result("tools/call", True, 0.1)
        operation_metrics.egress_result(403)
        exposition = generate_latest(registry.registry).decode()
        for secret in ("private-account", "private-resource", "err-secret", "custom-provider"):
            assert secret not in exposition
        assert registry.registry.get_sample_value("securo_import_rows_total", {
            "format": "csv", "outcome": "imported",
        }) == 8
        assert registry.registry.get_sample_value("securo_mcp_calls_total", {
            "method": "tools/call", "outcome": "error",
        }) == 1
        assert registry.registry.get_sample_value("securo_plugin_egress_connections_total", {
            "outcome": "policy_denied",
        }) == 1
    finally:
        operation_metrics._collectors.cache_clear()
