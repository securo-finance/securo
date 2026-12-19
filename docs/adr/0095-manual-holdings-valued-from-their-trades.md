# 0095. A manual holding with trades is worth its units times the latest price of one

- Status: Accepted
- Date: 2026-12-16
- Origin: #324 (part), #1099

## Context

Something no market quotes (unlisted shares, a private fund, a euro fund) is bought more than once. The ledger already accepted trades for a manual holding, but its value stayed the last total someone typed: every new buy read as a loss until the total was entered again, and the chart ignored the trades.

## Decision

- **A trade switches it on.** A holding with `valuation_method = "manual"`, `source = "manual"`, no connection and at least one buy or sell is valued from its ledger (`is_hand_tracked` and `load_hand_series` in `backend/app/services/asset_service.py`). There is no new valuation method: the method can't change after creation, and existing holdings must be able to take this up. Without a trade nothing changes. Growth-rule and synced holdings are untouched.
- **Value on a day is units held x the latest price of one unit**, replayed by `build_market_value_series` like a listed holding, splits included. The newest day wins. Within a day, the first of: a valuation entered per unit, a total entered (divided by the units then held), the `unit_value` a trade states, the price a trade paid. A trade at no price says nothing about worth.
- **`asset_transactions.unit_value`** holds what a unit was worth on a trade's day when that is not what was paid, such as a discounted round. It follows the trade when it is edited or deleted.
- **Worked out when read, not stored.** Nothing rewrites values when the ledger changes, so data written before this needs no backfill. `_get_value_as_of` answers for these holdings, so net worth, wallets and goals read the same figure as the chart. A total stays a total: it is divided by the units held on its day when read, so a split or an earlier trade recorded later never multiplies it. Only a trade recorded on the same day stores the total's price first, so the trade is not divided into it. That stored price behaves like an entered one, so a split recorded afterwards for an earlier day multiplies it. A trade edited to move onto a total's day is taken to be part of that total. Valuations of one day have no order between them, so on a holding with trades a new one replaces the others entered for its day. The batch archive refuses a holding with trades, as it does any ledger-backed one; archiving it on its own works. `asset_values.price` is widened to 12 decimals, so a total spread over very many units still has a price. A holding added without a quantity can be given one later, when editing it, which records the opening buy.
- **The original purchase becomes the first trade.** A holding added with a quantity and a purchase price opens its ledger. One that has only a purchase price is asked for the quantity with its first trade (`opening_quantity`). Through the API the field is optional: without it the ledger starts at the new trade.
- **Leaving the ledger.** Deleting the last trade keeps the value shown as today's total, and the cost that was cached.
- **Performance** treats these like market-priced holdings, marking the holding at the trade's `unit_value` when it has one, so a discounted purchase counts as return.

## Consequences

- Splits can be recorded on manual holdings.
- Operations that only fill in totals (the MCP value proposals and the purchase-history backfill) still refuse a holding with trades, which now includes new manual holdings given a quantity and a price.
- A holding that already had trades from the API is valued from them after upgrading; its stored totals are read as total ÷ units held on their day.
- A backup restored on a release from before this loses the per-unit values, and a stored price that rounds past the old six-decimal column stops that restore.
- The ceiling on a holding's value is checked when a trade is written. Histories from before this and restored backups are not checked against it again. A restore does refuse a `unit_value` that a trade would refuse.
- Left out: contributions to growth-rule holdings, interest and tax movements, money-weighted return and CSV import for holdings without a ticker.

## Enforced by

`backend/tests/test_manual_holding_ledger.py` and `frontend/src/pages/assets-manual-ledger.test.tsx`.
