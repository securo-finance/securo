# 0076. Detected recurring records are created when transactions land

- Status: Accepted
- Date: 2026-12-07
- Origin: #2328
- Extends: [0007](0007-background-work-on-celery.md), [0041](0041-in-app-notifications.md)

## Context

Securo already finds recurring patterns in the transactions (`backend/app/services/recurring_detector_service.py`), but only shows them as suggestions on the forecast and in the first-run finding. A person who connects a bank or imports a statement still has to make every recurring record by hand, although the history that just arrived already says which charges repeat. Making records unasked has costs of its own: a wrong one is noise in the Recurring page and the forecast, the detection reads a whole year of a workspace, and a sync runs every hour.

## Decision

- **One entry point.** `detect_and_create_recurring` in `backend/app/services/recurring_detection_service.py` runs one detection for the accounts that got new transactions. It is run by the Celery task `detect_recurring_on_new_transactions` in `backend/app/tasks/recurring_tasks.py`, queued by `queue_detection` after the caller commits, and only when new transactions were added:
  - `connection_service.sync_connection` (trigger `sync`, or `first_sync` when the connection never synced before), which also carries a plugin connection's records (`backend/app/plugins/connections.py`, run by `backend/app/tasks/plugin_tasks.py`);
  - `connection_service.handle_oauth_callback`, a first sync;
  - `import_service.import_transactions` (trigger `import`, with the import log's id).
  Queueing never fails the caller: an error is logged and swallowed.
- **Cost.** A first sync, and an import of `FULL_RUN_MIN_IMPORTED` (20) rows or more, run in full. Any other run waits 24 hours after the workspace's last one (`DEBOUNCE_WINDOW`). The time is kept in `recurring_detection_states`, one row per workspace, locked by the run, so it holds without Redis.
- **What becomes a record.** The detector's own thresholds hold, plus stricter ones next to it (`AUTO_CREATE_*`, `meets_auto_create_thresholds`): a weekly, monthly, quarterly, semiannual or annual cadence; enough charges for that cadence; every amount within 20% of the median, so a utility bill passes and a supermarket's purchases do not; no two charges closer than half a cadence; the last one no older than 1.5 cadences. Transfers are already left out by the detector (`counts_as_pnl`), and credit card accounts are not read at all.
- **No duplicates.** A pattern that matches any record of the workspace, however it was made (normalized name or `detected_key`, direction, cadence, amount within the same band), is skipped. Two runs that race are kept apart by the unique `uq_recurring_tx_detected_key` (workspace, `detected_key`, type): the second insert fails inside a savepoint and is skipped.
- **The record.** `auto_generate=False`, so nothing is written until the real charge is matched; `source="detected"` (null for a record a person made); `import_log_id` when an import's run created it; amount and currency from the pattern's own transactions (ADR 0008); it starts at the next expected charge, on or after `app_today()` (ADR 0009); `workspace_id` set (ADR 0002).
- **Dismissal.** A person who deletes a detected record (`recurring_transaction_service.delete_recurring_transaction`) writes a `recurring_dismissals` row (workspace, merchant key, direction), and that pattern is never created again.
- **Undo import.** `DELETE /api/import-logs/{id}` (`backend/app/services/import_log_service.py`) deletes the import's transactions, then `forget_import` deletes the detected records that import's run created unless the transactions left still show the pattern. It writes no dismissal: the person undid an import, not the record.
- **Notification** (ADR 0041, an event): `recurring_detected`, module recurring, told to whoever can write (owner, editor, manager), once per run that created at least one record (`dedup_key` `recurring_detected:<run id>`). `data` holds `count`, `recurring_ids`, `trigger` and `assistant` (whether `AGENTS_ENABLED` is on), and the client words it: "Your assistant found..." with agents on, "We found..." without. Its action opens `/recurring?source=detected`, where those records carry a "Detected" label.

## Consequences

- A sync or import that adds rows costs one queued task; most of them stop at the debounce.
- New ways for transactions to land queue a run the same way, after their commit.
- The tables `recurring_detection_states` and `recurring_dismissals` are not backed up: the first starts again, and without the second a restored workspace may detect a dismissed pattern once more. A restored detected record loses its `import_log_id`.
- The forecast's suggestions keep the looser thresholds; only records made unasked use the stricter ones.

## Enforced by

`backend/tests/test_recurring_detection.py` (queueing after the commit from each entry point and a failing queue, full and debounced runs, the thresholds, duplicates, credit cards, dismissal, undo import, idempotency, the notification), `backend/tests/test_provider_plugins.py` (a plugin connection's sync), `backend/tests/test_workspace_boundary_schema.py`, `backend/tests/test_schema_matches_migrations_postgres.py` (migration 159), `frontend/src/pages/recurring.test.tsx`, `frontend/src/lib/notification-text.test.ts`.
