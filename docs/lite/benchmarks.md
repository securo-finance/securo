# Securo Lite validation and benchmarks

The Raspberry Pi 3 Model B is the acceptance host. Targets for whole-system memory use are **below 500 MB idle**, **below 700 MB during normal operation**, and **below 800 MB at sync peak**. The numbers are decimal MB. In the script's MiB units the limits are 476.8, 667.6 and 762.9 MiB respectively. Require zero OOM kills and no sustained swap activity or memory pressure. Run against native ARM64 images on 64-bit Raspberry Pi OS Lite.

## Method

Use a disposable Compose project and synthetic records for repeatable tests. Include accounts, a credit card with bills, rule-categorized transactions, budgets, recurring items, and both provider-valued and market-priced investments. Use an isolated real Meu Pluggy connection when verifying provider behavior. Record its account/transaction/holding counts and history size, without saving provider IDs, response bodies, or credentials. Keep host-side CSVs outside the repo.

Record the hardware, OS/kernel, container engine, image digests or local image IDs, database revision, swap configuration and sample interval. Record whether prices are cold or warm, whether a timer ran, and whether host or unrelated services were active. The sampler writes `/proc/meminfo` values in KiB and reports `MemTotal - MemAvailable` in MiB. It also records swap pages, major faults, memory pressure time and kernel OOM counters. A single snapshot of allocated swap does not show whether the system is thrashing.

Capture container memory separately with `docker stats --no-stream` at comparable idle and load points, and per-process PSS/RSS with `python3 scripts/lite/memory_snapshot.py` at idle, warmed idle and mid-job (the Pi kernel reports no cgroup memory, so `docker stats` alone attributes nothing there). Inspect `docker compose ps -a`, container restart counts and the Docker event stream for OOM and restarts. Run Docker CLI snapshots in a separate pass if their overhead affects startup or short operations. Keep the test browser on a different machine for Pi runs. Repeat representative scenarios three times and preserve maxima as well as typical times.

```sh
umask 077
results="$(mktemp -d)"
python3 scripts/lite/benchmark.py --output "$results/os-baseline.csv" --seconds 60
python3 scripts/lite/benchmark.py --output "$results/startup.csv" -- \
  docker compose --env-file .env.lite -f docker-compose.lite.yml up -d --wait
docker compose --env-file .env.lite -f docker-compose.lite.yml --profile on-demand create celery-worker
python3 scripts/lite/validate.py --runtime --require-arm64
python3 scripts/lite/benchmark.py --output "$results/idle.csv" --seconds 300
```

Run the baseline before starting the containers. Add `--limit-mb 500`, `700`, or `800` for the corresponding Pi run to enforce the memory target. The sampler also exits unsuccessfully after any detected kernel OOM kill. For registry images, also use `validate.py --arm64-manifests`. For locally loaded images, the runtime ARM64 check reads the image architecture of each running service. For browser scenarios, start the sampler with `--seconds` long enough to cover the operation, note start and end times, and use a separate results file for each run. For a long backup or restore, supply the measured command after `--`. It returns the wrapped command's exit status.

| Scenario | Workload and verification |
| --- | --- |
| Idle | Sample after all services have settled for five minutes. Repeat after sync, price refresh and backups have completed to capture retained memory. |
| Startup | Measure pulled-image boot with `up -d --wait`. Also measure a restart with existing volumes. Check the migration and API health gates and the worker's ready log. Scope Compose to the disposable project. |
| Migrations | On a clean database, run the Compose migrate service separately while sampling. Check Alembic head and both extensions. Repeat from a backed-up older revision when testing a release upgrade. |
| Initial bank sync | From Accounts, authorize an item in a new workspace and measure the first import. Check balances, bills, categories, and transaction counts against the fixture/provider. |
| Subsequent sync | Click Sync with the same available data and verify that there are no duplicate transactions or holdings. Repeat after a provider refresh to verify new rows and balances. Measure once with the manual maintenance buttons (generate, detect, prices, growth, evaluate) pressed in turn, with no worker resident. |
| Investment sync | Use an item with investments enabled and both assets and trades. Measure a cold lookup and subsequent sync. Check units, values, ledger entries and price freshness. Include a daily market-price task in the normal-operation run. |
| Dashboard and normal operation | Load Dashboard, Budgets and Reports in the browser with warmed and cold browser caches. Check data visibility. Record navigation timings and collect representative samples while changing a category and loading a report. |
| Concurrent users | Create a shared workspace with an owner and viewer and an owner-only private workspace. The validator checks the shared reads, private access denial and the viewer write gate. Repeat with two and four requests in flight. |
| Backup and restore | Create and restore a configured workspace backup including a test attachment. Measure the full logical dump and attachment archive, and restore both in a fresh project by following the installation guide. Compare row counts, balances, credentials usability and attachment contents. |
| Unexpected restart | On the disposable stack, record counts, then interrupt a long sync with `docker compose --env-file .env.lite -f docker-compose.lite.yml kill -s SIGKILL backend` and start the stack again. Check login and Alembic head. Retry the sync and compare counts and totals. Repeat with active maintenance and a Redis restart to check due work catches up. Check OOM events separately from intentional kills. |

For the automated concurrent check, supply the owner and viewer bearer tokens and both workspace IDs in environment variables `LITE_OWNER_TOKEN`, `LITE_VIEWER_TOKEN`, `LITE_SHARED_WORKSPACE` and `LITE_PRIVATE_WORKSPACE`. Use a private terminal and environment, and clear the variables afterwards. The validator sends them only to the configured base URL and never follows a redirect.

```sh
python3 scripts/lite/benchmark.py --output "$results/dashboard-load.csv" -- \
  python3 scripts/lite/validate.py --sessions --requests 100 --concurrency 4
```

At the end of each run, record peak host memory, duration, swap-in/out deltas, OOM and restart events and the correctness checks. Sustained swap-in/out over multiple successive samples with stalled operations or sustained memory PSI fails the run. Compare absolute whole-system use to the stated targets. A development VM can verify behavior and the sampling procedure, and its memory totals are environment-specific.

## Results

### Raspberry Pi 3 shared-host baseline

On a Raspberry Pi 3 Model B Rev 1.2 running Debian 13 with ARM64 kernel `6.18.50+rpt-rpi-v8`, a 60-second run sampled at 0.5-second intervals measured host memory of **379.2 MiB at the start and peak, and 378.3 MiB at the end**. Calibre-Web and AdGuard Home were running. Docker and Securo were absent during this sample. No swap-in/out or OOM kills were recorded. This baseline leaves **97.6 MiB** before the 500 MB whole-system idle target.

### Raspberry Pi 3 initial Securo profile

Docker 26.1.5 and Compose 2.26.1 ran the isolated ARM64 stack with both existing services still active. PostgreSQL applied the migrations, `vector` and `pgcrypto` were present, Redis responded, and the backend and proxied frontend passed the runtime check.

| Pi scenario | Duration | Start / peak / end host memory | Swap pages in / out |
| --- | ---: | ---: | ---: |
| Docker daemon before starting Securo containers | 60.0 s | 421.6 / 531.4 / 351.7 MiB | 5,766 / 62,483 |
| First launch including database migrations | 216.2 s | 343.0 / 611.2 / 544.2 MiB | 3,240 / 29,232 |
| Five-minute idle sample after settling | 300.0 s | 545.9 / 561.2 / 541.1 MiB | 168 / 1,892 |
| Idle diagnostic with only the Securo Celery worker stopped | 120.0 s | 427.1 / 445.5 / 427.1 MiB | 146 / 0 |
| Seed 10,000 synthetic transactions and 15 assets | 82.2 s | 553.9 / 713.2 / 528.8 MiB | 335 / 5,148 |
| Seeded normal-use workload with the worker running | 83.4 s | 545.2 / 719.6 / 659.9 MiB | 45,778 / 22,540 |

The initial profile exceeded the 500 MB idle target. The kernel reported no OOM kills during these runs. Swap was zram, so the page counts describe memory moved to and from compressed swap. The Pi's kernel exposed no cgroup memory controller and Docker reported zero for container memory. A later process-level snapshot showed 139.6 MiB RSS for the Celery worker and 42.9 MiB RSS for the API. RSS excludes swapped-out pages and can double-count pages shared by processes. The acceptance limits use the whole-system samples above.

Stopping only the test stack's Celery worker brought the two-minute peak under 500 MB. This was a diagnostic run with background processing temporarily unavailable. The worker was restarted afterward.

The seeded workload made 60 authenticated requests at concurrency three across the dashboard, transactions, income and expenses, net worth, budgets, and assets. Every request succeeded. The median was 3,227 ms and the slowest request was 11,019 ms. This run exceeded the 700 MB normal-operation target and showed substantial swap activity in both directions. It recorded no OOM kills. Live Meu Pluggy sync remains unverified.

### Raspberry Pi 3 on-demand Celery

The on-demand override passed the ARM64 runtime validator. Eight scheduled maintenance jobs were queued from the API container while Celery was stopped. All survived a restart of the test Redis broker, ran successfully after Celery woke, and the worker exited cleanly on an empty broker. Calibre-Web and AdGuard Home remained active.

| Pi scenario with 30-second queue checks | Duration | Start / peak / end host memory | Swap pages in / out |
| --- | ---: | ---: | ---: |
| Initial idle after maintenance and settling | 300.0 s | 445.8 / 480.8 / 448.7 MiB | 118 / 0 |
| Same 60 requests over the 10,000-transaction fixture | 80.7 s | 451.5 / 648.6 / 617.6 MiB | 50,665 / 0 |
| Idle after the normal-use workload | 300.0 s | 611.6 / 635.8 / 616.8 MiB | 56 / 0 |

The normal-use run passed the 700 MB limit at 680.1 MB peak, with all requests succeeding. The median request was 3,349 ms and the slowest was 8,286 ms. There were zero OOM kills and zero swap-outs in these samples. The workload faulted previously swapped pages back into memory. Initial idle peaked at 504.2 MB, and warmed idle peaked at 666.7 MB with Celery stopped. Both exceeded the 500 MB idle target.

### Raspberry Pi 3 manual maintenance profile

The ADR 0097 profile (manual maintenance, no resident worker) on the same
host, fresh volumes, seeded with the 0.1-scale fixture. The backend image
built on the Pi; the frontend image was assembled on the Pi from a dist
built off-device over the baseline runtime image, because the Pi rebooted
twice during the on-device JS typecheck/build step under sustained load —
build the frontend away from the Pi, as the installation guide says. The
runtime validator passed (manual flags set, worker created stopped under
its profile). No timers were installed; the worker poller was run by hand
for the wake check below.

Per-process PSS at cold idle (`scripts/lite/memory_snapshot.py`): uvicorn
214.9 MiB, Postgres 68.9 MiB as an RSS sum (shared buffers counted per
backend process, so the true PSS is lower), Nginx 8.8 MiB, Redis 7.0 MiB,
and no worker process at all. The older pi-check backend measured 213.9
MiB PSS cold after a restart and 242.2 MiB warmed, so the API's import
footprint — not heap growth — is the largest fixed cost in either profile.

Every manual job ran through its page endpoint against the seeded data:
generate 200 in 0.4 s, detect 200 (29.6 s first run, 18–19 s after;
created 0), apply-growth-rules 200 in 0.1 s, notifications evaluate 204,
refresh-prices 200. Detection is the heavy one: uvicorn PSS went
215.3 MiB cold → 225.6 MiB after one detect → 225.7 MiB after the next,
a stable plateau. `MALLOC_ARENA_MAX=2` was tried as a control and changed
nothing (215.1 → 225.4 → 225.6 MiB), so it was not adopted.

Host idle samples (Calibre-Web and AdGuard Home still running, zero OOM
kills both): cold idle peaked at 570.8 MiB (598 MB) over 120 s; warmed
idle after seeding and pressing every manual job peaked at 623.8 MiB
(654 MB) over 180 s. Both miss the 500 MB idle target — with a ~379 MiB
host baseline and a ~215 MiB API process, scheduling changes alone cannot
reach it; the next lever is the API's own import footprint, not the
timers. The worker wake check passed: the poller started the stopped
worker within one 30 s poll, the queued rule-pack refresh (up to date)
and price refresh succeeded, and the worker exited 0 warm once the broker
drained. Dispatching `hourly` with automatic maintenance off printed the
disabled message and published nothing.

### Development host smoke test

One run on x86-64 WSL2, kernel `6.18.58.1-microsoft-standard-WSL2`, using Docker Compose 2.39.4 against rootless Podman. Matching Securo images were built for x86-64 from the working checkout. PostgreSQL was at Alembic revision 171 with `vector` and `pgcrypto`. The fixture contained two users, three workspaces, and one manually seeded transaction. BRL cache warmup was disabled for this host run. These figures include all Linux VM activity and use 0.5-second sampling.

| Measured operation | Duration | Start / peak / end host memory |
| --- | ---: | ---: |
| Same-host baseline before stack startup | 10.0 s | 1,340.5 / 1,348.7 / 1,345.1 MiB |
| Clean startup including all migrations | 24.7 s | 1,341.2 / 1,664.5 / 1,660.5 MiB |
| Idle with the synthetic fixture | 20.0 s | 1,801.9 / 1,811.7 / 1,777.4 MiB |
| Workspace access checks and 100 dashboard requests at concurrency four | 9.6 s | 1,780.3 / 2,006.1 / 1,914.8 MiB |
| Logical dump and attachment archive, including stopping and restarting writers | 27.3 s | 1,896.2 / 1,896.2 / 1,727.9 MiB |
| Restore and health checks in a second project with the source stack running | 39.2 s | 1,723.1 / 2,342.4 / 2,299.7 MiB |
| Idle API and Redis killed, restarted, then checked with two authenticated clients | 25.2 s | 1,825.4 / 2,427.4 / 2,023.1 MiB |

No swap-in or swap-out pages and no kernel OOM kills were recorded during these samples. A separate post-load container snapshot reported 253.7 MB for FastAPI, 168.0 MB for Celery, 71.3 MB for PostgreSQL, 14.4 MB for Nginx and 7.1 MB for Redis. These are the container engine's figures and should be kept separate from the host-wide memory samples. The 100 dashboard requests had a median of 208 ms and a maximum of 645 ms. The owner and viewer had the expected workspace access and the viewer could not write.

The restored database matched the source on user, workspace, membership and transaction counts, transaction total and attachment hash. Fresh logins and restored workspace access passed. Startup queued the rule-pack job without dispatching a bank sweep. The worker completed the hourly and daily maintenance batches. The restart drill killed idle services, and full native Pi runs still need to measure interrupted live sync, investment sync, operating-system timer catch-up, and backup and restore with representative data. The mocked API regression exercises manual Pluggy sync, provider throttling, and repeat import without duplicate transactions.
