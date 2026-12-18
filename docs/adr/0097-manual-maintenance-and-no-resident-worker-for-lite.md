# 0097. Manual maintenance and no resident worker for Lite

- Status: Accepted
- Date: 2026-12-17
- Qualifies: [0094](0094-manual-bank-sync-and-lite-maintenance.md), [0095](0095-on-demand-celery-for-lite.md)
- Supersedes in part: the retained hourly schedule of [0094](0094-manual-bank-sync-and-lite-maintenance.md)

## Context

On the Raspberry Pi 3 acceptance host the always-on Celery worker was the largest single idle cost (139.6 MiB RSS against the API's 42.9 MiB), and every hourly timer woke it to run jobs that mostly change nothing between runs: rule packs change only with an image upgrade, FX restamps only matter under scheduled FX (Lite defaults to on-demand), and generation, prices, growth, detection and notification evaluation are each idempotent catch-ups whose work a person can ask for when they open the relevant page. The on-demand override of ADR 0095 removed the resident worker only for operators who knew to add it, and the hourly timers still rebuilt a warmed worker heap every hour.

## Decision

- `MAINTENANCE_AUTOMATIC_ENABLED=false` removes the periodic maintenance entries from Beat and makes the Lite dispatcher's timer cadences (`hourly`, `daily`, `fx`, invoked with `--automatic` by the systemd unit) publish nothing. It defaults to `true`; the standard deployment is unchanged. Tasks stay registered, so manual dispatch works in both worlds.
- The Lite profile sets it `false` and ships no hourly/daily/FX timer in its install path. Manual runs reuse the existing page buttons (`POST /recurring-transactions/generate`, `POST /assets/refresh-prices`, `POST /backups/run`, per-schedule invoice generation) and gain three where none existed: `POST /recurring-transactions/detect`, `POST /assets/apply-growth-rules` and `POST /notifications/evaluate`, each scoped to the workspace the request was authorized to write to and each running its service inline, so no worker is needed to answer the click. `python -m app.lite_maintenance <job>` remains the operator's manual dispatch for every job, plus `fx` as the ordered chain under scheduled FX.
- Rule packs keep their API-startup dispatch (the only moment packs change) and lose the hourly entry in manual mode; the Redis fingerprint already makes a current refresh one read.
- Scheduled backups are the one retained schedule: a twice-daily timer unit (03:15 and 15:15, opt-in on the host) publishes the `backups` cadence regardless of the automatic switch, because on a single-board host a forgotten backup is the one manual-mode failure that loses data. Twice daily rather than once: eligibility is `last_run + period`, and `last_run` is stamped after the archive build, minutes after the check that started it — a check landing just before the due instant would otherwise phase-lock against that stamp and skip whole days. `run_scheduled_backups` therefore treats a backup due within one hour as due (`_DUE_EARLY_GRACE`); running up to an hour early costs nothing. The per-workspace schedule inside the task still decides what is due. The `backups` dispatch chains notification evaluation after the check, so a recorded failure is told before the next successful archive clears its timestamp — on a manual profile, nothing else would evaluate in between.
- The Tesouro Direto pre-load at API startup gains `TESOURO_PRELOAD_ENABLED` (default `true`); Lite sets it `false` so a startup never downloads the CSV into memory for a search that may not happen.
- The Celery worker leaves the resident Lite profile: `docker-compose.lite.yml` carries it under the `on-demand` profile with `restart: "no"` (the ADR 0095 override file is folded in and removed), created stopped and woken by the 30-second host poller only while the broker holds queued event work (recurring detection after a sync or import, document extraction). Removing the worker service entirely was evaluated and deferred: those queued jobs have no inline caller yet, and a run-once consumer still peaks at the same import cost while it drains — the saving is the idle process, which the on-demand profile already returns. Redis stays: rate limits, auth windows and locks need it independent of any worker.
- A manual profile accepts stale-by-default data: generated recurring items, growth values, prices and notifications appear when the person opens the page and asks, not on a clock. The standard deployment keeps its schedules.

## Enforced by

`backend/tests/test_lite_maintenance.py` (automatic cadences publish nothing, manual jobs and the backups cadence still dispatch), `backend/tests/test_manual_maintenance.py` (workspace scoping and the write gate on the three new endpoints), `backend/tests/test_lite_worker_lifecycle.py`, and `scripts/lite/validate.py` (manual flags set, worker profiled and stopped).
