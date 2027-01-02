# 0062. Joining a workspace takes an invitation the person accepts

- Status: Accepted
- Date: 2026-11-30
- Origin: #2097 (pre-launch audit: adding a member by email revealed accounts and attached people without their consent)
- Extends: [0002](0002-workspace-is-the-data-boundary.md), [0003](0003-workspace-roles-and-write-gates.md), [0012](0012-authentication.md), [0044](0044-email-password-recovery.md), [0049](0049-hosted-usage-quotas.md)

## Context

`POST /api/workspaces/{id}/members` took an email address. If an account had it, the route answered with that account's id and name and made it a member on the spot; if not, it created the account with a password the inviter typed. On a hosted instance that is three problems at once: any owner could test which addresses have an account, could put anyone into a workspace they never asked to join (and so make them see, or be seen in, its data), and chose a password for someone else.

## Decision

- **An invitation, not a membership.** The owner's route is `POST /api/workspaces/{id}/invitations` with an address and a role. It stores a row in `workspace_invitations` and nobody joins until the invited person accepts. The old `POST /api/workspaces/{id}/members` is gone; listing, changing roles and removing members are unchanged.
- **The same answer for every address.** The invitation route never looks the address up: a known and an unknown address get the same `201` with the same fields (the invitation's id, address, role and dates), never an account id or name. The only refusal tied to the address is an address that is already a member of this workspace, which the owner can already see in the member list.
- **The link is the credential.** A random token (`secrets.token_urlsafe(32)`) goes in the link `FRONTEND_URL/invitation?token=...`; only its SHA-256 is stored. It expires after 7 days, works once, and sending again to the same address revokes the earlier link. Unknown, expired, revoked and used tokens all get the same `404` and message.
- **Delivery.** With `EMAIL_ENABLED` on, the link goes by email over the instance's relay (ADR 0044), in the inviter's language, and the route never returns it. The message carries neither the workspace name nor the inviter's name, which the inviter types and could use to dress up a phishing mail; the page the link opens shows them. With email off, the route returns the link once for the owner to pass on, as the only way an instance without a relay can invite at all. That answer is still the same for every address.
- **Accepting.** `GET /api/invitations/{token}` shows what the link is for without a session. `POST /api/invitations/accept` joins as the signed-in account, only if its address is the invited one. `POST /api/invitations/accept-new` creates the account for an address that has none, with the password the invitee chooses, and signs them in; an address that already has an account is told to sign in instead. It is closed when the instance only signs in through OIDC, where the invitee signs in through the provider and accepts.
- **Owners only, behind the write gate.** Sending, listing and revoking (`DELETE /api/workspaces/{id}/invitations/{invitation_id}`) need the owner role and a writable workspace (ADR 0003). A suspended workspace refuses new invitations and acceptances.
- **Limits are checked twice** on a managed instance (ADR 0049): when the invitation is sent, so the owner hears it then, and again when it is accepted, which is when the seat is taken. A refused acceptance through `accept-new` leaves no account behind.
- **A guest on a managed instance**: there, workspaces come with the account the operator opens (ADR 0051), so an account created through `accept-new` gets no Personal workspace and its own limits of 0 personal and 0 business workspaces, written in the same transaction. It sees only the workspaces it was invited into and is not offered "New workspace"; the operator raises its limits when the person subscribes. Self-hosted, the account still starts with its Personal workspace. Document reading, which needs an LLM connection of one's own (ADR 0064), is off on a managed instance, so its section leaves the workspace settings.
- **Access tokens never reach these routes** (ADR 0012): none of the paths is mapped to a scope.
- **Boundary.** `workspace_invitations` carries `workspace_id` (ADR 0002), is read by token hash before any workspace is known, so it is listed outside row security in `backend/app/core/row_security.py`, and stays out of workspace backups.

## Consequences

- Adding someone takes two people: the owner sends, the invitee accepts. An instance without email shows the owner a link to share by hand.
- An owner learns whether an address joined only when it shows up in the member list, after the person chose to.
- Pending invitations are visible to the workspace's owners, who can revoke them until they are used.

## Enforced by

`backend/tests/test_workspace_invitations.py`: the same answer for a known and an unknown address; with email on both are written to and no link is returned; accepting makes the member with the invited role and spends the link; an expired or revoked invitation lets nobody in; only the owner sends, lists and revokes; another account cannot accept; a new account gets the password its owner chose; access tokens map to no scope. `backend/tests/test_managed_invitee.py`: a managed instance's guest owns no workspace, can create none and sees only the one it joined, while a self-hosted invitee keeps its Personal workspace; document reading is off on a managed instance. `backend/tests/test_user_quotas.py` and `backend/tests/test_workspace_status.py` cover limits and suspension at acceptance. `backend/tests/test_write_permission_coverage.py` and `backend/tests/api_contract/` cover the gate and the statuses.
