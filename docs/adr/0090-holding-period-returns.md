# 0090. Holding returns use the portfolio performance engine

Status: accepted

## Context

The Assets table already shows each holding's gain since its cost basis, but
not how that holding performed over the period selected for the portfolio.
Calculating a percentage in the browser from the current balance would ignore
buying, selling, fees, provider snapshots and currency conversion. It would
also disagree with the flow-adjusted return shown on the Performance tab.

## Decision

`GET /api/assets/performance?include_holdings=true` adds a `holdings` list to
the existing performance response. The portfolio service computes each item
from the same primary-currency values, trades and observation window used by
the portfolio and benchmark series.

- A holding's `period_return_pct` is time-weighted and starts at its own first
  observed positive value inside the requested window. A holding bought during
  the period therefore reports a shorter `start_date`; it is never treated as
  if it had been held from the beginning.
- `weight_start_pct` uses the holding's value at that own start divided by the
  portfolio value at the same date. `weight_end_pct` uses the final observed
  values.
- `contribution_pct` links the holding's daily weight times its daily return
  into the portfolio return with the Carino factor. It is the holding's
  contribution to the displayed portfolio return over the shared observations,
  not a prediction and not a tax result.
- A market trade splits its day at the trade price, for the contribution as
  for the portfolio's TWR, so contributions still add up to the portfolio
  return when holdings are bought and sold on the same day.
- A holding that enters at a value other than its recorded cost contributes
  that first-day difference, because the portfolio return counts it too.
- `contribution_pct` is `null` when it cannot be reconciled: the portfolio
  lost everything, or a holding already owned closes a day below what was put
  into it that day while the portfolio's close covers its own purchases. The
  per-holding period return remains available.
- Money remains in its native currency at rest and is converted with the same
  dated FX book as portfolio performance. Return calculations never use a
  made-up one-to-one conversion.
- The holding list is opt-in. `include_holdings=false` preserves the previous
  payload size and behavior.

The service uses the same TWR path as portfolio performance. It does not use a
second frontend formula, and MWR remains a portfolio-level IRR without
holding-level risk metrics.

`max` is accepted as a performance period. The backend resolves it to the
portfolio's own inception through the normal `max(requested_start,
earliest_portfolio)` rule instead of inventing a fixed multi-year horizon.

## Consequences

- The Assets table can show a period return and contribution beside the
  all-time gain/loss without loading one performance request per holding.
- A holding with no observed positive value in the window is omitted rather
  than displayed as zero.
- A partial holding coverage is visible through its `start_date`, and the UI
  must label it as since-added when that date differs from the page period.
- MCP and reports can reuse the same response contract later.

## Enforced by

`backend/tests/test_portfolio_performance_service.py` covers linked
contribution, holdings present at the start and holdings added mid-period.
`backend/tests/test_benchmark_api.py` covers the REST serialization and
opt-in flag. The Assets page test covers the period-return column and the
shared period selector.
