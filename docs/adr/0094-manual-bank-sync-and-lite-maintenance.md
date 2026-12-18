# 0094. Manual bank sync and maintenance in the Lite deployment

- Status: Accepted
- Date: 2026-12-17
- Qualifies: [0007](0007-background-work-on-celery.md)

## Context

The bank sweep runs at API startup as well as on Celery Beat. A Raspberry Pi can read a Meu Pluggy mirror on demand from the Accounts screen and still needs recurring transactions, quotes and scheduled backups to run on time.

## Decision

- `BANK_SYNC_AUTOMATIC_ENABLED=false` gates the API startup dispatch, periodic bank sweep, and Pluggy webhook. Workers ignore previously queued bank jobs in this mode. The UI still uses the existing authenticated connection sync and workspace write gate.
- `PLUGGY_ITEM_REFRESH_ENABLED=false` skips Pluggy's item refresh request. The sync still reads all applicable data from Pluggy. Both settings default to true in the standard deployment.
- `docker-compose.lite.yml` disables automatic sync and defaults the Pluggy refresh switch to false. A solo worker consumes Redis jobs. Systemd timers send the retained maintenance tasks through `backend/app/lite_maintenance.py`. Rate refresh and both FX restamps run as a chain when scheduled FX is enabled. The job expiry matches the dispatch cadence.
- The alternate scheduler reuses the existing task implementations and database semantics. Its retry unit is one publication batch. On an interrupted batch the next attempt may publish a task twice. Periodic tasks must remain idempotent for financial writes under repeated execution. The regular production deployment retains Beat for maintenance.

## Enforced by

`backend/tests/test_startup_sync_dispatch.py`, `backend/tests/test_sync_tasks.py`, `backend/tests/test_connections_api.py` and `backend/tests/test_lite_maintenance.py`.
