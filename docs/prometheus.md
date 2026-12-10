# Prometheus metrics

Metrics are disabled by default. When enabled, the backend reports HTTP counts and duration, interrupted response and streaming duration metrics, and process statistics from a separate `/metrics` listener. Keep it reachable only by your collector. Metrics contain bounded operational labels.

Use `securo_db_queries_per_request` and `securo_db_time_per_request_seconds` alongside HTTP latency to find expensive report paths. The latter is cumulative statement time, so overlapping queries may sum to more than elapsed request time. Pool acquisition includes pre-ping and initial connection work. Use dependency metrics to compare Redis rate limiting, storage operations and bank provider calls. Each provider metric counts a whole SDK operation, which can include multiple requests.

For a directly installed backend, set `METRICS_ENABLED=true`. It binds to `127.0.0.1:9100` by default. Use `METRICS_HOST` and `METRICS_PORT` to match your collector's network. Start one API process per listener.

For Compose, use the metrics overlay and attach a collector to the same network. Scrape `backend-metrics:9100`, `celery-worker-metrics:9100` and `celery-beat:9100`. The first two collectors aggregate files from all child processes, including when `WEB_CONCURRENCY` exceeds one. Use one Compose replica per writer volume. Helm uses a separate worker volume per pod. Scrape health on a worker sidecar is distinct from the worker container's health.

```sh
docker compose -f docker-compose.prod.yml -f docker-compose.metrics.yml up -d
```

In Kubernetes enable `metrics.enabled`. A private ClusterIP Service per instrumented component has a port named `metrics`. Set `metrics.scrape.mode` to `annotations` for a collector that discovers annotated Services, `serviceMonitor` for Prometheus Operator, or `none` for a collector you configure manually. Supply any required monitor selector labels in `metrics.serviceMonitor.additionalLabels`. Make sure your Prometheus instance selects the release namespace.

The chart uses a separate port from the API and leaves the public ingress routing as-is. Use your existing network policies to restrict cluster access to the collector.

Beat publishes its last dispatch time per scheduled job. Worker counts distinguish successful, failed and retried attempts. The wait histogram records time from publish or a future ETA, whichever is later. Set `METRICS_QUEUE_DEPTH_ENABLED=true` on Beat to additionally poll the default Redis queue. If needed, set `METRICS_QUEUE_REDIS_URL` from a Secret with access only to `LLEN` on the configured queue's priority lists. Check observer freshness before using queue depth. The depth cannot include messages already reserved by a worker.

When MCP and plugins are enabled they have scrape Services of their own. For an installation using the chart's plugin NetworkPolicies, set `metrics.pluginScraper.namespace` and `metrics.pluginScraper.podLabels` to permit only the intended collector. A proxy sees connection outcomes at the network boundary and exposes no destination labels.

`securo_bank_sync_resource_total` reports transaction and statement observations independently of the overall sync result. In particular, `empty_card_feed_with_bills` means that the current transaction fetch returned no rows for a card with statement headers. It is a lead for diagnosis, since a quiet period or statement import can explain it. `securo_import_rows_total` reports outcomes after a file import commits. Backup results and MCP RPC errors also have separate counters.

Import the [Grafana dashboard](monitoring/grafana.json) and choose a Prometheus-compatible datasource. The [Compose scrape example](monitoring/prometheus.compose.yml) can load the [example alert rules](monitoring/alerts.yml) from the same directory. Adjust the target selectors for your deployment and calibrate the thresholds with local traffic. Check rules with `promtool test rules docs/monitoring/alerts.test.yml`.
