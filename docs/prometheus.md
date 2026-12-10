# Prometheus metrics

Metrics are disabled by default. When enabled, the backend reports HTTP counts and duration, interrupted response and streaming duration metrics, and process statistics from a separate `/metrics` listener. Keep it reachable only by your collector. Metrics contain bounded operational labels.

Use `securo_db_queries_per_request` and `securo_db_time_per_request_seconds` alongside HTTP latency to find expensive report paths. The latter is cumulative statement time, so overlapping queries may sum to more than elapsed request time. Pool acquisition includes pre-ping and initial connection work. Use dependency metrics to compare Redis rate limiting, storage operations and bank provider calls. Each provider metric counts a whole SDK operation, which can include multiple requests.

For a directly installed backend, set `METRICS_ENABLED=true`. It binds to `127.0.0.1:9100` by default. Use `METRICS_HOST` and `METRICS_PORT` to match your collector's network. Start one API process per listener.

For a single-worker Compose deployment, use the metrics overlay and attach a collector to the same network. The overlay exposes the metrics port to that network without publishing it on the host.

```sh
docker compose -f docker-compose.prod.yml -f docker-compose.metrics.yml up -d
```

In Kubernetes enable `metrics.enabled`. A private ClusterIP Service per instrumented component has a port named `metrics`. Set `metrics.scrape.mode` to `annotations` for a collector that discovers annotated Services, `serviceMonitor` for Prometheus Operator, or `none` for a collector you configure manually. Supply any required monitor selector labels in `metrics.serviceMonitor.additionalLabels`. Make sure your Prometheus instance selects the release namespace.

The chart uses a separate port from the API and leaves the public ingress routing as-is. Use your existing network policies to restrict cluster access to the collector.
