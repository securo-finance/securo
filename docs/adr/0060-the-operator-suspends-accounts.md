# 0060. The operator suspends an account across the workspaces it created

- Status: Accepted
- Date: 2026-11-29
- Origin: #1970
- Extends: [0042](0042-admin-actions-on-accounts-leave-a-record.md), [0049](0049-hosted-usage-quotas.md), [0052](0052-suspended-workspaces.md)

## Context

[0052](0052-suspended-workspaces.md) lets an instance administrator suspend one workspace: it is read and exported, and nothing writes into it. On a managed instance the operator is a different person from the customer's administrator ([0049](0049-hosted-usage-quotas.md)) and deals with an account and every workspace it holds, not with one workspace. Going above the limits is not this: that pauses sync and leaves the workspaces writable ([0055](0055-quota-excess-pauses-sync.md)).

## Decision

- Two operator routes, behind `MANAGED_INSTANCE` (404 when off) and `OPERATOR_TOKEN` (404 when unset), closed to access tokens and to instance superusers: `PUT /api/operator/accounts/{id}/suspension` suspends, `DELETE` on the same address lifts it. Each takes a required reason. The answer lists the workspaces that carry the mark.
- The state is `users.suspended_at`, and the same stamp on `workspaces.account_suspended_at` of every workspace the account created (`created_by_user_id`), archived ones included, so reopening one does not escape it. A workspace the account was invited into belongs to its creator and is not touched.
- A workspace the account creates while suspended is born suspended (`workspace_service.create_workspace` copies the stamp), rather than refused: creating stays possible and nothing is written into it. The creation reads the stamp under a shared lock on the account row, and the suspension locks that row for update first, so a workspace created meanwhile is either marked by the suspension or born marked.
- The mark is kept apart from the administrator's `workspaces.status`. Every check reads both, so either one holds the workspace and lifting one leaves the other in place.
- One place answers whether a write is held and why: `write_hold` in `backend/app/services/workspace_status_service.py`. `WorkspaceContext.require_write()` and the MCP gate (`authorize_call` in `backend/mcp_server/auth.py`) ask it. The scheduled jobs go through the same module's `in_active_workspace`, `is_suspended` and `hold_active`, and the workspace routes that check ownership through `require_not_suspended`; all of them read the mark. Another reason to hold writes later is one more line in `write_hold`, and, if jobs must stop for it too, a mark the job checks read.
- The person sees the notice [0052](0052-suspended-workspaces.md) adds: `/api/workspaces` reports the workspace as `suspended`, and a refused write answers the same text. It says nothing about why.
- Each change leaves one record in `admin_access_log` ([0042](0042-admin-actions-on-accounts-leave-a-record.md)), `account.suspension`, with the operator as actor, the reason and the workspaces. The account reads it at `/api/access-log/mine`, and so do the owners and the manager of those workspaces, who stop writing there too. Asking for the state the account already has changes nothing and leaves no record.
- The operator's account lookup carries `suspended_at`.

## Consequences

- The account still signs in, reads, exports and deletes its data.
- An administrator who looks at a workspace in the admin list sees its own `status`; a workspace held only by the operator reads `active` there.
- Members invited into a suspended account's workspace stop writing there; their own workspaces are untouched.

## Enforced by

`backend/tests/test_operator_account_suspension.py`: the switch and the token, the reason, every created workspace following and an invited one not, reads and export kept, a workspace created meanwhile, the two suspensions not lifting each other, the record and who reads it, the MCP gate and the scheduled jobs. `backend/tests/test_write_permission_coverage.py` lists the two routes as operator routes.
