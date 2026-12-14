# 0093. A connection can count its reserved balances as assets

- Status: Proposed
- Date: 2026-12-06
- Origin: #2227 (and #1512)

## Context

[0022](0022-provider-reserved-balances.md) kept provider reserves out of every
total, because Pluggy does not say whether an institution's `balance` already
includes them. For Mercado Pago it does not: the cofrinhos are reported only in
`bankData.reservedBalances`, so the money in them is missing from net worth.

A cofrinho is not an account in Pluggy. It has no transactions of its own, only
a current amount; its activity shows up in the checking account's feed, and only
Mercado Pago's wording ties a row to a cofrinho. An account per cofrinho would
either have a flat history or need Mercado Pago-specific matching. An asset
keeps a value per sync, the same way Nubank's caixinhas already arrive as
holdings from `/investments`.

## Decision

Everything in 0022 about storing and showing reserves stays. On top of it, a
connection setting, `reserves_as_assets`, off by default, counts the reserves
as assets. The owner turns it on for a bank whose balance leaves them out; no
list of banks is kept in the code.

- **Setting**: `ConnectionSettingsUpdate.reserves_as_assets` in
  `app/schemas/bank_connection.py`, stored in `BankConnection.settings`, shown
  in `frontend/src/components/connection-settings-dialog.tsx` for a connection
  with reserves.
- **Sync**: `app/services/connection_service.py::_sync_reserve_assets` runs
  after the holdings on every sync. Each reserve is one asset in the
  connection's wallet, keyed `reserved:{account}:{reserve}:{currency}` with
  each part percent-encoded (a long account id is hashed, so the key fits
  255 characters). A native provider's key is the same across connections,
  so a reconnected bank adopts its assets; a plugin's account part starts
  with the connection, as its holdings' ids do, since every connection of a
  plugin shares one source. An account the provider gives a new id takes
  its reserve assets to the new keys when it is rebound, so they are not
  added a second time.
- **Whether a reserve is there** is recorded apart from who archived its
  asset. Every complete list stores, in cents as the reserve rows are, the
  amount of each reserve it reports and a zero on the first day one is
  missing, whatever the switch and whoever archived the asset, so a later
  restore never carries an old amount over an absence. A sale date the user
  entered stops both. An unreported or incomplete list (`None`) changes
  nothing, as in 0022.
- **Switch on**: the sync creates the assets, archives one whose reserve
  left with the sale date of that day, as the holdings sync does (#2376), so
  the days it was held stay in past totals, and restores one it archived
  when the reserve is back, dropping the sale date it set. Assets the sync
  archived carry a marker, and so do the active ones a deleted connection
  leaves; archiving or restoring by the user clears it, so the sync never
  undoes the user's choice.
- **Switch off**: only saving the switch archives the assets this connection
  made, never a deleted connection's, with no sale date, and takes off the
  sale dates the sync gave reserves that had left, keeping each aside in
  the asset's metadata. A sync with the switch off creates, restores and
  archives nothing, so an asset the user restores meanwhile stays; it only
  records whether the reserves are there, and keeps aside the day one
  leaves. Saving the switch back on puts the kept dates back (or a reserve
  adopting a deleted connection's asset does), unless the user archived or
  restored the asset meanwhile.
- **Locking**: the sync locks the reserve assets it reads and takes the
  switch saved under the connection lock, so a save or an archive made
  during a sync is not undone by it.
- **Kept apart from holdings**: the holdings sync does not archive these
  assets, the auto-invested deduction (issue #843) never counts them, and they
  do not offer trade import.

## Consequences

- With the switch on, reserves count in net worth and the assets totals; the
  account balance and the reserves panel on the account stay as in 0022.
- Turned on for a bank whose balance already includes the reserves, the money
  counts twice. The setting is per connection and off by default for that
  reason.
- History starts on the day the switch is turned on; no past value is
  inferred.

## Enforced by

`backend/tests/test_reserve_assets.py` (off by default, one asset per reserve,
values, archive and restore, incomplete reads, no auto-invested deduction,
holdings sync leaves them alone, settings route),
`frontend/src/components/connection-settings-dialog.test.tsx`, and the tests
listed in 0022 for everything it still covers.
