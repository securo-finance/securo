# 0094. A fixed-income holding's days before its first value are filled in from its rate, on request

- Status: Accepted
- Date: 2026-12-15
- Origin: #2292 (part 2: fixed income)
- Extends: [0080](0080-filled-in-holding-values.md), [0016](0016-outbound-calls-and-no-telemetry.md), [0025](0025-performance-benchmark-sources.md)

## Context

ADR 0080 fills a holding's days before it was added from a market symbol's closes, and leaves out fixed income: a CDB, an LCI or an LCA has no symbol. A connection reports such a holding late as often as a stock. A CDB bought in August can show its first balance at the end of September, and the Performance tab stays flat until then, with the whole yield landing on that day.

Its value follows a rule its holder knows, though: a fixed rate, or a percentage of the CDI (or the SELIC, or the IPCA) plus a rate on top, accrued over business days. And the connections that report these holdings also report their trades, each deposit and redemption with its units and unit price, so the holding is valued from its ledger like a stock. Once there is a price for each day, ADR 0080's machinery applies as it is.

## Decision

- **Prices from the rate, stored like the market's.** For each business day of the gap, the unit price the first purchase paid, grown at the holding's rate (`accrual_model.growth_by_day` in `backend/app/services/accrual_model.py`), is stored as an `AssetValue` with `source = "accrual"` (`ACCRUAL_SOURCE`). It is a filled-in price like ADR 0080's. `FILLED_SOURCES` holds both sources, and `is_filled()` and `reported_values()` (with the model in `backend/app/models/asset_value.py`) tell them from reports in every reader. The same readers value it with the shares the ledger holds each day, and it counts only while `filled_prices_count` holds. A reported value on its day supersedes it, and removing the holding's filled-in values removes it. No reader treats the two sources differently, and no column is added. The rules are in `backend/app/services/accrual_fill_service.py`, behind ADR 0080's routes.
- **Offered** (`accrual_fill_service.may_accrue`) for a holding a connection syncs as fixed income (`type` FIXED_INCOME) of a kind that grows at its rate until it matures (`subtype` CDB, RDB, LC, LCI or LCA), valued from its ledger. Treasury bonds and other fixed income the market prices are left out: their price moves with interest rates, not along their rate. A holding whose connection sends no trades is left out too, by ADR 0080's rule: nothing says how many units were held. The gap is ADR 0080's. The first purchase must say what it paid per unit, and the first value must report its gross value, which says what the bank holds back as tax. Something must also be able to check the rate (below). Otherwise the holding is not offered. That leaves out a holding whose first value was synced before connections reported gross values.
- **The person confirms the rate.** The dialog proposes what the connection states (`accrual_model.model_from_pluggy`: Pluggy's `rateType`, `rate` and `fixedAnnualRate`), and the person can correct it: a fixed rate a year, or a percentage of the CDI, the SELIC or the IPCA plus a rate a year on top. The rate is sent with the fill and not kept.
- **The convention the banks' own balances follow.** It was checked against real CDBs (prefixed, a percentage of the CDI, IPCA plus a rate), whose bank balances it matches within a tenth of a percent of the gain over months.
  - A year has 252 business days on the national calendar.
  - The CDI and the SELIC accrue by business day: a day earns the rate dated the business day before it.
  - The IPCA applies one month late: each business day of a month earns the previous month's IPCA, spread evenly over the month's business days.
  - Money put in on a day the market is closed starts earning on the next business day.
  - A rate not yet published is the last one published, for up to a week (daily rates) or two months (the IPCA). Beyond that the day has no growth and the fill answers `no_data`.
- **Checked against everything the holding knows** about the days from its first purchase up to its first value:
  - the first value's gross value per unit held;
  - each trade's price, the first purchase's own aside (the growth starts from it), since a deposit or a redemption is made at its day's unit value before tax;
  - the prices filled in earlier.

  Each gain must match the rate's within a tenth of the gain the holding reports, give or take a business day and the figure's own rounding. The business day covers a connection that dates a balance by the day it reports it, which can be a business day before or after the one it was computed for. The tenth is of the reported gain, not the rate's, so a rate that runs high does not widen its own tolerance. The rounding is a cent for a balance or a trade (sums of money) and the price column's last place for a filled-in price: a holding of R$ 1 gets a cent, not a free pass. A miss stores nothing. It answers `mismatch` with the first day missed and what was checked: the first value (the holding's value before tax, by the rate and as reported), a trade, or a price filled in earlier (one unit's value each way). A purchase dated by another one shows up here: when a connection reports a CDB's issue date for a purchase made weeks later, the rate grows it far beyond the first balance.
- **Index rates from the Central Bank, under the benchmarks' switch.** `get_index_rates` in `backend/app/providers/index_rates.py` reads the CDI (SGS series 12), the SELIC (11) and the IPCA (433) through ADR 0025's two SGS transports. It does so only when someone fills a holding at an indexed rate, and only while `PERFORMANCE_BENCHMARKS_ENABLED` is on. With the switch off, an indexed rate answers `indexes_disabled` and a fixed rate still fills. A year of a series is read at once and kept in the shared market-data cache (`market_data_guard`). A past year whose last rates are in (December's IPCA, the last week's daily rates) is kept for a week, and any other year for an hour, since a year's last rates are published in the next. Fills in the same session share it.
- **Before and after tax.** A filled-in unit price is before tax, like a market close, and Performance reads it as it is. What could be withdrawn (the holding's chart, net worth, reports) is less, by the income tax the bank holds back on the gain. Securo keeps no table of who pays what: whether a holding is taxed, and how much, depends on the law, which changes, and on when it was bought (an LCI or an LCA exempt when it was bought, taxed when bought later). The bank's figures already hold that. Each filled-in row keeps the share that stays after tax as its `amount` ÷ `gross_amount`. The share comes from the first value's own net and gross figures, as a share of the gain over what was paid for the units held, at average cost (`accrual_fill_service.tax_share`, `AverageCost`). Each day applies it to that day's gain over the same average, and the views of what could be withdrawn apply the row's share to its price (`asset_service.filled_net_price`). A market close keeps a share of 1. Both lines therefore lead into the first value without a step.
- **A fill applies to the holding as it was when the rates were read**, as in ADR 0080. The rates are read outside any lock. Under the holding's lock, with the workspace held active (ADR 0052), the gap is read again, and the rates are read again if it changed.
- **One dialog for both.** The gaps list gives each gap its `kind` (`market` or `accrual`) and the rate its connection states, and it lists the holdings filled from their rate. The fill route takes either `symbol` or `model`. On the Performance tab, holdings of both kinds are filled together.
- This extends the Central Bank of Brazil's row in ADR 0016 (added by ADR 0025):

| Call | Where | Happens only when |
|---|---|---|
| Central Bank of Brazil SGS (CDI, SELIC or IPCA, a year at a time) | `providers/index_rates.py` | `PERFORMANCE_BENCHMARKS_ENABLED`, and someone fills in a fixed-income holding's days at an indexed rate |

## Consequences

- What leaves the server is a series number and a year. No holding, amount or rate is sent.
- The tax held back on a filled-in day is an estimate. It is the first value's share of the gain, applied to every earlier day, while income tax falls with the months held and IOF takes more in the first 30 days.
- Unit prices keep the price column's six decimals: a holding priced at R$ 0.01 a unit moves in steps of a hundredth of a percent.
- Left out: fixed income a connection reports without trades, like any holding without a ledger; Treasury bonds, whose published daily prices could fill them as a symbol's closes do (ADR 0080); and fixed income that pays coupons.
- The indexes are Brazil's, since these holdings come from Brazilian connections. Another index needs a source, and a row in ADR 0016.
- Some banks prorate the IPCA between a contract's monthly anniversaries rather than over calendar months. Their IPCA-linked balances follow this convention over whole months but can stray from it by several percent of the gain within a month, which the 10% allows.

## Enforced by

- `backend/tests/test_accrual_model.py`: the calendar, the CDI's dating, the IPCA one month late, the last published rate standing in, money put in on a closed day, and Pluggy's terms.
- `backend/tests/test_index_rates.py`: no request with the switch off, a year read once and kept (and how long, by whether it is over and its last rates are in), both transports, a monthly series dated by its month, and a year no source answers for.
- `backend/tests/test_accrual_fill.py`:
  - what is offered, the fill and its rows, and a rate that misses;
  - an index, the IPCA one month late and too old to stand in, a purchase dated by another, a balance dated a business day off, a second purchase on the first day, a trade or a redemption inside the gap, a purchase on a closed day, a holding that changes while the rates are read, and a small holding's rounding;
  - the switch off, and an index that cannot be read;
  - removal, and a viewer and another workspace refused;
  - the tax held back and its average cost, a note's tax as its bank holds it back, a first value without its gross value, both lines leading into the first balance, a reported value superseding a filled-in one, filled-in values counting nowhere once the ledger no longer adds up, and Performance.
- `backend/tests/api_contract/baseline.json` holds the routes' statuses.
