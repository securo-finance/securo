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
  255 characters), valued at its amount for the day. A native provider's
  key is the same across connections, so a reconnected bank adopts its
  assets; a plugin's account part starts with the connection, as its
  holdings' ids do, since every connection of a plugin shares one source.
  An account the provider gives a new id takes its reserve assets to the
  new keys when it is rebound, so they are not added a second time.
  A reserve that leaves a complete list is archived and sold that day, as
  the holdings sync does (#2376), so the days it was held stay in past
  totals; the date goes if the reserve comes back, and a zero on the day
  it left keeps the days it was gone out of those totals. While the user
  keeps such a reserve archived, the sync still stores its amount, and a
  zero when it goes missing again. Amounts are kept in cents, as the
  reserve rows are. An unreported or
  incomplete list (`None`) changes nothing, as in 0022. Flipping the switch applies at once from the
  stored reserves (`_apply_reserves_as_assets`); off archives the assets this
  connection made, never a deleted connection's, with no sale date: a date
  the sync gave a reserve that had left the list goes too, kept aside in
  its metadata so turning the switch back on puts it back (or a reserve
  adopting a deleted connection's asset does). Assets the sync archived
  carry a marker, so it restores them, and so do the active ones a deleted
  connection leaves; archiving or restoring by the user clears it, so the
  sync never undoes the user's choice. The sync locks the reserve assets it
  reads and takes the switch saved under the connection lock, so a save or
  an archive made during a sync is not undone by it.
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
