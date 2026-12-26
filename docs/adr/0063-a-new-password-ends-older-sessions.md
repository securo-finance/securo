# 0063. A new password ends the sessions issued under the old one

- Status: Accepted
- Date: 2026-11-30
- Origin: #2096
- Extends: [0044](0044-email-password-recovery.md)

## Context

A session is a signed bearer token that the server does not store, valid until it expires (`ACCESS_TOKEN_EXPIRE_MINUTES`, a day by default). Resetting the password through the recovery link ([0044](0044-email-password-recovery.md)) or changing it from the account screen did nothing to the tokens already issued, so whoever held one kept access for up to a day after the owner changed the password to lock them out.

The account already records when its password was last set: `users.password_set_at`, stamped by `UserManager._update` on every reset and change and by every sign-up that takes a typed password.

## Decision

- Every session token carries one more claim, `pwd`: the account's `password_set_at` in microseconds since the epoch, or null for an account that never set a password (one that signs in only through the identity provider, or an operator-opened account before its first access). `SessionJWTStrategy` in `backend/app/core/auth.py` writes it and, when it reads a token, refuses one whose claim differs from the account's current stamp. The request answers 401 like an expired token.
- A token without the claim predates this decision and is refused too: it cannot say which password it was issued under. Upgrading signs everyone out once.
- No list of revoked tokens and no new column: the stamp is already written on every password change, and comparing it costs nothing beyond the account row each request already reads.
- `PATCH /api/users/me` with a new password ends the caller's own session with the others, and answers with a new one in the `X-Session-Token` header (exposed to a frontend on another origin). The account screen stores it, so the person who changed the password stays signed in. A profile edit without a password hands nothing back.
- Access tokens ([0012](0012-authentication.md)) are not sessions and are not touched: the owner revokes them one by one.

## Consequences

- Changing the password signs out every other browser and device.
- Signing in with the new password works at once.

## Enforced by

`backend/tests/test_sessions_end_on_password_change.py`: a reset ends a session issued before it; a session with the new password works; a change from the account screen ends other sessions and hands back a working one; a profile edit without a password keeps the session; a token without the claim is refused; an account with no password stamp keeps its session. `frontend/src/components/change-password-dialog.test.tsx`: the account screen keeps the session it is handed.
