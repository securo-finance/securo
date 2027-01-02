# RFC — Portfolio performance tab

Status: proposed · Builds on [RFC #235 (investment ledger)](rfc-235-investment-ledger.md)

## Problem

The Assets page shows what a portfolio is *worth*, not how well it *did*. A
chart of total value rises every time money is added, so it cannot answer the
questions an investor actually asks:

- What did my investments return over the last year, net of what I put in?
- How does that compare with the Ibovespa, the S&P 500 or the CDI?
- How did one wallet (say, one broker account) do on its own?

Brokers answer this with a **time-weighted return** (TWR). This RFC adds a
Performance tab that computes it from the data Securo already has, and
compares it with any market index the user searches for.

## What the user sees

- A **Performance** tab next to Holdings and Transactions.
- A period picker (3m, 6m, YTD, 1y, 3y, 5y) and a scope: the whole portfolio
  or any mix of wallets and individual holdings. Named selections can be saved
  as views.
- Up to five benchmarks, found by searching: anything Yahoo has a daily price
  history for (indices, ETFs, funds, stocks, crypto, currencies) plus the B3
  Índice DI. Futures are left out because their series jumps at each contract
  roll. Indices Yahoo only quotes without history (many S&P, Cboe and MSCI
  ones) are dropped from the results when Yahoo's history check answers; if
  the check fails, results are shown unchecked, and one without history then
  shows as unavailable on the chart. Each gets its own line, final return and
  excess over the portfolio.
- Dragging across the chart shows the return between any two dates.
- A **return method** toggle: time-weighted (the default) or money-weighted.
  The choice is remembered with the period and scope.
- If a benchmark's data source fails, only that benchmark shows an error with
  a retry button. The portfolio's own return is always shown.

## Method: time-weighted return

The period is cut into intervals at every date where the portfolio is valued
or money moves. Each interval's growth is:

```
growth = (value at end + money taken out) / (value at start + money put in)
```

and the intervals are multiplied together. The result does not depend on
*when* or *how much* money was added: the same holdings show the same return
whether bought at once or over time. That is what makes it comparable with an
index, and it is the standard figure brokers report.

### When money in and out counts

- **Trades in market-priced holdings** split their day at each trade's own
  price, in ledger order. What was held is marked to the trade's price, the
  trade then joins or leaves the base at that price, and the rest of the day
  up to the close is measured on what is left. A commission bought nothing:
  it is a loss on the whole portfolio at the moment of the trade,
  `value / (value + fee)`. With one holding and no fees the day therefore
  reads its price move, whatever was traded in it: holding ten shares at
  100, buying ten at 105 and selling ten at 110 with the close at 110 is
  100 → 105 on ten shares, 105 → 110 on twenty and 110 → 110 on ten, +10%.
  Taking that buy at the open reads 7.3%, at the close 15%. Other holdings
  have no price between closes, so they stay at their last valuation until
  the day's close. Trades saved together (an import) share a timestamp and
  have no order of their own: sales of other holdings go first, as they
  fund the buys, and a holding's buys precede its own sales.
- **Contributions** from holdings without trade prices (a manual asset's
  first value, a synced purchase seen in the share count) are made at the
  price the day is valued at, so the day's move up to that price belongs to
  what was already held. The interval is measured on the earlier holdings,
  and the new money joins the base only after it.
- **A synced purchase only the next snapshot shows** was made at the earlier
  snapshot's price, so it is exposed to the move between the two and also
  counts from the start.
- **Withdrawals** without a trade price (a redemption seen in a balance, a
  manual asset's sale) count at the end of the day. Sale proceeds are the
  *result* of that day's price move, so they belong in the outcome. A sale
  with a price gets the same result from its own sub-period.

Same-day buys and sales are kept apart rather than netted, so a day trade is
measured on what was put in, not on the net difference.

Worked example — 10 shares bought at 100, last valued at 110, all sold the
next day at 99:

| Timing used for the sale | Interval growth | Return |
|---|---|---|
| End of day (this RFC) | (0 + 990) / 1100 → then compounded | **−1%** |
| Start of day (naive) | 0 / (1100 − 990) | **−100%** |

The naive version subtracts the proceeds from the base *before* the drop that
produced them, which turns any sale below the last valuation into a total loss
and inflates partial sales.

## Method: money-weighted return

The toggle switches the portfolio, every benchmark and the drag-to-measure
range to a **money-weighted return**: the internal rate of return (IRR) of
what the portfolio held at the start, every amount put in and taken out, and
what it is worth at the end. It answers a different question from the
time-weighted return: not *how did the holdings do* but *how did my money
do*, so the timing and size of contributions changes it.

The rate is solved per point (and again for a dragged range) from

```
value at end = held at start · g + Σ (money put in − money taken out) · g^(1 − t)
```

where `t` is each flow's position in the span as a fraction of it (0 at the
start, 1 at the end) and `g` is the growth over the whole span, so the result `g − 1` is a cumulative
percentage on the same scale as the time-weighted chart rather than an
annualised rate. The span runs from the first money in to the last value held
or taken out: the days before the first buy and after selling everything do
not stretch or dilute the rate, and the line stays flat after a full sale.
The solver is Newton's method on `ln g`, warm-started from the previous
point; when that does not converge it searches a bracket, falling back to
bisection. Cash that changes sign more than once over time (money taken out
and put in again) can balance at more than one rate; for such cash the
solver always starts from 0, as the client does, so the line and a range
over the same cash pick the same rate. When the two ends of the search
agree in sign but the cash still balances between them, both scan the same
grid on `ln g` and take the sign change nearest to 0%.

The line is solved on the chart's own dates, from the same per-point values
and money moved the response sends for dragging (below), and a dragged range
is solved the same way. Dragging from the chart's first date to any point
therefore reads exactly the line there, also on a date only a benchmark close
adds. Each point is solved over every flow before it, so the work grows with
both; it runs off the request's event loop.

Every flow counts on the date it is recorded, the first valuation that
reflects it, and money put in and taken out on the same day are kept apart
rather than netted, so a day trade that lost 1% reads as that and not as
all of its net cost lost: buys and sales from the ledger (a trade's fee on top of a buy
and off a sale's proceeds), contributions and withdrawals read from
share-count and balance changes, and money bought at a previous snapshot's
price. The start-of-day timing the time-weighted return uses only matters
within one interval, and is not modelled here.

Worked example: 100 held, halves to 50, another 100 is bought at the bottom
and both double. Time-weighted: 0.5 × 2 − 1 = **0%**. Money-weighted over 30
days with the buy on day 15: **+69.7%**, because most of the money caught the
recovery.

### Benchmarks under the money-weighted method

An index's own change is a time-weighted figure, so comparing it with a
money-weighted one would mix the two. Each benchmark becomes a **shadow
portfolio** instead: it is bought with what the portfolio held at the start
and with every later contribution at that day's price, and sold for every
withdrawal, and its money-weighted return is taken the same way. The excess
then answers "did my timing and picks beat buying the index whenever I
invested?".

- A benchmark whose data starts after the portfolio's is bought on its own
  first date with what the portfolio held then, and the excess compares the
  portfolio's money-weighted return over that same window. A dragged range
  that reaches before a benchmark's data has no return for it, as under the
  time-weighted method.
- Money the portfolio bought at a previous snapshot's price (a trade only a
  later snapshot reflects) is bought by the shadow at the index's price as of
  that snapshot too, so the move in between counts for both.
- When the portfolio is left with nothing on a day money moved (everything
  sold, also for nothing as a write-off, or bought and sold again the same
  day), the shadow sells everything that day too, so neither keeps
  compounding after the other has stopped.
- A withdrawal larger than the shadow holds (the portfolio did much better)
  only takes out what is there. The shadow is then empty first and its span
  ends earlier than the portfolio's, so the two cumulative rates cover
  different lengths of time; see Known limitations.

The response carries, only for this method, each point's value and money
moved for the portfolio and each shadow (`money_weighted`), so the client can
solve a dragged range without another request.

## Where the cash flows come from

Securo holds investments in several shapes. Each needs its own rule for
telling *money moved* apart from *market moved*:

| Holding | Valuation | Cash flows |
|---|---|---|
| Market-priced (ticker) holdings with a ledger | quantity held × stored daily close | each buy/sell on its own date, at `quantity × price ± fee`, converted with that day's FX rate |
| Synced holdings whose provider trades reconcile | provider snapshots | each trade lands on the first snapshot whose share count reflects it, so a valuation update a day later is not mistaken for a gain or a loss |
| Synced holdings without usable trades | provider snapshots | change in reported share count × new unit price. A unit price below 60% or above ~167% of the previous snapshot's is taken as a split, not a purchase. A value change alone never counts as a purchase |
| Synced fixed income (CDB, LCI, Tesouro, COE…) | provider balance | with a reported share count, only a change in shares is a purchase or redemption, so a balance that dips and recovers is a market move; without one, a balance *decrease* is a redemption (withdrawal), so moving money to another holding is not a loss; a full redemption without trades, once something proves it (ADR 0106), pays out the last balance |
| Manual assets (property, private funds…) | user-entered values | first appearance is a contribution; a sale returns `sell_price` the day after `sell_date`, or the last value when no price was entered (an explicit 0 writes it off) |

**Gross values.** Performance uses pre-tax values: income tax withheld on a
redemption is not an investment loss. Migration `134` stores the provider's
gross value next to the net (withdrawable) one. Holdings totals keep using net.

**Exact trade cash.** Synced fixed-income trades carry unit prices such as
`0.01007794` on quantities in the hundreds of thousands. Migration `135`
widens `asset_transactions.price` so `quantity × price` reproduces the cash
the broker reported.

## Benchmarks

- **Yahoo** indices: dynamic search over Yahoo's index lookup, histories from
  adjusted daily closes.
- **Índice DI B3**: daily CDI rates compounded into an index. Sources are
  tried in order, so one outage does not break it: BCB SGS SOAP
  (`www3.bcb.gov.br`), the BCB SGS JSON API, then Ipeadata's mirror of the same
  series. A source returning fewer than two observations falls through to the
  next. When none has two and one of them failed, the failure is reported
  (`unavailable`), since that source may have had the history.
- Histories are cached for an hour, searches for fifteen minutes. Failed
  requests and histories too short to compare are never cached.
- Each benchmark reports `source_error` (`unavailable`, `rate_limited`,
  `no_data`, `no_fx_rate`) instead of failing the whole request. The frontend does not keep
  such a response fresh, so revisiting the tab retries.

The benchmark line is the index's own change since the period start: a
time-weighted portfolio return is independent of cash flows, so it is compared
with the index itself rather than with a shadow portfolio. The money-weighted
method uses a shadow portfolio instead (see above).

A benchmark never moves the portfolio's own period. The portfolio is measured
from the period start (or its first valuation, if later); a benchmark whose
history begins after that is compared from its own first close, reported as
that benchmark's `start_date`. Its line starts there at 0, its return covers
that date to the end, and its excess is the portfolio's time-weighted return
over the same dates minus the benchmark's. A benchmark with no close after its
start (only look-back closes before the period, say) reports `no_data`
rather than a flat 0%.

An index quoted in another currency (Yahoo reports each symbol's; the Índice
DI is in reais) is converted to the portfolio's currency at each day's stored
exchange rate before its return is taken, the same rates that value the
portfolio's own foreign holdings. An S&P 500 line on a BRL portfolio therefore
includes the dollar's move against the real, as a BRL investor holding it
would see. When either currency has no stored rate at all, that benchmark
reports `no_fx_rate` rather than mixing currencies.

## Edge cases

Each row is a test in `backend/tests/test_portfolio_performance_edge_cases.py`,
with the expected return worked out by hand:

| Scenario | Expected |
|---|---|
| Everything sold above the last close (alongside a flat holding) | +10% |
| Everything sold below the last close (bought 1000, sold 990) | −1% |
| Half sold, the rest rallies (+10% then +10%) | +21% |
| Sold at a loss, bought back lower (−20%, then +20%) | −4% |
| Half the wallet goes bankrupt (close → 0), the rest gains 10% | −45% |
| Delisted holding written off by selling at 0 | −50% |
| Day trade with fees next to a flat holding | +2.40% |
| Ten held at 100, ten bought at 100 or 105, ten sold at 110, close 110 | +10% |
| Sold at 110 then bought back at 105 in ledger order, close 105 | +10% |
| Ten held at 100, ten bought at 105, close 110 | +10% |
| 2:1 split recorded as free shares (buy at price 0) | +10% |
| Manual asset sold above / at its purchase value | +30% / 0% |
| Manual asset sold without a price, last valued 20% up | +20% |
| Synced CDB fully redeemed with no trades, next to a flat holding | +0.5% |

## Known limitations

- **Dividends count only when recorded** on the holding or linked to their
  credit (ADR 0100). One nobody recorded still shows as a loss on its ex-date.
- **Splits** recorded as a `split` transaction change the shares held
  without moving money. Older ledgers that recorded the new shares as a buy
  at price 0 give the same result, as tested above.
- **Manual assets without trades.** Only an asset's first value counts as
  money put in. A later value raised because money was added reads as a
  gain; recording that money as a buy on the asset avoids it.
- **Delisted tickers** keep their last price until written off with a sale at 0.
- **Total wipeout.** Once the whole scope reaches zero, the time-weighted
  return stays at −100% even if new money arrives later. That is the
  definition of a compounded return, not a bug, but the UI could explain it.
- **Other holdings during a trading day.** Only daily closes are stored,
  and a trade carries a date but no time, so a holding not traded that day
  has no price at the moment of a trade. It stays at its last valuation
  until the close, as if the day's trades came before its move. The traded
  holding itself is exact. The error comes from the money the day brings in
  or takes out, not from how much was traded: a same-size switch from one
  holding to another, or a day trade, leaves the base unchanged and is close
  to exact. With `g = |net flow| / (portfolio value + net flow)`, `r` the
  other holdings' move that day and `τ` the share of that move that came
  before the trade, the day is off by about `r × τ × g`:

  | Day | Worst case (`τ = 1`) | Expected (`τ` unknown, ½ on average) |
  |---|---|---|
  | Buy 10% of the portfolio, the rest moves 2% | 0.18 points | 0.09 points |
  | Buy 4%, the rest moves 1.5% | 0.06 points | 0.03 points |

  Over a year each day's error follows the market's direction that day, so
  they mostly cancel out. With daily volatility `σ` and `N` such days, their
  spread is about `σ × g × √(N / 3)`, assuming the other holdings are most
  of the portfolio. Monthly purchases of 4% with 1.5% daily volatility come
  to about 0.1 points a year. Adding or withdrawing 10% of the portfolio on
  50 days a year comes to about 0.6 points.

  Removing it needs two things. The trade's time, which the provider
  interface does not carry (`HoldingTradeData` has a date only; IBKR Flex
  reports execution times). And prices during the day for the other
  holdings at that time: Yahoo keeps hourly bars for about two years and
  finer ones for weeks, with patchier coverage than daily closes. That is
  a new column and a new outbound call under ADR 0025, for an error of this
  size. Worth revisiting in its own change once trades carry a time.
- **Money-weighted return with no money in.** A scope that only shows money
  taken out (a sale whose purchase is outside the data) has no rate; the line
  repeats its last value.
- **An emptied shadow.** When the portfolio takes out more than its shadow
  holds, the shadow ends early and its cumulative rate covers a shorter span
  than the portfolio's. A public-market-equivalent method that lets the
  shadow go negative would keep the spans equal; it is not done here.
- **Benchmark fairness.** The Ibovespa is a total-return index (dividends
  reinvested), and the Índice DI compounds all of its income, so comparing
  either with a portfolio whose payouts are not recorded is unfair to the
  portfolio. `^GSPC` is price-only. For a portfolio of FIIs paying
  about 0.7–1% a month, the gap is roughly 8–12 points a year.

## Future work: dividends and other income

Payouts are now recorded in a table of their own (ADR 0094) and counted as
the model below says (ADR 0100). Expected income and reinvestment are still
ideas. The rest of this section is the original note.

### The model

A dividend is money leaving a holding. The engine already treats a sale that
way, so the rule is the same: the dividend is a **withdrawal on the ex-date**,
at its gross amount. On the ex-date the price drops by roughly the dividend
and the withdrawal adds it back:

```
growth = (value after the drop + dividend) / value before   ≈ 1
```

That is the total return a broker reports. Income is recorded as a new
`dividend` kind in the trade ledger (cash amount, tax withheld, ex-date and
payment date). It leaves units and average price alone, unlike `amortization`,
a return of principal, which also lowers the cost basis.

The cash usually also arrives in a bank or brokerage account. Performance
reads income **only from the ledger, never from account transactions**, so the
same money showing up as income in the account cannot be counted twice.

### Where the data comes from

| Source | What it offers |
|---|---|
| Pluggy | Investment transactions of type `INTEREST` (dividends, JCP, FII income, coupons) and `AMORTIZATION`, per holding. Securo already downloads them and drops them today. |
| SimpleFIN | No transaction types at all. Holdings are snapshots (symbol, shares, value). A dividend is a cash row whose description may say "DIVIDEND" or "REINVEST". |
| Enable Banking | Bank accounts only. A dividend is a credit with free text, not linked to any holding. |
| Yahoo | Dividend and split history per ticker by ex-date, for Brazilian stocks, FIIs and US stocks. |

So the approach is one expected-income source plus confirmation:

1. **Expected income** = Yahoo's dividend per share × shares held on the
   ex-date. Shares come from the ledger, or from snapshots for holdings
   without one.
2. **Confirmation**, strongest first: typed provider records (Pluggy
   `INTEREST`); account rows whose text names the ticker (for example
   "JUROS S/ CAPITAL – À VISTA s/ BRASIL ON NM – BBAS3"); otherwise the
   expected income stays marked as an estimate the user can edit.
3. Always dated on the **ex-date**. Providers report the payment date, which
   for Brazilian JCP can be months later. Dating by payment would leave a fake
   dip in the chart for that whole gap.

Description matching must require a ticker, never a keyword alone: "Rendimentos"
is also how Brazilian banks label the daily yield on an account balance.

### Reinvested dividends on snapshot-only holdings

This is the subtle case and the reason for the confirmation step.

**What happens today.** For holdings with no trade history (SimpleFIN, and
Pluggy holdings whose trades do not reconcile), the engine only sees
snapshots: "N shares worth X". When the share count goes up it must decide
why, and it always concludes *the owner bought more*. It prices the new shares
and records them as a contribution. For a real purchase that is right: new
money is not performance.

**Why that is wrong for dividend reinvestment (DRIP).** Many US brokerages
reinvest dividends automatically. The new shares are paid for by the holding
itself, not by the owner. Example:

1. 100 shares of VOO at $500 are worth $50,000.
2. VOO pays $1.50 per share. The price drops to about $498.50 on the ex-date.
3. A few days later the broker uses the $150 to buy about 0.294 shares at $510.
4. The next snapshot shows 100.294 shares × $510 = $51,150.

| | Correct | Engine today |
|---|---|---|
| What the 0.294 new shares are | the $150 dividend, reinvested | $150 the owner added |
| Return | 51,150 / 50,000 → **+2.30%** | 51,150 / (50,000 + 150) → **+2.00%** |

The dividend is part of the return, but counted as a deposit it vanishes. On
an index fund that is roughly 1.5–2% a year of return that never shows.

**How it gets recognised.**

1. Compute the expected dividend for the ex-date: 100 × $1.50 = $150.
2. Look for a share increase after the ex-date, within a window: a few weeks
   for US stocks, longer for Brazil.
3. Split the increase:
   - **Up to the expected dividend** it is reinvested income, recorded as two
     events that cancel out: the dividend leaving on the ex-date and the same
     amount bought back on the reinvestment date. Neither is the owner's money.
     Recording both, rather than ignoring the share increase, also avoids a
     dip between the ex-date (price falls) and the reinvestment (shares arrive).
   - **Anything above it** is real new money and stays a contribution. If the
     owner also bought $1,000 that week, the $1,150 increase becomes $150
     reinvested plus $1,000 contributed.
   - **If it is a little less than expected**, the gap is usually tax withheld
     at source (30% on US dividends for a Brazilian resident). The smaller of
     the two is the reinvested part; the gap is tax.

**Where it gets fuzzy.**

- *Long gaps between snapshots.* If a holding is not synced for weeks, a
  reinvestment can merge with purchases. The split rule above still gives a
  sensible answer.
- *Cash swept into a money-market fund.* Some brokerages put cash dividends
  into a fund (such as SPAXX) that is itself a holding. The dividend from VOO
  then appears as new shares of a different holding and is counted as a
  deposit there. Matching across holdings by date and amount is less certain;
  start with recognised sweep funds only.
- *Splits in the same window* are already excluded: a large unit-price jump
  between snapshots is treated as a split, never a purchase.
- *Brazil.* Brazilian brokers do not reinvest automatically, so this mostly
  affects SimpleFIN. Holdings with a full trade history need no guessing.

Because this is a heuristic, it should run only on holdings without a trade
history, and every reclassification should be labelled in the UI ("treated as
a reinvested dividend") so the owner can see it and undo it.

### Suggested order

1. Ledger kind, engine rule and manual entry, with tests.
2. Pluggy `INTEREST` / `AMORTIZATION` import.
3. Yahoo expected income for ticker holdings.
4. Reinvestment recognition and description matching (SimpleFIN, Enable Banking).
5. Splits and delistings from the same corporate-action data.

## Data model changes

| Migration | Change |
|---|---|
| `134_asset_value_gross_amount` | nullable `asset_values.gross_amount`; backfills exact anchors for Pluggy holdings |
| `135_asset_transaction_price_precision` | `asset_transactions.price` from `Numeric(18,6)` to `Numeric(28,12)` |

Both are additive. `downgrade()` reverses each.
