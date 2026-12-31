# 0104. A market price is stored on the trading day it is from

- Status: Accepted
- Date: 2026-12-28
- Origin: #2675
- Extends: [0103](0103-splits-suggested-from-price-jumps.md)

## Context

The price refresh stored the latest price it got under the day it ran. Before a market opens, on a weekend or a holiday, or for someone in a time zone ahead of the exchange, that price is from an earlier day. The refresh runs every 24 hours from when the worker started, so an instance whose run falls before the open recorded every move a day late: the value chart lagged, and Performance compared the holding with a benchmark whose prices were on the right days.

The provider already said which day each close was from. Only the split guard used it.

## Decision

- **A price goes on its own trading day.** `asset_service._apply_price_to_asset` takes the day (`price_on`), and both refreshes use it: every holding at once (the scheduled task and the Refresh prices button) and one holding. The batch reads the day from the close's row. A single quote takes it from the daily row its price came from, in the same response (`MarketSymbolQuote.price_on`), so it costs no request. The quote's market time is not used: a fund's can already be today's for yesterday's price. Tesouro Direto prices use the date the Treasury gives them.
- **Today gets no price of its own until the market has one.** The holding's current value still follows the latest price known (`Asset.last_price`).
- **An earlier day keeps the units held on it.** They come from the holding's trades, splits included, when those explain what it holds. A holding without such trades uses the units of the value stored on that day; if there is none, the day is written only when the units have not changed since the last stored value. Otherwise it is left out. A bank can report a split's new units a day late: when the day's close and the holding's units both move by 1.4 or more and the day would be worth the same within 10%, the day gets today's units.
- **A close already divided by a split goes on the split's day.** Until the market opens on a split's day, the latest close is the day before's, divided by the split. On its own day it would be multiplied by the units from before the split. The source lists the split in the same response (`LatestClose.split_on`), so the price is stored on the split's day, or today when that is still ahead, and the day before keeps the price it had. A holding whose ledger already has the split still waits for a close from its day on.
- **A split is looked for in a price that is stored, with its day.** `record_jump` (ADR 0103) gets the same day the price is stored on. A close older than the holding's is neither stored nor compared, so a source that goes back a day suggests no split and asks for no history. The split's own day now gets its own close, so correcting old prices (`rescale_old_prices`) is left for prices with no day and for days a trade stored at the last price known. A price known to be from the split's day or later is in the new units (`_quote_predates_a_split`), so confirming a split updates today's value at once.
- **A holding remembers which day its last price is from** (`Asset.last_price_on`). A close from an earlier day changes nothing: a source can drop a day it had already given, and the older close must not replace the newer one. Nor does a close from before the open on a split's day replace another price already stored for that day: the two refreshes cache their prices separately, so one can still have it after the other stored the day's own. A corrected close from before the open is refused too, and the day's own close replaces it. A price with no day keeps the last day known.
- **Days after the close that already have a market price carry it.** A trade or a bank sync stores a day at the last price known. Such a day takes the newer close at its own units, and its own close once the market has one. A day stored at any other price has its own close and keeps it, and so does every day before today while the day of the last price isn't known, as on the first refresh after an upgrade, or the last price came without a day.
- **On a day before today, some values are never changed:** one entered by hand, one a provider reported as its own balance, and the purchase-date placeholder. A provider's balance is told by having no unit price, by its gross, or by being from before the holding was linked to its ticker (`Asset.market_priced_since`).
- **The latest stored value is what the holding is worth now.** When it isn't (units traded since the close, a day valued by hand, or units on the close's day unknown), today is stored too, at the latest price. Wallet totals read that value.
- **Three prices count as today's:** one whose provider can't say its day, one from an exchange already on the next day (nothing is stored ahead of the holder's calendar), and one more than 14 days old, which is longer than any market holiday and would otherwise rewrite the days since with the price of a symbol that stopped trading.
- **"Today" is the workspace's date** (ADR 0009), also in the scheduled refresh, which covers every workspace in one run. The split guard uses the same date.
- **The portfolio chart and Performance still end today** while something is held, with each holding at its last known value and today's exchange rates, so the total matches the holdings list.

## Consequences

- Adding a holding, linking a ticker and recording a trade still store today at the last price known, since the holding needs a value that day. The next refresh that has that day's close corrects it.
- A day's price can still be one taken while the market was open. It becomes the final close only if a later refresh runs before the next session starts.
- Values stored under the wrong day before this change are not corrected, except the ones from the latest close's day on.
- A holding linked to its ticker before this change has no recorded link day, so its provider's balances are told only by the other two signs.
- In a holding with no trades that explain its units, a price that really halves and a buy the next day that doubles the units can't be told from a 2-for-1 split reported late: the earlier day gets the doubled units.
- A new provider should give each price's day, and the day of a later split that already divided it. Without the first, its prices fall back to today; without the second, the day before a split keeps the divided price at the old units.
- A payout's ex-date and its price drop land on the same day, which ADR 0100 needs to read the drop as no loss.

## Enforced by

`backend/tests/test_market_price_day.py`: the close's own day, weekends, repeated runs, trades and splits around the close, holdings without trades, synced holdings, values left alone, time zones on both sides of the exchange, quotes with and without a day, a source that goes back a day, old prices, totals and the charts. The split guard is covered in `backend/tests/test_asset_transaction_service.py`, closes around a suggested split in `backend/tests/test_asset_split_suggestions.py`, and a payout on its ex-date in `backend/tests/test_portfolio_payouts.py`.
