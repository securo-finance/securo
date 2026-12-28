# 0100. Returns count what a holding paid out, on its ex-date and before tax

- Status: Proposed
- Date: 2026-12-22
- Origin: issue #2457 (part 4; parts 1 and 2 are ADR 0094 and ADR 0099)
- Extends: [0090](0090-holding-period-returns.md), [0094](0094-asset-payouts-in-their-own-table.md)

## Context

Performance measured price alone. When a stock pays a dividend its price drops by about as much, so that day read as a loss and a holding that pays well looked worse than it did. ADR 0094 records payouts; nothing counted them.

## Decision

- **A payout is money that leaves the holding**, in the time-weighted and the money-weighted return, for the portfolio and for each holding. `portfolio_performance_service._add_payouts` adds it to the flows once they are built. `_cash_flows` does not read payouts, so the "Invested" line, built from the same flows, never moves with one. Units, average price and cost do not change either.
- **Gross**, before the tax withheld, as trades are measured. A return of capital counts too: the price drops by it like by any payout. It stays out of received income and of the yield (ADR 0094).
- **On the ex-date, or on the payment date when none is recorded.** With an ex-date it counts from that day, received or not, since the price has already dropped; until the cash arrives the return is ahead of the portfolio's value, which does not show money still to come. Without an ex-date it counts once received. A payout behind an ignored credit never counts.
- **Where the price can show it.** A payout dated on a day the holding has no price counts on its next price within a week, and on its own date when there is none; until that week is over it waits, since the price may still be about to drop. The day is found from the whole history and only then checked against the period, so every period agrees on it. On a day the holding is traded it belongs to the units held before the trades, so it counts with the first trade's price: a sale at the lower price is no loss, and units bought that day earn none of it. Dated after everything was sold, it counts on the day the holding left. Dated before the holding's first valuation, it is left out, as that value is already without it.
- **Never on top of a drop already taken as money out.** A synced fixed-income holding with no trades has a lower balance read as a redemption where its snapshots carry no share count. A payout explains the drop shown by the first balance after it, and any other within a week before or after, nearest first; each drop explains only as much as it holds, and only the part of the payout above them counts. That part waits out the week too, even when a balance arrives sooner, as one later in that week may still show the drop. With no balance since the payout, it goes on waiting for the next one. A holding marked to market has no drop to wait for while its payouts are too small for the next balance to be read as a redemption: there they count as on any other price. What a fall already read as a price move shows of them is not awaited either, so it counts at once and only the rest may wait. When its provider withdraws the holding, the whole last balance is such a drop, so a last payout is taken as part of it.
- **Converted at the stored rate of the day it counts.** A currency with no rate is left out and named in `unconverted_payout_currencies`, never added 1:1.
- **Benchmarks follow.** The money-weighted comparison takes the same money out of the benchmark on the same day. Stocks and funds from Yahoo use closes adjusted for dividends, and the holdings are priced with closes that are not, live and filled in (ADR 0080), so both sides count income once. A price-only index still leaves its dividends out; the Performance tab says so.
- **The holding's total return** is its price gain plus `payout_total`, everything counted by the same dates and before tax. It is a plain sum of what was recorded: it does not wait for a price, it keeps a payout from before the first valuation, and it leaves out one with no rate into the holding's currency. `yield_on_cost` is the income received in the last twelve months over what the units held cost, and is empty when units were sold in that time, as part of the income came from them. `gain_loss` and `realized_gain` stay price only.

## Consequences

- Past figures change for anyone who recorded payouts: returns, contributions, risk figures and the holdings' total return. The Performance tab says returns include income.
- A payout recorded for a yield that stayed inside the holding counts twice, once in its value and once as a payout. Nothing in the data tells the two apart; the interface asks to record only income that was paid out. A reserve synced as an asset (ADR 0093) is the exception: every change in it is money moved, so a payout is the only way its yield shows.
- A price stored under the wrong day parts a payout from its drop. The daily refresh stores the last close under today, so one that runs before the market opens shows the ex-date's payout as a gain until the next day's price.
- A trade on a day with no close leaves the holding at its last close, so a period cut between that trade and the next close sees the payout without the drop. The whole period is right.
- Payouts from a stretch with no prices are measured against the last known one, which overstates a time-weighted return when the price rose. Filling in the price history (ADR 0080) corrects it.
- A synced holding with no trades has no record of units sold. If its provider lowers the reported cost after a redemption, past payouts are compared with the cost of what is left.
- Without an ex-date, the days between the price drop and the payment still read as a loss.

## Enforced by

`backend/tests/test_portfolio_payouts.py` covers the ex-date drop, trade days, the period's edges, sold and archived holdings, days with no price, balances read as redemptions, received and ignored credits, currencies, the benchmark, the "Invested" line and the number of queries.
