# 0101. Trades typed by hand give a synced holding its cost; the provider keeps its units

- Status: Proposed
- Date: 2026-12-23
- Origin: issue #2683
- Amends: [0081](0081-synced-holdings-priced-by-a-market-ticker.md)

## Context

A holding synced from a bank connection takes its units from the provider (ADR 0081). #1874 found that a buy typed on one replayed only the typed trades, so 100 units became 1, and fixed it by refusing every buy and sell typed on a synced holding. The replay was then changed to keep the provider's units outside a sync, and an import of orders onto a synced holding was left allowed: its rows set the cost and the units stay the provider's.

Some connectors report a position without the trades behind it, even with trade import on. Such a holding has no average price, cost or gain, and the only way to give it one was to build a file and import it. The RFC on lot-level cost for synced holdings (#195) asks that users can always add or correct lots by hand, with the sync filling in what it can.

## Decision

- A buy or a sell can be added, edited and deleted by hand on a synced holding, through `asset_transaction_service.add_transaction`, `update_transaction` and `delete_transaction`, as an import already does. `recompute_and_cache` keeps the units the provider reports outside a sync; the hand trades set the average price, the cost and the realized gain.
- A buy by ticker (`buy_into_holding`) that finds only a synced holding of that ticker in the wallet lands on it, as an import does (`_holding_to_buy_into`). A hand-kept twin still takes it first.
- A synced holding whose provider reports no units takes no hand trade (`_raise_if_synced_without_units`): there is no position to keep, and the typed trades would make one up.
- A trade the provider reported stays read-only (`_raise_if_provider_trade`), and a split stays refused on a synced holding (`split_not_allowed`): the provider's units already reflect it.
- The Assets page offers **Add transaction** and **+ add buys** on a synced holding that has a ticker, says in the dialog that the connection keeps its units, and lets the hand-typed rows be deleted. The amber "no price" badge stays off for synced holdings, whose trades may still come from the connection.

## Consequences

- A sell typed by hand is checked against the hand ledger's own units, not the provider's: it needs the buys behind it.
- When the hand ledger holds a different number of units than the provider reports, the holding's cost is the ledger's and its value the provider's units at the market price, so the gain compares the two as they stand.

## Enforced by

`backend/tests/test_asset_synced_hand_trades.py` covers a buy, two buys, a sell, a sell beyond the hand buys, a refused split, a holding with no reported units, a buy by ticker, an edit, and a provider trade kept read-only, all keeping the provider's units; `backend/tests/test_asset_transactions_api.py` the buy by ticker next to a synced holding; `frontend/src/pages/assets-row-actions.test.tsx` the menu entry and the dialog's note.
