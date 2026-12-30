# 0108. Single sign-on returns to a native app with a one-time code

- Status: Accepted
- Date: 2026-12-29
- Amends: 0012

## Context

The OIDC callback sends the browser to the web page with the session token in the address. A native app opens the provider in the system browser, so the session ended up in that browser and the app stayed signed out. On an instance with `LOCAL_AUTH_ENABLED=false` nobody could sign in from an app at all.

An app's own address (`scheme://...`) is not a safe place for a session: another app on the phone can claim the same scheme and receive whatever is sent there.

## Decision

- `GET /api/auth/oidc/login` takes an optional `app_redirect_uri` and `app_code_challenge` (PKCE, S256), always together. The address must match one in `OIDC_APP_REDIRECT_URIS` exactly. Anything else is a 400, never a silent fall back to the web page. Both are kept with the sign-in's state in Redis.
- The provider still returns to Securo's own callback, so nothing changes in its configuration. For an app, the callback then sends the browser to the app's address with a `code`: random, single use, valid for two minutes. The session token never goes in that address.
- `POST /api/auth/oidc/app-token` trades the code and its `code_verifier` for the session. An attempt with a wrong verifier spends the code too. A verifier that is not in the PKCE format is a 422 before the code is read, so it does not spend it, and it could never match. The session is made at that moment, for an account that is still active, and is the same one the web sign-in gives.
- A sign-in that fails after the provider's page also returns to the app, with `error` set to `access_denied` (and the reason, when Securo refused the account) or `server_error` (with no detail), which includes a missing or invalid `id_token`.
- `GET /api/auth/oidc/config` lists the allowed addresses in `app_redirect_uris`. An app offers this sign-in only when its own is there, which also covers servers older than this.
- The setting comes with the Securo app's address. It has no effect while OIDC is off, and an empty value refuses every app.

## Consequences

- An app that copies the scheme cannot redeem the code of a sign-in the real app started. PKCE does not stop it from starting a sign-in of its own, and if the browser still has a session at the provider, the person may see no page before that app gets in.
- Another app that wants this sign-in needs its address added by whoever runs the instance.
- The web sign-in keeps its own return, with the token in the fragment.

## Enforced by

`tests/test_oidc_app_sign_in.py`, `tests/test_oidc_auth.py`.
