# Bank provider plugins

A new bank sync provider is a plugin, not a module in the core
([ADR 0023](../adr/0023-new-bank-providers-are-plugins.md)). The plugin fetches
from its service; the core checks what it returns and writes it through the
same bank sync pipeline Pluggy, Enable Banking and SimpleFIN use.

This guide has three parts:

1. [Installing and registering a plugin](#1-installing-and-registering-a-plugin)
2. [The contract a plugin answers](#2-the-contract-a-plugin-answers)
3. [What the sync does with the payload](#3-what-the-sync-does-with-the-payload)

The working references are the Demo Bank plugin in
[`examples/plugins/demo-bank/`](../../examples/plugins/demo-bank/) and the
Plaid reference plugin in
[`examples/plugins/plaid/`](../../examples/plugins/plaid/): manifests, code,
and READMEs. `backend/tests/test_example_provider_plugin.py` and
`backend/tests/test_plaid_provider_plugin.py` sync them through the real
pipeline, so they fail when the examples no longer fit the contract. Demo Bank
syncs on the plugin runner itself. Plaid is installed there too, but its syncs
call the plugin directly, against a simulated Plaid API. Copy either folder to start, and read it alongside
this guide rather than relying on the snippets here.

General plugin docs (publishing to the catalog, the manifest's common fields,
OAuth sign-in, local testing) are on the docs site:
[Writing a plugin](https://docs.usesecuro.com/docs/features/plugins/authoring) and
[Writing a plugin with code](https://docs.usesecuro.com/docs/features/plugins/code).

## 1. Installing and registering a plugin

### On the instance

A provider plugin runs code, so the instance needs the plugin runner:

```bash
PLUGINS_ENABLED=true
PLUGINS_RUNNER_URL=http://plugins-runner:8090
PLUGINS_RUNNER_TOKEN=...      # shared by the backend and the runner
PLUGINS_EGRESS_SECRET=...     # shared by the runner and the egress proxy
COMPOSE_PROFILES=plugins      # or: docker compose --profile plugins up
```

See the `plugins-runner` service in `docker-compose.prod.yml`. The runner has
none of the backend's secrets and no database; each plugin goes out only
through the egress proxy, to the hosts its manifest declares in `network`.

### Publishing

The plugin lives in its own public repository with a `securo-plugin.json` at
the root, and reaches instances through the plugin catalog
(`PLUGINS_INDEX_URL`), like any other plugin. Nothing is added to this
repository.

### In a workspace

1. The workspace owner or a manager installs the plugin from the catalog, and
   only they can add, update or remove a plugin with code.
   Before anything is applied, the preview shows what they agree to: every host in `network` and
   every scope in `api_scopes`, each with its `purpose`, the integrations that
   provide records, with the kinds they provide, and the connections a change
   would remove. On an update it also names the hosts and scopes the
   installed version didn't have. Confirming applies that exact commit; if
   the catalog moved, or anything the preview showed changed in the workspace
   (the plugin's items or its connections), nothing is applied.
2. Someone adds a connection: they fill in the integration's `fields` (or sign
   in, with `auth: "oauth"`). Secret fields are sealed by
   `backend/app/plugins/vault.py`; they never go into
   `bank_connections.credentials`.
3. Securo creates a bank connection for it, with provider `plugin:<plugin id>`,
   listed under Bank Connections from the start
   (`backend/app/plugins/connections.py`). Accounts the plugin returns are
   written under that bank connection.
4. The plugin's `sync` runs right after the connection is created, then every
   `sync_minutes`, and when someone presses **Sync now**. The bank sync
   schedule never syncs a plugin connection: `sync_connection` refuses one
   without a payload.

Removing the connection keeps the records: the accounts carry on as manual
ones with their transactions, and the investments are archived. Connecting
again adds new accounts. Only "Also delete accounts and transactions", when
disconnecting from the Accounts page, deletes them. Removing the plugin, or
installing an update that no longer `provides`, always keeps the records.

## 2. The contract a plugin answers

### Manifest: `provides`

An integration becomes a bank provider by declaring `provides` in
`contributes.integrations[]`
(`backend/app/plugins/manifest.py`, `Integration`):

| Kind | Needs | What it is |
|------|-------|------------|
| `accounts` | | Accounts with their current balance |
| `transactions` | `accounts` | Each account's transactions |
| `bills` | `accounts` | Credit card bills |
| `holdings` | | Investment positions |
| `trades` | `holdings` | Buys and sells that make up a position |

`provides` can't be empty or repeat a kind. A payload that carries a kind the
integration doesn't declare is refused.

`complete_feed: true` (optional, needs `transactions`) says the plugin returns
every entry of an account from `since` on, pending ones included. Securo then
treats a pending row the plugin stops returning as cancelled and removes it on
that sync. (Enable Banking's rows wait out a settle window first, because a booked entry
there can heuristically claim its hold; plugins do not use Enable Banking's
heuristic, though a booked entry may still explicitly claim a hold via
`replaces_external_id`.) A plugin that books an entry under its pending entry's
`external_id` turns the row `posted` in place instead. Without it, a pending row that leaves the feed stays until
someone deletes it. Only declare it when every sync really returns the whole
window: a plugin that pages and stops early must leave `transactions` out for
that account (`null`), which also skips the clean-up.

### Manifest: the rest

`securo-plugin.json` is checked whole when the plugin is installed
(`backend/app/plugins/manifest.py`, `Manifest`); an unknown key is refused,
not ignored. What a provider plugin sets:

| Key | What it is |
|-----|------------|
| `id` | `owner/name`, lower case. It keys the install and its connections, so it never changes |
| `name`, `description` | Translated text: one plain string (read as English) or a map of locale to text with at least `en` |
| `version`, `min_securo_version` | Versions `MAJOR.MINOR.PATCH`, digits only (`1.4.0`); no pre-release or build suffix, no leading zeros |
| `repository`, `license` | The plugin's GitHub repository (`https://github.com/owner/repo`) and its license |
| `workspaces` | `personal`, `business` or both; both when left out |
| `contributes.integrations` | What a person connects: `key`, `name`, optional `description`, `auth`, `fields`, `sync_minutes`, `provides`, `complete_feed` |
| `runtime` | `entrypoint` (`module:attribute`) and an optional `lockfile`, a requirements file with a hash for every package. Required with an integration |
| `network` | Each host the plugin may reach, with a `purpose`; at most 100. A plain host name with an optional port, never a wildcard or an IP address |
| `api_scopes` | Only for a plugin that also calls the Securo API: each scope with a `purpose`. A provider that only returns records needs none |
| `logos` | Institution logos shipped in the package, key to a PNG or WebP path inside it; at most 50 |

In an integration:

- `auth` is `credentials` (the default: the person fills in `fields`),
  `oauth` (the person signs in at the service) or `none`.
- `fields` is the connection form, at most 20, with unique keys. Each has a
  `key`, a translated `label`, `required` (true by default) and `secret`
  (false by default).
- A `secret` field is sealed and reaches the plugin in `context.secrets`; it
  is never shown again. Every other field goes to `context.config` and stays
  readable, so anything sensitive, an account number included, belongs in a
  secret field.
- `sync_minutes` is 15 to 10080 (a week) and sets the periodic sync.
  Without it, the plugin still syncs after the connection is created or
  signed in, and when someone presses **Sync now**, but it never syncs on a
  schedule.

`network`, `api_scopes` and `logos` are only for a plugin with a `runtime`.
See `examples/plugins/demo-bank/securo-plugin.json` for a complete one.

### `sync(params, context)`

| `params` | |
|----------|---|
| `since` | First day to read again, `YYYY-MM-DD`: the bank connection's last full sync minus 14 days. `None` on the first sync; read your usual history then |
| `state` | What the last successful sync returned as `state` (`{}` the first time) |
| `last_sync_at` | When the plugin connection last synced, or `None` |

`context.secrets` holds the secret fields (and what the plugin stored as
`secrets`), `context.config` the others.

`context.securo["timezone"]` is the IANA name of the timezone the workspace
runs on (`"America/Sao_Paulo"`): its own, else the instance's, else the
host's, else `UTC`. Use it to turn a provider's UTC timestamps into the
workspace's calendar days, for example with
`zoneinfo.ZoneInfo(context.securo.get("timezone", "UTC"))`; Securo versions
before it don't send the key. A workspace that changes its timezone only
re-dates the transactions inside the window the plugin reads again.

`context.securo["languages"]` lists the languages that the people who can
act on the connection read Securo in: the workspace's owners and editors and
its external manager, the people who also get the connection's
notifications. Each language appears once, sorted, as the account's language
code (`["en", "pt-BR"]`); an account without one, or with something there
that isn't a code, counts as `en`, viewers are left out, and with nobody
left it is `["en"]`, never empty. It holds only the codes, nothing else
about the people. A plugin can then send the texts people read in just
these languages, with English as the fallback.
Every call made for a connection gets it (`sync`, routines, signing in);
Securo versions before it don't send the key, so read it with
`context.securo.get("languages", ["en"])`.

It returns:

```json
{
  "state": {"cursor": "..."},
  "secrets": {"refresh_token": "..."},
  "data": {"contract": 1, "accounts": [], "holdings": []}
}
```

`secrets` is optional (a rotated token, say). When a `sync` or routine replaces
the credentials that `disconnect` relies on, include `"credentials_rotated": true`
(or `"retire_previous": true`) alongside `secrets` so Securo retires any saved
pre-edit disconnect snapshot even if later payload processing fails; auxiliary
secret writes without that signal keep the prior snapshot intact. `data` is the
payload.

### The payload

`backend/app/plugins/contract.py` is the source of truth: each model there
(`Account`, `Transaction`, `Bill`, `ReservedBalance`, `Holding`, `Trade`,
`Payload`) mirrors a
provider dataclass in `backend/app/providers/base.py` field for field, and
unknown fields are refused. The rules that catch people out:

- `contract` is `CONTRACT_VERSION` (now `1`). A change an existing plugin
  can't ignore gets a new version; adding an optional field doesn't.
- Amounts are strings (`"12.34"`) or integers, never floats.
- A transaction's `amount` is positive; `type` (`debit` or `credit`) gives the
  direction. A credit card's `balance` is what is owed, as a positive number.
- `balance` is required. When the service doesn't give one, send
  `balance_published: false` with it. An account Securo already has keeps its
  stored balance, except a credit card, which owes its opening row plus what
  its transactions add up to.
- Every record has an `external_id`, unique in its list and the same from one
  sync to the next.
- `null` (or a missing list) means not fetched this run: what Securo has is
  left alone. `[]` means fetched and empty. `"data": null` means nothing was
  fetched yet.
- At most 500 accounts, 20,000 transactions, 20,000 removed transaction IDs,
  2,000 bills, 2,000 reserved balances, 5,000 holdings and 20,000 trades per
  reply. Each limit counts the whole reply, summed across accounts, and a reply
  over any of them is refused whole. Reserved balances can't be split across
  syncs: a reported list is the account's whole set, and reserves missing from
  it are deleted.
- **Cursor-based incremental feeds** ([ADR 0080](../adr/0080-plugin-hosted-signin-and-incremental-sync.md)):
  set `incremental: true` on an account whose `transactions` list is a delta
  from a cursor (such as Plaid `/transactions/sync`) rather than a full
  date-window snapshot (`incremental: true` requires `transactions` to be a
  list, e.g. `[]` on empty deltas). Securo advances `last_sync_at` normally
  while skipping window-based hold expiry and phantom-duplicate cleanup. Send
  explicit deletions in `removed_transaction_ids` (unique, disjoint from
  `transactions`, requiring `transactions` to be a list; Securo deletes only
  untouched synced rows). A removal-only delta must set both
  `"incremental": true` and `"transactions": []` alongside
  `removed_transaction_ids`; without `"incremental": true` the reply is
  refused, since it would read as an empty full window and let `complete_feed`
  expire unrelated pending holds. Link a newly posted entry to
  the pending entry it settles via `replaces_external_id` (posted rows only,
  unique per account, never self-referential or targeting a posted row in the
  same batch) so the pending row upgrades in place even when the settled
  amount or date changed. If the person ignored the pending row, it stays as it
  is, pending and ignored, and the posted entry is skipped.
- **Loan contract terms**: `loan` accounts may optionally include `loan_kind`,
  `loan_original_amount`, `loan_interest_rate`, `loan_rate_period`,
  `loan_term_months`, `loan_first_payment_date`, `loan_amortization`,
  `payment_due_day`, and `minimum_payment`. Omitted fields keep existing values.
- **Hosted sign-in & PKCE (`auth: "oauth"`)**: `oauth_url` receives
  `redirect_uri`, `state`, and `connection_state`, and may return `secrets`,
  `state`, and/or `callback_match` alongside its `https://` `url` to persist
  handshake values (such as a link token or PKCE verifier) for `oauth_exchange`.
  Returning `None` for a key in `secrets` removes it from the sealed store.
  Prefer `secrets` for temporary values: they are merged with what is stored,
  while a returned `state` replaces the connection's whole state, its sync
  cursor included. If you do return `state`, start from `connection_state` and
  keep the keys the next sync needs.
  Services that redirect back to `/plugins/oauth/callback` without `?code=` are
  supported: either echo Securo's `?state=<oauth_state>` on the completion
  redirect URI (as `examples/plugins/plaid/plaid_plugin.py` does) or return
  `callback_match: {"param": "<query-param>", "value": "<per-attempt-id>"}`
  from `oauth_url` so Securo pre-binds that return parameter to `oauth_state` in
  browser `sessionStorage` before redirecting (unassociated codeless returns
  such as bare `?status=success` are rejected; `state`, `code`, `error`, and
  `error_description` are reserved matcher names, surrounding whitespace is
  rejected, and custom plugins using codeless redirects should append `state`
  to their completion URI or return `callback_match`). All other query
  parameters (excluding `state` and `code`) are forwarded in `params["params"]`
  up to 32 extra keys, with non-empty keys of at most 128 characters, values of
  at most 4096 characters, and no NUL bytes (`backend/app/schemas/plugin.py`);
  exceeding these limits fails with HTTP 422 before `oauth_exchange` runs.
- `masked_number` is the last four characters only.
- A transaction's `card_masked_number` is the last four letters or digits of
  the card used for that charge, never the full number. Securo shows it on the
  transaction and, on a credit-card account, links the card to the account, as
  it does for a native provider.
- A transaction's `card_credit_kind` is `refund` or `payment`, on a credit of a
  credit-card account and only when the bank says which one it is. A refund
  reduces the bill and is never paired as a transfer; a payment settles the
  bill and is not a discount on its purchases. Leave it out when the bank
  doesn't say: Securo then reads the transfer pair and the category
  ([ADR 0083](../adr/0083-card-credits-by-the-banks-word.md)).
- A bill's `payments` lists the confirmed payments the bank shows on it, each
  with `date`, a positive `amount`, `currency` and, when there is one,
  `external_id`. List them on the bill where the bank does: Securo decides by
  the date which bill a payment settles, and counts a payment that is also a
  transaction once ([ADR 0085](../adr/0085-card-bill-settlement.md)). `null`
  keeps the payments Securo has, `[]` says there are none.
- An account's logo is either `institution_logo` (a key of the manifest's
  `logos`) or `institution_logo_url` (https, on a host declared in
  `network`), never both.

### Reserved balances

An account can carry `reserved_balances`: money the institution holds
reserved inside it, such as cofrinhos, "saldo reservado" or a judicial hold
([ADR 0022](../adr/0022-provider-reserved-balances.md)). They are for display
only. Securo shows them beside the account's balance and never adds them to
anything: not the account's balance, net worth, dashboard totals, goals,
balance history, holdings or the cashflow forecast. Keep reporting the
account's `balance` as the institution gives it; it means the same with or
without reserves.

```json
"reserved_balances": [
  {"external_id": "pocket-trip", "name": "Trip", "currency": "BRL", "amount": "1500.00"}
]
```

- `external_id`, `currency` and `amount` are required; `name` is optional.
- `amount` is a string (or integer), zero or positive. A zero reserve is kept
  and shown.
- The identity is `(external_id, currency)`, unique within the account. A
  reserve in two currencies is two records with the same `external_id`. A
  new `name` for the same identity renames it in place.
- `null` (or leaving the field out) means not reported this run: the reserves
  Securo stored are kept. Send it when you couldn't read them completely, too,
  rather than a partial list.
- A list is the whole set: reserves Securo has that aren't in it are deleted,
  and `[]` clears them all.
- They come with accounts, so `provides` needs only `accounts`; there is no
  separate kind.

A bank account's page lists each reserve in its own currency, with a
subtotal that adds only the reserves in the account's currency; no reserve is
converted. A credit card's page doesn't show reserves, though the contract
accepts and stores them.

### Errors

Raise an exception whose class is named:

| Exception | Connection | Schedule |
|-----------|------------|----------|
| `NeedsAuth` (or `AuthError`) | `needs_auth`; the bank connection shows as expired and asks to reconnect | Stops until the person reconnects |
| `RateLimited` | Stays `active`, the message is kept; not a failure | Tries again after the usual `sync_minutes` |
| Anything else | `error`, with the message shown | Backs off: the wait doubles with each failure, up to 24 hours |

Any secret value in a message is masked before it's stored or shown. Demo Bank
shows both named errors: access code `expired` and `busy`.

## 3. What the sync does with the payload

`connections.sync` in `backend/app/plugins/connections.py`, in order:

1. Calls the plugin's `sync` in the runner.
2. Keeps any new `secrets` at once, so a rotated token isn't lost even if the
   rest fails.
3. Checks the whole payload (`parse_payload`). If anything is invalid, the
   sync fails with a message naming where the problem is (never the values),
   nothing is written, and `state` isn't kept, so the next sync fetches again.
4. Hands the payload to `sync_connection` in
   `backend/app/services/connection_service.py` through
   `PluginPayloadProvider` (`backend/app/plugins/provider.py`). From there it
   is the same code as a native provider's:
   - accounts are matched by `external_id` and get their balance;
   - a transaction's `notes` (the bank's full purpose, a reference, an order
     number) land in the row's notes: not shown in the list, but searched and
     matched by rules, so `description` can stay what the bank's app shows.
     A row that already exists (the pending one a booking settles, a manual
     entry the sync adopts) gets them appended to what it has, cut to the
     column's 1000 characters; notes the plugin sent never count as the
     user's when a `complete_feed` hold expires;
   - a plugin may correct what it sent: a row it sent before takes a new
     `description`, `payee`, `notes` or amount where the row still holds what
     the plugin sent last, also when a pending row posts under a new id; text
     someone edited, cleared (or a rule manages) stays. Notes someone wrote
     where the plugin sent none get the plugin's beside them. Securo keeps
     what the plugin sent under `securo_synced` in the row's `raw_data` to
     tell the two apart, its amount rounded to cents as the row stores it;
   - transactions are deduplicated by `external_id`; a `pending` one becomes
     `posted` in place. The connection's own settings (pending import, payee
     source) apply; with `complete_feed`, a pending row that left the feed
     expires;
   - rules run on new transactions, and transfer detection looks for pairs
     among them;
   - bills are written for their account;
   - reserved balances are upserted by `(external_id, currency)` under their
     account, and a reported list removes the ones missing from it; the
     account's balance doesn't change;
   - holdings are matched by `external_id` (scoped to the connection, so two
     connections of the same plugin don't collide); holdings missing from a
     `[]` list are archived; trades that add up to a holding's `quantity`
     become its ledger;
   - an account whose `transactions` is `null` is a partial feed: no cleanup
     of transactions the provider no longer lists, and the account's last
     sync time doesn't move;
   - currencies and conversion follow ADR 0008 and ADR 0018.
5. Only once the records are saved, keeps the plugin's `state` and marks the
   connection `active`. If saving fails, the connection shows "Securo couldn't
   save what the plugin returned" and the cursor stays where it was.

With `"data": null`, step 4 is skipped: `state` is kept and the connection is
`active`.

The bank connection mirrors the plugin connection's status: `pending` and
`active` show as active, `error` as error, `needs_auth` as expired.

## Tests

`backend/tests/test_provider_plugins.py` (a payload through the pipeline, the
schedule leaving plugin connections alone), `backend/tests/test_plugin_contract.py`
(the contract), `backend/tests/test_plugin_trades.py` and
`backend/tests/test_example_provider_plugin.py` (Demo Bank).
