# 0101. Trades typed by hand give a synced holding its cost; the provider keeps its units

- Status: Proposed
- Date: 2026-12-23
- Origin: issue #2683
- Amends: [0081](0081-synced-holdings-priced-by-a-market-ticker.md)

## Context

A holding synced from a bank connection takes its units from the provider (ADR 0081). #1874 found that a buy typed on one replayed only the typed trades, so 100 units became 1, and fixed it by refusing every buy and sell typed on a synced holding. The replay was then changed to keep the provider's units outside a sync, and an import of orders onto a synced holding was left allowed: its rows set the cost and the units stay the provider's.

Some connectors report a position without the trades behind it, even with trade import on. Such a holding has no average price, cost or gain, and the only way to give it one was to build a file and import it. The RFC on lot-level cost for synced holdings (#195) asks that users can always add or correct lots by hand, with the sync filling in what it can.

## Decision

- A buy or a sell can be added, edited and deleted by hand on a synced holding priced from the market, through `asset_transaction_service.add_transaction`, `update_transaction` and `delete_transaction`, as an import already does. `recompute_and_cache` keeps the units the provider reports outside a sync; the hand trades set the realized gain, and the average price and the cost under the rule below.
- Whether the holding is open is the provider's to say too: a hand trade leaves the sale date and price alone, so one the bank closed stays closed on the day it did, with the units it reported, and gets no value after that day.
- A provider's cost stands until the ledger covers the whole position. When the provider reports a cost, the ledger's replaces it only while the ledger's units match the holding's, within the rounding a position's trades are allowed (one millionth of the largest lot, at least 0.0001). Otherwise the holding keeps the provider's cost, purchase day and the value dated on that day, and shows no average price: orders for part of a position, or orders that cancel out, say nothing about what all of it cost. When they match, the value on the provider's purchase day is dropped (`_drop_historical_seed`), since the purchase day is now the ledger's.
  - The rule is applied after every ledger write outside a sync (add, edit, delete, import and its undo, in `recompute_and_cache`) and by the sync after it writes the holding (`settle_synced_cost`), so a position that starts or stops matching changes sides.
  - The provider's cost and purchase day are kept in the holding's `external_metadata`, as the value it reports is, so going back to them needs no sync, and a later payload without them does not erase them. On a holding last synced before they were kept, the first ledger write notes them from the value the sync dated on the purchase day (`_keep_provider_cost`); with no such value, the next sync that reports them does.
  - A provider that reports no cost leaves it to the ledger, whatever units the ledger covers.
  - The sync reads which holdings are priced from the market, and whose the trades are, under the lock the ledger writes take.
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
- When the hand ledger holds a different number of units than the provider reports, the gain compares the provider's cost with the value of its units, and the typed trades show only in the ledger and in the realized gain. A provider that reports no cost leaves the ledger's partial cost against the value of all its units.

## Enforced by

`backend/tests/test_asset_synced_hand_trades.py` covers a buy, two buys, a sell, a sell beyond the hand buys, a sale of every typed unit, a refused split, refusals for a holding the connection values, with no reported units or with provider trades, a buy by ticker with two synced holdings, the next sync of provider trades leaving the typed buy alone, a buy by ticker, an edit, a holding the bank closed staying closed after each of the three and the next sync, a buy by ticker after the bank closed the holding, the next sync keeping the typed cost and dropping the provider's as a value, the provider's cost kept for orders that cover part of the position or cancel out, on sync and right after adding, editing, deleting, importing and undoing, a position that stops matching, a cost the provider starts reporting, one noted on a holding synced before it was kept, a split whose note alone can be edited, and a provider trade kept read-only, all keeping the provider's units; `backend/tests/test_asset_transactions_api.py` and `backend/tests/test_synced_holding_ticker.py` the buy by ticker onto a synced or linked holding; `frontend/src/pages/assets-row-actions.test.tsx` the menu entry and the dialog's note; `frontend/src/pages/assets-split.test.tsx` the sell above the bank's units.
