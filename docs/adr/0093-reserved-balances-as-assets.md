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
  each part percent-encoded; a long account id (or plugin connection id)
  is hashed, and a key still past 255 characters has its reserve and
  currency hashed. A native
  provider's key is the same across connections, so a reconnected bank
  adopts a deleted connection's assets; a plugin's account part starts with
  the connection, as its holdings' ids do, since every connection of a
  plugin shares one source (an asset keyed before that, without the
  connection, takes the new key). The sync locks this connection's reserve
  assets and a deleted connection's, never another live connection's.
- **Whether a reserve is there** is recorded apart from who archived its
  asset. Every complete list stores, in cents as the reserve rows are, the
  amount of each reserve it reports, and on the first day one is missing a
  zero and that day (`reserve_missing_since` in the asset's metadata),
  whatever the switch and whoever archived the asset, a deleted connection's
  included, so a later restore never carries an old amount over an absence.
  A sale date the user entered stops both, and one the user changes or
  clears is theirs, even set back to the sync's day, and so is that
  archive: the sync no longer dates or restores the asset while it stays
  archived; once the user restores it, a later leaving is dated like any
  other. An unreported or
  incomplete list (`None`) changes nothing, as in 0022. A closed account's
  reserves count as gone, as its balance does, whether or not the provider
  still sends it.
- **Switch on**: the sync creates the assets and adopts a deleted
  connection's. A reserve's leaving archives its asset, sold that day as the
  holdings sync does (#2376), so the days it was held stay in past totals;
  only its first missing day counts as leaving, so an asset the user
  restores while its reserve is gone stays restored, at zero. When the
  reserve is back, the sync restores an asset it archived and drops the sale
  date it set. Assets the sync archived carry a marker, and so do the active
  ones a deleted connection leaves; archiving or restoring by the user
  clears it, so the sync never undoes the user's choice.
- **Switch off**: only saving the switch archives the assets this connection
  made, with no sale date, and takes off the sale dates the sync gave
  reserves that had left, keeping each aside (`reserve_kept_sale_date`).
  A sync with the switch off creates, restores, adopts and archives nothing,
  so an asset the user restores meanwhile stays; it only records whether
  the reserves are there, and a reserve reported again drops the date kept
  for it. Saving the switch back on puts the kept dates back (or a reserve
  adopting a deleted connection's asset does), unless the user archived or
  restored the asset meanwhile, and an asset switch-off archived whose
  reserve left while off is sold on the day it left.
- **An account another connection takes over** (the bank connected again
  after its first connection broke, a joint account's other feed promoted,
  or the surviving feed when one is deleted) takes its reserve assets with
  it, history included, to that connection's owner and wallet (unless the
  user put one in a wallet of their own), and the new connection's switch
  decides from then on; off, they are archived as saving it off would. An
  asset that cannot follow (another workspace or provider) is sold that day
  instead, and the reserves stored for the account go with it, so switching
  the new connection on never makes assets of them. An asset
  whose new key another one already holds, after a takeover or a rebind,
  is sold that day too, so a reserve never counts twice.
- **Locking**: the sync takes the switch saved under the connection lock
  again before reconciling, since anything that commits during the sync
  (a rate fetched on demand does) releases that lock; a save or an archive
  made meanwhile is not undone by it.
- **Kept apart from holdings**: the holdings sync does not archive these
  assets, the auto-invested deduction (issue #843) never counts them, they do
  not offer trade import, and performance takes every change of their value
  as money moved in or out, never as return, since a reserve has no trades
  and the provider does not say which part is yield. Deleting one warns that
  the reserves switch, not asset import, brings it back.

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
values, archive and restore, incomplete reads, timelines of syncs on past
days through the switch both ways, takeovers by another connection, closed
accounts, performance, no auto-invested deduction, holdings sync leaves them
alone, settings route), `frontend/src/pages/assets-delete-synced.test.tsx`,
`frontend/src/components/connection-settings-dialog.test.tsx`, and the tests
listed in 0022 for everything it still covers.
