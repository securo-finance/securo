# 0052. A suspended workspace is read and exported, never written

- Status: Accepted
- Date: 2026-11-25
- Extends: [0003](0003-workspace-roles-and-write-gates.md)

## Context

The administrator of an instance with several workspaces had no way to stop one without deleting it or disabling its people. Archiving is the owner's choice and hides the workspace from its own members, and disabling a user also locks them out of every other workspace they belong to.

## Decision

- `workspaces.status` is `active` or `suspended` (`WorkspaceStatus` in `backend/app/models/workspace.py`), with `status_changed_at`. Only an instance administrator changes it, through `/api/admin/workspaces`. It is separate from `is_archived`.
- The change carries a required reason and leaves a record in `admin_access_log` in the same transaction, the way every administrative action does ([0042](0042-admin-actions-on-accounts-leave-a-record.md)). The workspace's owners and its manager can read it, and the frontend asks for the reason in the confirmation dialog, for suspending and for reactivating. The administrator's list names the same people before the change: each workspace carries its owners' emails and, when it is managed, its manager's (`manager`), and the search finds a workspace by either, so a managed workspace with no owner member is not a blank row.
- `WorkspaceContext.require_write()` refuses every role, the owner included, with a 403 whose text says why. The role is checked first, so a viewer still gets the read-only message. MCP tools that apply changes follow the same rule.
- The workspace routes that check ownership inside the handler refuse a rename, a new member and a role change. Leaving, removing a member and archiving stay open.
- A write that starts in another workspace and lands here, a linked member's settlement, is refused as well.
- Reading and every export keep working, for the same people as before.
- Scheduled and background jobs that write (bank sync, plugin sync and routines, recurring transactions, invoice schedules, asset prices and growth, notification evaluation, pruning and delivery, document extraction, and agent knowledge ingest) leave suspended workspaces out with `in_active_workspace()`, or check `is_suspended()` when they act on one row and hold it active with `hold_active()` before writing. A job already queued checks again when it runs: once per row or step it processes, before each outbound provider call during a multi-chunk document read, and a bank sync also after it holds the connection lock, so a workspace suspended mid-run takes none of the writes still ahead.

## Consequences

- A new scheduled job that writes workspace data adds one of the two. Nothing forces it: the write gate covers routes, not jobs.
- Reactivating resumes the schedules where they stopped, so recurring transactions and invoice schedules catch up on the periods they missed.
- External notification delivery ([0041](0041-in-app-notifications.md)) stays intentionally at-least-once across a mid-send suspension: `notification_channels._send` does not hold `FOR UPDATE` (or `hold_active()`'s shared row lock) across the outbound `channel.send()` network call, which would stall or block suspension on slow or hanging third-party endpoints, and this ADR's zero-writes-while-suspended invariant forbids writing `sent` once the workspace is suspended. If suspension lands after `channel.send()` succeeds and before the outcome commits, the delivery row stays `pending` and may be sent again after reactivation (the same at-least-once semantics as a worker crash before commit, unless the notification was read, resolved, or superseded meanwhile).
- FX restamps and scheduled backups keep running: the first keeps what is read right, the second is an export.
- The status belongs to the workspace. Its owner can still use, or create, another one.

## Enforced by

`backend/tests/test_workspace_status.py`: each transition, the list naming and finding a managed workspace by its manager, reads and export while suspended, each job with the workspace suspended and active, and the record a change leaves (a missing reason is a 422 that changes nothing; one with it is `workspace.status` in the log with `changes` and the owner as a viewer).
