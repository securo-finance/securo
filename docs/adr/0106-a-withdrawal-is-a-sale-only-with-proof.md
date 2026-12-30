# 0106. An investment reported as withdrawn is sold only when something proves it

- Status: Accepted
- Date: 2026-12-28
- Extends: [0006](0006-bank-sync-providers.md)

## Context

Pluggy reports an investment that left the bank as `TOTAL_WITHDRAWAL` with everything at zero. It reports the same thing when the bank's connection failed and the investments could not be read, sometimes on an item that calls itself updated. A sync took the status as a sale: it wrote the holding off on the day it ran, so net worth lost money the person still had. Nothing in the status, in the item's health or in how often it repeats tells the two apart.

## Decision

- **The status alone never closes a holding**, whatever the item's status and however many syncs repeat it. `HoldingData.withdrawal_needs_proof` says that a provider's withdrawal is only this kind of word; Pluggy sets it. A provider or plugin that leaves it off is taken at its word, as before.
- **One of three things proves the sale**, and gives its date:
  - trades that empty the position, on the date of the last sale. A partial sale doesn't, nor a sale followed by a purchase that keeps units, even when only the stored ledger has that purchase. A balance reported as one unit also needs the money to cover it, since a partial redemption can be one unit too; a single share doesn't. A history that adds up to zero is held to the same: it has to cover the last quantity the bank reported, and it closes a holding of unknown quantity only when the money covers its value. What was traded since the quantity last changed counts too, so a purchase the bank never reported in it is still held; a market quote stored in between, which repeats the units already known, or a value typed by hand, which says nothing of them, doesn't hide that purchase. Trades prove nothing when the bank went on reporting units for more than a week after the last sale, the time a settlement and a holiday can take;
  - a maturity date the bank was fully read after, on that date. While the connection fails, the account that received the money is as stale as the holding, so closing it would lose the money. `BankProvider.last_full_read` answers from the provider's own record of its last read, never from when our sync ran; Pluggy's is an `UPDATED` item whose accounts, transactions and investments were all updated, on a later day in Brazil;
  - the person, on the date they give.
- **Without proof the holding stays as it was**: open, at its last value, with its units and dates, and with no zero added to its history. It is marked as unconfirmed from the first sync that reports it. The mark goes when the bank reports the holding as active again or when it is closed.
- **The person settles it from the holding.** The assets page says, in neutral colors, that it shows the last known value and why, and offers Record sale, with a date (today by default, never a later one) and an optional amount. On a holding with a ledger, that amount adds to the sales the ledger records. Members who can only view see the notice without the action. A later sync keeps the date they gave, and a date they cleared doesn't come back until the bank next reports the holding as active, even when they cleared it while it was active.
- **The person can take the sale back.** Undo sale, in the holding's menu, clears a date they entered, also after the bank reports the holding again. It is offered through `AssetRead.sale_can_be_undone`, never for a sale the ledger or a sync recorded. Editing the note of a trade leaves the sale alone.
- **A market quote doesn't move it.** A holding with a linked ticker keeps its last value while unconfirmed, in the scheduled refresh and in a manual one. A ticker linked by hand meanwhile is stored without its price, which applies once the bank reports the holding again.
- **A new connection holds it again.** Disconnecting a bank archives its holdings; reconnecting while the bank reports one as withdrawn unarchives it, since the account's deduction counts it.
- **A sale date still ahead that the sync set itself is no proof.** The next report without proof clears it and marks the holding; a date the person set stays.
- **Proof is settled before account balances.** Where a bank includes invested money in the account balance, the deduction counts an unconfirmed holding at the last value the provider reported, so the money is neither counted twice nor lost.
- **Where it lives.** `_with_sale_proof` in `backend/app/services/connection_service.py` decides, and `_sync_holdings` applies it. The mark is a reserved key in `Asset.external_metadata`, which a provider cannot set, read through `AssetRead.unconfirmed_withdrawal`. The notice is `frontend/src/components/asset-withdrawal-notice.tsx`.

## Consequences

- A real redemption the bank reports without its trades stays in net worth until the person confirms it. That is visible and takes one action to fix; a false sale was silent.
- A withdrawn holding whose trades were not sent costs one more request for them on each sync, until it is settled. If that request fails, the holding is held and asked for again.
- A matured holding costs one more request for the state of the connection. If the connection never recovers, the person confirms the sale.
- Holdings an earlier sync already closed are not reopened by themselves, since nothing tells the false sales from the real ones.
- A bank that goes on reporting sold units for more than a week leaves the sale to the person, even with its trades.
- The daily quote of a linked ticker is stored like a value the bank reported. When no sync runs for more than a week after a sale, that holding also waits for the person: a visible mark, instead of a possible false sale.

## Enforced by

`backend/tests/test_unconfirmed_withdrawals.py`: each kind of proof and its date, partial sales and buy-backs, a failed request for trades, a maturity while the connection fails, dates still ahead set by the sync and by the person, the mark coming and going, the person's date kept, a cleared or undone one not returning, a history short of the quantity held, quotes, and Pluggy's failing, partly updated and healthy items. `backend/tests/test_connection_service.py` holds the balance deduction, and `frontend/src/components/asset-withdrawal-notice.test.tsx` the notice and the action.
