# 0107. A synced holding whose quote stopped moving takes its broker's value

- Status: Accepted
- Date: 2026-12-29
- Extends: [0081](0081-synced-holdings-priced-by-a-market-ticker.md), [0103](0103-splits-suggested-from-price-jumps.md), [0104](0104-prices-stored-on-their-trading-day.md)

## Context

A synced holding with a linked ticker is worth units × quote (ADR 0081). Yahoo keeps answering the last close of a listing nobody trades, with volume 0 and no sign that it is old. The broker's own figure for the same units can be less than half of that, and net worth is then inflated for as long as the listing is idle.

Volume 0 alone doesn't mean the quote is wrong: some listed funds never report volume while their price changes every day.

## Decision

- **A quote is stalled** when the last five complete sessions all have volume 0 and the same close. A session is complete once its date is over in UTC; today's row never counts toward the five, but a trade or another close in it ends the stall. A missing volume is not zero, and the quote stays. yfinance fills a missing volume with 0, so the listing must also have traded at least once in the year of rows read.
- **Two closes are the same** when they differ by at most one part in two million, or by the sixth decimal. The daily rows are 32-bit floats and a single quote is not, so one price comes back as 62.040001 and as 62.04.
- **The broker's value replaces it** for a holding of a bank connection when the broker reports a positive value and quantity in the holding's currency, dated by the broker within the last seven days, and the quote is at least 10% away from that value per unit. An undated value never replaces a quote.
- **Only the market ends it**: a session with volume, or another close. A gap that shrinks below 10% doesn't, so the price source can't flip back and forth. While it lasts, a newer usable broker value is taken; if the broker's value ages or loses its date, the last one is kept with its date.
- `price_in_use` in `backend/app/services/stalled_quote.py` decides, inside the one function that writes a quoted price, so linking, the daily refresh and a manual refresh agree. A sync weighs its new broker value against the remembered quote, without a market request. `Asset.last_price` and the day's `AssetValue.price` hold the price in use, so the list, the totals and the charts show one number.
- The linked ticker doesn't change. The stalled quote, its last day and the broker value in use live in `external_metadata` under a key Securo owns: stripped from provider payloads, carried across syncs, cleared by unlinking or by linking another ticker.
- The volumes come from the requests already made. The batch download asks for a year of daily rows instead of five days, in the same request per ticker, because five days hold only four complete sessions while today's is open, and because the day the quote stopped is then the same as the one read from the rows behind a single quote. The result is cached with the quote.
- A holding on its broker's value takes no split suggestion (ADR 0103): going to or from that value is not a price jump.
- The holding's row shows an info icon that explains the source on hover, focus or tap, not a warning: nothing is wrong, and there is nothing for the person to do.
- **The broker's value is stored as today's**, by the sync, the daily refresh and a manual one alike. The stalled quote's own trading day (ADR 0104) never gets it. `Asset.last_price_on` stays the quote's day, so an older quote is still told from a newer one.
- Points already stored are not rewritten when the broker's value takes over: the chart shows the change that day. When the market comes back, its close goes on its trading day, and the days stored since at the broker's value carry it.

## Consequences

- A manual holding, with no broker value to use, still follows its quote.
- A listing without volume data keeps today's behavior, stalled or not. So does one with no trade in the last year, which looks the same; a holding already on its broker's value stays on it.
- A holding already linked when this shipped switches at the first sync or refresh that has both a stalled quote and a usable broker value.
- yfinance exposes the rows behind a single quote only through a private method. If it goes away, a single quote no longer tells whether it is stalled, a holding already switched stays switched, and the daily refresh still decides.
- While today's row has no close yet, a single quote can already carry a new price, which ends the stall. The daily refresh reads only the rows, so until that row is filled in it can still take the quote as stalled and go back to the broker's value.

## Enforced by

`backend/tests/test_stalled_quote.py`, `frontend/src/components/asset-stalled-quote-hint.test.tsx` and `frontend/src/pages/assets-stalled-quote.test.tsx`.
