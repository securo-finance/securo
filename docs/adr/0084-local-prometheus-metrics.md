# 0084. Export optional Prometheus metrics on a local listener

- Status: Proposed
- Date: 2026-12-10

## Context

A healthy HTTP probe gives self-hosted operators little evidence about slow routes, recurring jobs, or incomplete bank syncs.

## Decision

- Enable the feature explicitly through `METRICS_ENABLED`. When disabled, load no metric collectors at runtime.
- Use a separate scrape listener and bounded, fixed labels. Suppress raw paths, user and account identifiers, financial data, SQL, and exception messages.
- Collect in memory or from local multiprocess storage. The scrape path performs no external requests. The operator controls the collector and retains its data on their own infrastructure under [ADR 0016](0016-outbound-calls-and-no-telemetry.md).
- Ship optional discovery for Helm and an internal Compose example.

## Verification

Test route labels and exceptions, the chart's discovery modes, and the default disabled path.
