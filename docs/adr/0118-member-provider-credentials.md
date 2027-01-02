# 0118. A member of a workspace can use their own provider account, and a connection keeps the one it was made under

- Status: Proposed
- Date: 2026-12-30
- Origin: #2591
- Amends: [0058](0058-workspace-provider-credentials.md)

## Context

ADR 0058 gave a workspace its own provider account, and left everyone in it sharing that one. People who keep one set of books together, such as a couple, often have a provider account each: Meu Pluggy reads only the accounts of the person who authorized them. Splitting them into two workspaces costs them the shared budgets, reports and net worth.

A connection exists only under the account that created it (ADR 0058). With more than one account in a workspace, neither the workspace nor whoever pressed Sync says which one that is.

## Decision

- `member_provider_credentials` (`backend/app/models/member_provider_credential.py`) holds the values of one member in one workspace, encrypted and never returned. They apply in that workspace only.
- **A new connection** goes under the member's own account, then the workspace's, then the instance's: `resolve_settings(session, workspace_id, user_id)` in `backend/app/services/provider_settings.py`. A member's set is taken whole, never mixed field by field with another account's.
- **An existing connection** keeps its account whoever acts on it. `BankConnection.member_account_hash` says which account of its `user_id`'s own the item lives under, as a hash of that account's ID; empty, it lives under the workspace's or the instance's, as before. `resolve_connection_settings(session, connection)` reads it, and sync, reauth, reconnect, holdings, trades and the webhook's status refresh all go through it. There is no second owner column: a connection under a member's account was always made by that member.
- A member's connection whose account is no longer the one they have here, or can't be read, leaves the provider unavailable for it. It never falls back, not even to another account of theirs. Syncing or reconnecting it answers `409 connection_account_lost`. Setting that account again brings it back, and so does disconnecting the bank and connecting it again.
- Giving a member an account leaves the connections they already have where they are. To move one, the person disconnects it keeping its accounts and connects the bank again: the new connection takes over the accounts it matches. Where a provider's account ids let a new item reuse the matching connection, the hash follows the item.
- Changing a member to another account, or removing it, is refused with `409 provider_account_change` while banks sync under it. A disconnected one doesn't count, unlike for a workspace's account: it knows which account it needs, so it can't be looked for under the new one, and keeping the member to the old account would leave deleting the bank's history as the only way out. Should they come back to that account, it can be reconnected. A new secret for the same account and the replacement of an unreadable value are allowed. The refusals of ADR 0058 count only the connections under the account being changed. All of it takes `lock_provider_accounts` first, before any row.
- A member can't be removed from the workspace, or leave it, while banks sync under their account: `409` with the code `member_bank_connections` and the banks' names. Any writer can disconnect them, which keeps the accounts and their history. The member's credentials are deleted as they leave.
- Deleting a person's account ([0047](0047-deleting-a-user-keeps-workspace-data.md)) is not held up by this: their own credentials go with them, and the connections under them are disconnected, keeping the accounts. `hold_own_provider_accounts` in `backend/app/services/user_removal_service.py` locks them before the person's row, in the order a sync and a new connection do.
- Every provider in `WORKSPACE_PROVIDERS` takes member values too. Two people can set a member's:
  - the member, for themselves, where they connect a bank: `/api/own-provider-credentials` (`backend/app/api/own_provider_credentials.py`). It takes write access to the workspace, and the person is the one signed in, never one the request names. ADR 0058 kept provider secrets from members because the workspace's are everyone's. These are only theirs, and asking an admin to type them in would mean handing the secret over.
  - an instance admin, for anyone: `/api/admin/provider-settings/{provider}/workspaces/{workspace_id}/members/{user_id}`.

  Both go through the same checks, and neither ever returns a value. On a managed instance neither can write.
- No access token sets or reads any of it. The member's routes sit outside `/api/connections` for that: with `connections:write`, a leaked token could send its owner's next bank to another provider account.
- Whoever manages a workspace from outside isn't one of its members ([0003](0003-workspace-roles-and-write-gates.md)), so the banks they connect go under the workspace's account.

## Consequences

- Code that builds a provider for a connection calls `resolve_connection_settings`, never `resolve_settings` with the workspace alone.
- Like a workspace's own client, a member's has no webhook: those connections sync on the schedule.
- A joint account both people connect is matched across their connections as any two connections of one workspace are.
- A disconnected connection of someone who left can't be reconnected, since its account left with them. Its accounts stay. If they come back with the same account it can, and with another one they connect the bank again.
- Backups leave the table out, row security covers it, and a new instance key re-encrypts it, as for the workspace's.

## Enforced by

- `backend/tests/test_provider_client_authorization.py`: who can set a client and who can't, asked of the API as each role, as someone outside, with someone else's id in the request, and with access tokens.
- `backend/tests/test_member_provider_credentials.py`: whose account each path uses, no fallback, the refusals, the routes, and what happens to a member who leaves or is deleted.
- `backend/tests/test_workspace_provider_wiring.py`: connections under the workspace's account keep using it.
- `backend/tests/test_provider_settings_postgres.py`: each change waits for the lock, a member can't leave while their bank is being connected, and a deletion waits for a connection or a sync in progress.
- `backend/tests/test_row_security_postgres.py`: the list, the refusals and the removal under the restricted role.
- `backend/tests/test_instance_secrets.py`: the re-encryption.
