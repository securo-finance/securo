# 0095. On-demand Celery for Lite

- Status: Accepted
- Date: 2026-12-17
- Extends: [0094](0094-manual-bank-sync-and-lite-maintenance.md)
- Extended by: [0096](0097-manual-maintenance-and-no-resident-worker-for-lite.md), which folds the override below into the Lite profile itself

## Context

On a Raspberry Pi 3 shared with Calibre-Web and AdGuard Home, the initial Lite profile peaked at 561.2 MiB idle. An idle diagnostic with only Celery stopped peaked at 445.5 MiB. The API handles manual bank sync and queues follow-up jobs in Redis.

## Decision

- A Compose override makes the solo worker opt-in and disables its automatic container restart. Create the worker container after starting the rest of the stack. (Folded into the Lite profile by ADR 0097.)
- `scripts/lite/worker-on-demand.sh` checks the dedicated Redis broker's default Kombu priority queues and unacknowledged delivery index. The systemd timer runs it every 30 seconds. Pending work starts the existing worker container. When the broker is empty, a warm shutdown lets the current job finish. Later publications stay in Redis until a subsequent poll.
- The maintenance timers publish from the backend container, which is available between worker runs. Task bodies, acknowledgements, visibility timeout, results, broker persistence and the database schema follow the existing Lite profile.
- An operator stops the worker timer during a backup or upgrade and recreates the stopped worker container after an upgrade.

## Enforced by

`backend/tests/test_lite_worker_lifecycle.py` covers start, stop, continued operation with queued work and refusal to act on an always-running worker or an invalid broker response.
