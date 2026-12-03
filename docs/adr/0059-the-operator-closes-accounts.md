# 0059. The operator closes an account in two steps: a date, then the deletion

- Status: Accepted
- Date: 2026-11-29
- Origin: #2045 (issue #1974)
- Extends: [0047](0047-deleting-a-user-keeps-workspace-data.md), [0051](0051-the-operator-opens-accounts.md)

## Context

The operator of a managed instance opens accounts in one call ([0051](0051-the-operator-opens-accounts.md)) but had no way to close one when a contract ends. Deleting a user is an instance administrator's action ([0047](0047-deleting-a-user-keeps-workspace-data.md)), happens at once, and leaves the person no time to export what is theirs.

## Decision

- Closing is two operator routes, both behind `MANAGED_INSTANCE` (404 when off) and the operator token, and closed to access tokens and to instance superusers. Each takes a required reason.
- `PUT /api/operator/accounts/{id}/closing` sets `users.closing_on`, today or later. `DELETE` on the same address undoes it, at any time before the close, so an account that cannot be closed yet is never left stuck. The answer names the workspaces the person must settle first (other members and no other owner), so the operator can tell the customer the day it is scheduled.
- Until the close, the account signs in, reads and exports, and writes nothing: `WorkspaceContext.require_write()` refuses every workspace of that person with a 403 whose text says why, and MCP tools that apply changes follow the same rule. Both ask one helper, `workspace_status_service.account_write_refusal`, the place for any hold on a whole account. The workspace routes that check ownership instead of the write gate ask it too (`require_account_writable`): creating, editing and archiving a workspace and inviting a member are refused. Changing a member's role and removing a member are not, because handing a workspace to another owner, or emptying it, is how the person settles what blocks the close. `/api/users/me` carries `closing_on`: the app turns read only, shows the day above every page, and tells the person in a notification (`account_closing`, in every workspace they are in) when the day is set, moved or undone.
- `POST /api/operator/accounts/{id}/close` refuses before the date (`closing_not_due`), without a schedule (`closing_not_scheduled`) and while a workspace still has other members and no other owner (`workspaces_to_settle`, with each workspace's id and name). Otherwise it deletes as [0047](0047-deleting-a-user-keeps-workspace-data.md) says, through `user_removal_service.remove_user`: the workspaces only this person owns go, what they wrote in other people's workspaces stays, and the row becomes a closed shell when something still names it. Undoing a close is not possible.
- Before the rows go, what reaches outside ends, in the same transaction (`account_closing_service.end_outside_access`): bank connections lose their stored credentials and turn `disconnected`, and the access tokens of plugin connections are revoked. Passkeys and the person's own access tokens are personal rows that [0047](0047-deleting-a-user-keeps-workspace-data.md) deletes, shell or not. No provider has a revoke call in `BankProvider`, so the consent the person gave at the bank is not withdrawn there; it lapses at the provider's own expiry, and adding a revoke call is a new outbound call that needs its own switch ([0016](0016-outbound-calls-and-no-telemetry.md)).
- Files in storage under the deleted workspaces (transaction and invoice attachments, document readings, the invoice logo and the older logos issued invoices froze in their snapshot) are removed after the commit, best effort: a failure is logged and counted in the answer (`files_failed`), never rolls the deletion back. Stored backups of those workspaces are deleted with their schedule. Dumps the operator takes outside the app follow the operator's own retention; this decision does not reach them.
- Scheduling, undoing and closing each leave a record in `admin_access_log` ([0042](0042-admin-actions-on-accounts-leave-a-record.md)) with the operator as actor. Each one is read by the person and by the owners and managers of their workspaces, named when it is written, so the close's record outlives the memberships it takes; the close records the date, the external reference and the deleted workspaces. The log keeps the target's email, so the records outlive the account.
- A closed shell holds no `closing_on` and no `external_reference`, and its address is freed, so the operator can open an account again with the same reference and email.

## Consequences

- Jobs that write (bank sync, recurring transactions) are not held back by `closing_on`: the window is meant for reading and export, and the jobs stop with the deletion. Suspending an account ([#1970](https://github.com/securo-finance/securo/issues/1970)) is the place to stop them sooner if that is ever wanted.
- A workspace close, when it comes, reuses `end_outside_access` and the file removal.
- A person can lose the app's write access for weeks; the operator decides the date with the customer.

## Enforced by

`backend/tests/test_operator_close_account.py`: the switch and the token, schedule and undo with their records, a past date and a missing reason refused, writes refused and reads kept while scheduled, the close refused before the date and with workspaces to settle, the deletion keeping other people's workspaces and the shell, outside access ended before `remove_user` runs, files and stored backups removed, the records outliving the account, and the reference and address used again. `backend/tests/test_write_permission_coverage.py` lists the three routes as operator routes.
