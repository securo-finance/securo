# 0101. Trades typed by hand give a synced holding its cost; the provider keeps its units

- Status: Proposed
- Date: 2026-12-23
- Origin: issue #2683
- Amends: [0081](0081-synced-holdings-priced-by-a-market-ticker.md)

## Context

A holding synced from a bank connection takes its units from the provider (ADR 0081). #1874 found that a buy typed on one replayed only the typed trades, so 100 units became 1, and fixed it by refusing every buy and sell typed on a synced holding. The replay was then changed to keep the provider's units outside a sync, and an import of orders onto a synced holding was left allowed: its rows set the cost and the units stay the provider's.

Some connectors report a position without the trades behind it, even with trade import on. Such a holding has no average price, cost or gain, and the only way to give it one was to build a file and import it. The RFC on lot-level cost for synced holdings (#195) asks that users can always add or correct lots by hand, with the sync filling in what it can.

## Decision

- A buy or a sell can be added, edited and deleted by hand on a synced holding priced from the market, through `asset_transaction_service.add_transaction`, `update_transaction` and `delete_transaction`, as an import already does. `recompute_and_cache` keeps the units the provider reports outside a sync; the hand trades set the average price, the cost and the realized gain.
- Whether the holding is open is the provider's to say too: a hand trade leaves the sale date and price alone, so one the bank closed stays closed on the day it did, with the units it reported, and gets no value after that day.
- When a market-priced holding's ledger has any trade the provider did not report, typed or imported, also next to trades it did, the sync leaves the purchase price and date to the ledger (`_upsert_asset_from_holding`, `keeps_cost`). It first puts the ledger's cost back (`restore_ledger_cost`), since earlier syncs wrote the provider's over it, and drops the value they dated on the provider's purchase day (`_drop_historical_seed`). It reads which holdings are priced from the market, and whose the trades are, under the lock the ledger writes take.
- A buy by ticker (`buy_into_holding`) that finds only a synced holding of that ticker in the wallet lands on it, as an import does (`_holding_to_buy_into`). A hand-kept twin still takes it first. A synced one already sold never takes it: the buy opens a new holding, kept by hand, and the closed one stays as it was. An import of orders still lands on the closed one, so importing the same file again finds the orders it already put there.
- A synced holding takes no hand trade (`_raise_if_synced_takes_no_hand_trades`, 422) when:
  - the connection values it (`valuation_method` other than `market_price`): the sync keeps mirroring the provider's trades into its ledger (`connection_service._ledger_candidates` protects only market-priced holdings), so typed trades would be added to them;
  - its provider reports no units: there is no position to keep, and the typed trades would make one up;
  - its ledger already holds a trade the provider reported: typed trades would count the same purchase twice, and the sync would treat the holding as taken over by the user (`_assets_with_trades_of_other_source`) and stop mirroring the provider's trades. `AssetRead.has_provider_trades` says so, for the page to leave the entry out.
- With two or more synced holdings of the ticker in the wallet and none kept by hand, a buy by ticker answers 409 and asks for the holding, as for two hand-kept ones.
- A trade the provider reported stays read-only (`_raise_if_provider_trade`), and a split stays refused on a synced holding (`split_not_allowed`): the provider's units already reflect it. One recorded before the holding was connected again only takes a new note.
- The Assets page offers **Add transaction** and **+ add buys** on a synced market-priced holding that takes hand trades, says in the dialog that the connection keeps its units, and lets the hand-typed rows be deleted. The amber "no price" badge stays off for synced holdings, whose trades may still come from the connection.

## Consequences

- A sell typed by hand is checked against the hand ledger's own units, not the provider's: it needs the buys behind it. The dialog leaves that check to the server on a synced holding, since a past sell can be larger than what the bank holds now. Selling every typed unit leaves the holding open, since the bank still holds it.
- Once hand trades sit on a market-priced synced holding, turning on the provider's trade import does not bring the provider's trades into it: the user's ledger wins, as for an import of orders.
- When the hand ledger holds a different number of units than the provider reports, the holding's cost is the ledger's and its value the provider's units at the market price, so the gain compares the two as they stand.

## Enforced by

`backend/tests/test_asset_synced_hand_trades.py` covers a buy, two buys, a sell, a sell beyond the hand buys, a sale of every typed unit, a refused split, refusals for a holding the connection values, with no reported units or with provider trades, a buy by ticker with two synced holdings, the next sync of provider trades leaving the typed buy alone, a buy by ticker, an edit, a holding the bank closed staying closed after each of the three and the next sync, a buy by ticker after the bank closed the holding, the next sync keeping the typed cost, restoring the one of imported orders and dropping the provider's as a value, a split whose note alone can be edited, and a provider trade kept read-only, all keeping the provider's units; `backend/tests/test_asset_transactions_api.py` and `backend/tests/test_synced_holding_ticker.py` the buy by ticker onto a synced or linked holding; `frontend/src/pages/assets-row-actions.test.tsx` the menu entry and the dialog's note; `frontend/src/pages/assets-split.test.tsx` the sell above the bank's units.
