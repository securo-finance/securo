# 0103. A price jump a split explains is suggested to the person, and never applied by itself

- Status: Accepted
- Date: 2026-12-22
- Origin: #1355
- Extends: [0016](0016-outbound-calls-and-no-telemetry.md)

## Context

A holding's units come from its ledger and its price from the market source. When the company splits its shares, the price changes by the ratio overnight and the ledger does not know: a holding of 1.63 units at 497.92 is quoted at 5.00 the next day and its value falls by 99%, until someone records a 1-for-100 split. A split enters the ledger by hand or with an import of orders, and nothing tells the person one is missing: they find out from a chart that dropped.

Yahoo Finance lists most splits, but not all, and it lists spin-offs as ratios that are not splits. A price alone cannot tell a split from a crash, a change of quote currency or a pence-for-pounds slip. Applying a wrong split multiplies a holding's units by 100, so the answer has to be the person's.

## Decision

- **A refresh looks, the person decides.** When a refresh sees a market-priced holding's price move by 1.4 or more either way against the stored one, it stores an `asset_split_suggestions` row (`backend/app/models/asset_split_suggestion.py`, migration `backend/alembic/versions/176_asset_split_suggestions.py`) and nothing else: the price is stored as before, and the units, the average price and the ledger stay as they were. The holding shows the suggestion with the units and average price it would have, and Confirm, Edit or Dismiss. Only Confirm or Edit records a split, through `add_transaction`, so every rule on a hand-recorded split applies. A split recorded by hand or imported answers a pending suggestion up to a week apart and in the same direction. A suggestion belongs to the ticker it was seen on: a holding changed to another ticker doesn't show it, and it neither holds back that ticker's own suggestions nor corrects its prices (only days stored before the jump was seen, which were still the old ticker's).
- **Where it runs.** Both refresh paths in `backend/app/services/asset_service.py` (the scheduled sweep and the single-holding refresh) call `asset_split_detection.record_jump` with the holding's row locked, before the new price overwrites the old. The rules are in `backend/app/services/asset_split_detection.py` and the routes in `backend/app/api/asset_split_suggestions.py` (`/api/assets/split-suggestions`, with `backend/app/services/asset_split_suggestion_service.py`). Only holdings with trades, no connection and no crypto type are looked at.
- **One lookup, never under a lock.** The history of a symbol is `get_daily_closes` from ADR 0080 (closes and splits, cached and throttled by `market_data_guard`). It is asked once per ticker, before the rows are locked, only for a holding whose price moved by 1.4x or more, and a failure or rate limit leaves the refresh as it was, without the history.
- **A listed split is trusted if it is whole.** A split the source lists from a week before the stored price up to today, in the direction of the move (until the market opens on a split's day, the latest close is the day before's, already divided), is taken when its ratio is a fraction of small numbers (3:2, 10:1). A ratio like 1.281 is a spin-off and suggests nothing.
- **Otherwise it is estimated, and only from evidence.** The move must be a common ratio (2, 3, 4, 5, 10, 20, 25, 50, 100, 1000, within 5% below 10 and 10% from 10 on), and with the closes it must happen on one day, not as a drift over several. A suggestion that was only estimated says so, and asks the person to check the ratio and the date with their broker. Without the closes (a rate limit, a provider that has none) it is estimated only when the stored price is at most a week old.
- **A factor of 100 is not trusted on a minor-unit market.** A pence quote shown in pounds, or the other way round, moves a price by exactly 100 on tickers ending in .L, .JO or .TA and on GBP, ZAR or ILS holdings, and looks like a split. Only a split the source lists is suggested there.
- **Not a split:** a move in another currency than the holding's (the closes and a single quote carry theirs; a price from the batch doesn't, so when the closes can't be read either, its currency isn't checked), a ratio that is none of the common ones and isn't listed (a drop to 43% of the price), a gradual fall, a price that comes back (an estimated suggestion that the price undoes within 30 days is deleted, and no reverse split is suggested), a split the ledger already has, and one dated when nothing was held. A dismissed suggestion stays, and the same event is not suggested again.
- **The days stored at the old price follow the split.** A refresh before the market opens on the split's day stores the previous close under that day, and the split is seen on the next one. Replayed with the split, that day would be worth 100 times too much. When a suggestion is answered with a split, the prices the refresh stored from the suggested date (or the split's, if later) up to the day it saw the jump, the holding's current one included, are divided by the recorded ratio if they are nearer the old price than the new (`rescale_old_prices`). The day's value stays the same. Days before the suggested date are never touched, so that a mistyped date can't damage prices that are right; if the suggestion itself was dated late (its lookup failed) and the person moves it back, the split's day keeps its old price. It is done once: changing or deleting that split later doesn't redo it, so that one day can then be off.
- **Not detected.** Splits before this existed (there is no scan of the past); a split with no price move in a refresh (a holding not refreshed that day, or a move under 1.4x); a synced holding, whose provider reports the units itself; a manual valuation; crypto; two events in one refresh; a source that has already divided its past closes without listing the split, since its closes then show no jump; a split in a ratio only trusted when listed (3:2, 7:1, 1-for-8) whose lookup failed, since the price is stored and the next refresh sees no jump; and an estimate that Yahoo later lists differently (it is not upgraded).
- This extends Yahoo Finance's row in ADR 0016:

| Call | Where | Happens only when |
|---|---|---|
| Yahoo Finance (daily closes and splits of one symbol) | `providers/market_price.py` | a refresh sees a holding's price move by 1.4x or more |

## Consequences

- The call sends a symbol and a date range, as in ADR 0080; no holding, amount or account. It happens only for a holding that moved by 1.4x, so a calm day asks for nothing.
- The backup format is 1.4: a dismissed suggestion must stay dismissed after a restore, or the same jump would come back.
- The units of a holding the person never answers stay as they are, and its value stays wrong until they answer. That is the price of never guessing.
- Later changes to the refresh must keep the lookup before the lock and the suggestion free of any write to the ledger.

## Enforced by

`backend/tests/test_asset_split_suggestions.py`: the ratios worked out by hand (a 1-for-100 estimated, a listed 10-for-1, a reverse 10-for-1, a listed 3:2, a 1.281 spin-off, a 2.33 drop, a change of currency, a pence listing with and without a listed split, a drift, lagging bars), the refresh changing no units, a dismissed suggestion not returning, the price coming back, the holdings left out, the market source never asked without a jump, once per ticker and never under a lock, a rate-limited lookup, both refresh paths, and the routes (list, accept, accept edited, dismiss, answered twice, viewer, other workspace, a rule refusing the split, a split recorded by hand). `backend/tests/test_backup_money_tables.py` holds the round trip, and `backend/tests/api_contract/baseline.json` the routes' statuses.
