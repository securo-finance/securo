# 0075. Provider reserved balances sync as assets

- Status: Proposed
- Date: 2026-12-06
- Origin: #2227 (and #1512)

## Context

[0022](0022-provider-reserved-balances.md) kept provider reserves out of every
total, because Pluggy does not say whether an institution's `balance` already
includes them. For Mercado Pago it does not: the cofrinhos are reported only in
`bankData.reservedBalances`, so the money in them was missing from net worth.

A cofrinho is not an account in Pluggy. It has no transactions of its own, only
a current amount; its activity shows up in the checking account's feed, and only
Mercado Pago's wording ties a row to a cofrinho. An account per cofrinho would
either have a flat history or need Mercado Pago-specific matching. An asset
keeps a value per sync, the same way Nubank's caixinhas already arrive as
holdings from `/investments`.

A setting per connection was considered and dropped: it hid the cofrinhos
until the owner found it, to guard against banks no one has seen yet.

## Decision

Everything in 0022 about storing and showing reserves stays. On top of it,
every reserve a provider reports is synced as an asset, with no setting and no
list of banks.

- **Sync**: `app/services/connection_service.py::_sync_reserve_assets` runs
  after the holdings, on the first import and on every sync. Each reserve is
  one asset in the connection's wallet, keyed
  `reserved:{account}:{reserve}:{currency}`, valued at its amount for the day.
  A reserve that leaves a complete list is archived, and restored if it comes
  back; an unreported or incomplete list (`None`) changes nothing, as in 0022.
- **Opting a reserve out**: the owner archives its asset. The sync never
  restores an asset the user archived (only those it archived itself carry
  the `archived_by_sync` marker).
- **Kept apart from holdings**: the holdings sync does not archive these
  assets, the auto-invested deduction (issue #843) never counts them, and they
  do not offer trade import.

## Consequences

- Reserves count in net worth and the assets totals; the account balance and
  the reserves panel on the account stay as in 0022.
- For a bank whose `balance` already includes its reserves, the money counts
  twice until the owner archives those assets. Mercado Pago, the bank this
  was seen with, leaves them out; a bank that turns out otherwise is handled
  when it shows up, not ahead of time.
- History starts on the first sync after this change; no past value is
  inferred.

## Enforced by

`backend/tests/test_reserve_assets.py` (one asset per reserve on the first
import, values and renames, archive and restore, a user's archive kept,
incomplete reads, no auto-invested deduction, holdings sync leaves them alone,
no trade import), and the tests listed in 0022 for everything it still covers.
