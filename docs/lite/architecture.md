# Securo Lite architecture

Deployment for a Raspberry Pi 3 Model B running 64-bit Raspberry Pi OS Lite and Docker Compose. See the [Phase 1 dependency audit](dependency-audit.md), the [installation guide](installation.md) and the [benchmark results](benchmarks.md).

## Deployment

Use a standalone `docker-compose.lite.yml` and `.env.lite.example`. Pin a compatible backend/frontend release pair or the same fork revision for both images. Build and publish ARM64 artifacts away from the Pi if the selected release predates the Lite changes. Keep the existing Vite-to-Nginx production image so deployment is pull and run.

| Component | Initial configuration to validate |
| --- | --- |
| FastAPI | One Uvicorn worker. The API pool starts at 2 with overflow of 2. Check ordinary requests alongside a long-running sync and allow room for task engines, migrations and administrator access. |
| PostgreSQL | Keep PostgreSQL 16, pgvector and the named data volume. Defaults are `shared_buffers=64MB`, `work_mem=2MB`, `maintenance_work_mem=64MB`, `max_connections=20`, `max_parallel_workers_per_gather=0` and JIT off. Leave durability settings at safe upstream defaults. Treat `work_mem` as per plan operation and benchmark sorting, index creation and restore before finalizing values. |
| Migrations | One-shot `alembic upgrade head` after PostgreSQL health, plus a head check before API and worker entry. Smoke-test a fresh volume and an upgrade or restore using the selected image pair. |
| Worker | Celery `--pool=solo --concurrency=1 --disable-prefetch` with the upstream result handling. |
| Redis | Keep Redis on the Compose network. Use a named volume with AOF, periodic fsync and no eviction of broker, lock and authentication keys. Measure rewrite peaks and verify queue recovery after interruption. |
| Frontend | Publish a single explicit LAN interface or loopback bind. Keep upstream upload and sync proxy behavior. For LAN credentials and passkeys, use a trusted HTTPS origin and the corresponding `FRONTEND_URL`, for example through a LAN TLS proxy or a private tunnel. Trust only the actual proxy chain and keep DB, Redis, backend and worker ports unpublished. [Upstream proxy guidance](../../docs/adr/0024-client-ip-behind-trusted-proxies.md). |
| Storage and logs | Persist PostgreSQL, attachments and managed backup files. Rotate container logs at 10 MB with three files per container. Keep a separate protected backup of the instance and test restoration on disposable volumes. |

Use upstream configuration for the agents/MCP and plugins off switches and omit their services. Keep built-in categories, rules and rule-pack updates. Use local storage by default. Leave Pluggy webhooks blank and preserve outbound access to Pluggy and any enabled FX or market price sources. Start with on-demand FX where it meets the instance's currency requirements. Keep scheduled FX and both restamp passes available for an operator who turns automatic maintenance back on. Keep core asset price refresh and asset growth as page actions. The Tesouro pre-load is off in Lite (the first bond search pays the cold cost); measure that effect on BRL workspaces before revisiting. See [outbound call policy](../../docs/adr/0016-outbound-calls-and-no-telemetry.md).

Lite sets `BANK_SYNC_AUTOMATIC_ENABLED=false` to suppress startup dispatch, scheduled sweeps and the Pluggy webhook. The worker also ignores stale bank jobs. `PLUGGY_ITEM_REFRESH_ENABLED=false` skips the unsupported Meu Pluggy PATCH while keeping the existing UI sync, provider reads and business rules. [Manual sync and maintenance ADR](../../docs/adr/0094-manual-bank-sync-and-lite-maintenance.md).

Lite also sets `MAINTENANCE_AUTOMATIC_ENABLED=false` and `TESOURO_PRELOAD_ENABLED=false`: no periodic maintenance runs on a clock, and no startup downloads the Tesouro CSV. [Manual maintenance ADR](../../docs/adr/0097-manual-maintenance-and-no-resident-worker-for-lite.md).

### Manual maintenance

The jobs the hourly sweep used to wake a worker for now run when asked:

- **From their pages** — generate pending and detect recurring (Recurring page), refresh prices and apply growth rules (Assets page), evaluate notifications (Notifications page, writers only), issue a recurring invoice (schedule page), run a backup (Backups page). Each runs inline in the API, scoped to the workspace the request was authorized to write to, so none of them needs a resident worker to answer the click.
- **From the host** — `python -m app.lite_maintenance <job>` inside the backend container dispatches one job (`recurring`, `detection`, `invoices`, `growth`, `prices`, `notifications`, `rule-packs`, `backups`, or the ordered `fx` chain under scheduled FX) through the same short-lived dispatcher the timers use. A host lock serializes publication, units log each publication and retry transient failures, and queued messages expire after their cadence interval.
- **Rule packs** keep their API-startup dispatch — the only moment packs change — and lose the hourly entry.
- **Event-driven recurring detection** after a UI bank sync or file import still queues to the broker; the manual Detect button covers a missed or debounced run at once. Test a failed enqueue separately because deferred state can only catch work already recorded as pending.
- Keep bank sync, webhook work, plugins, agent routines and external delivery outside this schedule.

The hourly/daily/FX timer units remain in the tree for an operator who flips `MAINTENANCE_AUTOMATIC_ENABLED` back on; the maintenance unit passes `--automatic`, and while it is off that timer dispatch publishes nothing. An explicit manual `fx` dispatch (no `--automatic`) still publishes under scheduled FX. The one retained schedule is the twice-daily backups timer (03:15 and 15:15 — a single daily check can land just before a workspace's due instant and skip a whole day): it publishes the `backups` cadence regardless of the switch, and each workspace's own backup schedule still decides what is due.

The task acknowledgement behavior follows the upstream worker. A periodic publication retry can duplicate a batch. The existing task implementations protect financial writes and the next run checks due work again.

### On-demand worker

The Lite profile's worker is never resident: it is created stopped under the `on-demand` profile and a host timer polls the broker every 30 seconds, starting it while queued event work waits and stopping it gracefully (warm shutdown) once the broker is empty. Manual maintenance above runs inline and does not need it; the worker exists for the queued jobs — recurring detection after a sync or import, document extraction. The API stays up throughout. [On-demand Celery ADR](../adr/0095-on-demand-celery-for-lite.md), folded into the profile by [ADR 0097](../../docs/adr/0097-manual-maintenance-and-no-resident-worker-for-lite.md).

## Validation

Use the [benchmark procedure](benchmarks.md) and the automated topology, migration, runtime, workspace and concurrency checks under `scripts/lite/`. Measure cold and warmed workloads on the Pi, including API sync overlapping worker maintenance.

## Phase 4 decision

Only consider these changes after the Pi run misses a target and identifies which component accounts for the peak.

1. If Nginx and its interaction with the API materially affect the budget, benchmark `FRONTEND_DIST_PATH` with the same build and client workload. The static route already exists. Verify TLS, upload controls, caching and client IP behavior before removing Nginx.
2. If a resident Celery process materially affects memory, evaluate a sequential local executor with PostgreSQL-backed job ownership, bounded leases, retry state, recovery and observability. Keep workspace binding and transaction boundaries. Profile the current inline API sync independently, since a worker replacement leaves that path in the API.
3. If removing Redis is still useful, replace and verify the authentication windows and one-time state, queue and restart semantics, rule-pack coordination and market-data controls identified in the audit. Preserve existing auth and financial integrity guarantees through failure tests.
