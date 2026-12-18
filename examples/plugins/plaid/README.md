# Plaid: bank sync provider plugin

A reference bank sync provider plugin for the [Plaid API](https://plaid.com/docs/)
built on Securo's provider plugin contract ([ADR 0023](../../../docs/adr/0023-new-bank-providers-are-plugins.md),
[ADR 0080](../../../docs/adr/0080-plugin-hosted-signin-and-incremental-sync.md)).

Copy this folder into your own public GitHub repository with the `securo-plugin`
topic to publish or self-host it in your plugin catalog.
`backend/tests/test_plaid_provider_plugin.py` installs it on the real plugin
runner, where it checks that an invalid configuration is refused. Hosted Link,
Update Mode, `/transactions/sync`, `/liabilities/get`, and `/investments/*` run
through Securo's bank sync pipeline with the plugin called directly, against a
simulated Plaid API. Try the plugin in Plaid's Sandbox before using it with
real accounts.

## What it syncs

- **Depository & wallet accounts** (checking, savings, PayPal): balances
  reported by Plaid and cursor-based incremental `/transactions/sync` updates
  (`added`, `modified`, `removed`, and explicit `pending_transaction_id`
  settlement).
- **Credit cards**: balance, credit limit, minimum payment, due/close days,
  latest statement bill (from `/liabilities/get`), and transactions. When
  Plaid sends no current balance, the amount owed is the limit minus the
  available credit. That can include pending purchases, so it may differ a
  little from the bank's own figure until they post.
- **Loans & mortgages** (e.g. Nelnet student loans, home mortgages): principal
  balance, loan kind, original amount, APR, reported term (when provided),
  payment due day, and minimum payment (from `/liabilities/get`).
- **Investments** (e.g. M1 Finance, brokerages): holdings with tickers/ISINs,
  buy/sell trade history (`/investments/transactions/get`), and
  `auto_invested_balance` deduction so brokerage cash and holdings are never
  double-counted in net worth.

## Setup

1. Create a Plaid developer account (free **Sandbox** or **Production** Trial /
   Pay-As-You-Go) and copy your `client_id` and environment `secret`.
2. Hosted Link redirects back to Securo's callback URL automatically via
   `hosted_link.completion_redirect_uri` (`https://<your-securo-host>/plugins/oauth/callback`,
   or `http://localhost:3000/plugins/oauth/callback` in local Sandbox
   development). Registering this URL under **Team Settings → API → Allowed
   redirect URIs** in the Plaid Dashboard is optional for desktop/mobile web
   Hosted Link (it is only required if you later configure an OAuth
   `redirect_uri` for native mobile app-to-app flows).
3. Enable Securo plugins (`PLUGINS_ENABLED=true`, `COMPOSE_PROFILES=plugins`)
   and install this plugin from your catalog.
4. Add a connection per institution:
   - **Standard banks & credit cards (e.g. Chase, PayPal)**: keep default
     `products = transactions` and leave `enable_investments` /
     `enable_liabilities` blank (`false`). Both add-on switches default to off
     so Plaid neither initializes nor bills for optional Liabilities or
     Investments products unless you opt in.
   - **Mixed institutions with bills, loans, or brokerages**: opt in explicitly
     by setting `enable_liabilities = true` and/or `enable_investments = true`
     so Plaid requests them as `optional_products` and syncs `/liabilities/get`
     and/or `/investments/*`.
   - **Loan-only servicers (e.g. Nelnet)**: set `products = liabilities` so
     Plaid Link includes institutions that do not support `/transactions/sync`
     (liabilities sync is enabled automatically without turning on investments).
   - **Brokerage-only accounts (e.g. M1 Finance)**: set `products = investments`
     (investments sync is enabled automatically without turning on liabilities).
   - Transactions are requested and synced only when `products` includes
     `transactions`. For loans or investments with their transactions, keep
     `products = transactions` and turn on the matching `enable_` switch. To
     add transactions to a connection made without them, connect the
     institution again.
   - **Accounts with a lot of history**: the first sync loads the whole period
     in one call, and the plugin runner stops a call after 60 seconds. Plaid's
     cursor can't be saved halfway through the pages, so a load that doesn't
     fit starts over on the next run. If the first sync times out, or goes over
     20,000 transactions, connect again with a lower `days_requested`. In
     Production, Plaid loads at least 30 days even when you ask for fewer.
5. Complete Plaid Hosted Link in the redirected window. When Plaid redirects
   back to Securo, the plugin fetches the session via `/link/token/get`,
   exchanges the `public_token` for a sealed `access_token`, and triggers the
   initial sync.

## Re-authentication (Update Mode)

When an institution requires re-authentication (`ITEM_LOGIN_REQUIRED`), the
plugin raises `NeedsAuth` and Securo marks the connection as needing sign-in.
Clicking **Sign in** / **Reconnect** opens Plaid Hosted Link in **Update Mode**
using the existing `access_token`, preserving the same Item ID, accounts, and
transaction history without duplicates.

If you later opt into `enable_investments` or `enable_liabilities` on an
existing connection, Update Mode requests consent for those add-ons via
`additional_consented_products` (falling back cleanly to plain Update Mode if
the institution or region does not support it). If the Item was revoked
(`USER_PERMISSION_REVOKED`) or replaced by a fresh Link session, the plugin
calls `/item/remove` best-effort on the previous `access_token` so the old Item
does not remain active.

A fresh Link session gives every account a new id. Securo recognizes an account
it already has by Plaid's `persistent_account_id`, which only some institutions
send, and only for checking and savings accounts. Any other account is added
again next to the old one, which keeps its history and stops updating. Check the
account list after replacing an Item, and close the old copies so their balances
aren't counted twice.

## Disconnecting and Plaid billing

Deleting a connection (or uninstalling the plugin) first removes it from Securo,
sealed access token included, and then calls the plugin's `disconnect` hook once
with a copy kept in memory. The hook calls Plaid's `/item/remove`, which ends
monthly per-Item billing on paid Production plans. The same call ends a new Item
when Securo couldn't save it at the end of the sign-in.

The call is not repeated. If the plugin runner is offline, Plaid can't be
reached or the credentials are refused, the connection is gone from Securo while
the Item stays active at Plaid, and the backend log has a warning. To stop the
billing then, find the Item in the Plaid Dashboard's usage page. `/item/remove`
needs the access token, which Securo no longer has, so ask Plaid Support to
remove the Item unless you kept the token yourself.

Securo refuses the deletion, and changes nothing, when it can't reserve the
plugin's code for that call (for example while Redis is down). Try again once it
is back.

## Zero third-party dependencies

`plaid_plugin.py` uses Python's standard library only (`urllib.request`, `ssl`,
`json`, `decimal`, `datetime`), disables HTTP 3xx redirects so POST bodies
carrying credentials are never forwarded, caps response sizes, redacts
credentials/tokens from error messages, and talks only to
`production.plaid.com` and `sandbox.plaid.com` through `plugins-egress`.
