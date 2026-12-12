# 0065. Risk metrics on the performance series

Status: proposed

## Context

The Performance tab (#1096) answers "how much did I earn?" but not "how
bumpy was the ride, and did the return pay for it?". The same window can be up
12% with 8% or with 30% volatility, and the deepest fall matters more than the
final number for anyone who had to live through it.

The daily, flow-adjusted time-weighted return index per scope already exists
on the server, and so does a formatted daily series per benchmark. Risk
statistics need nothing else.

## Decision

Add a pure module, `backend/app/services/risk_metrics.py`, used by the API,
the MCP server and later reports. A thin adapter,
`backend/app/services/portfolio_risk.py`, converts the performance service's
cumulative percentage series into the index levels the module consumes and
derives the annualization frequency from the dates actually present:

- simple daily returns, not log returns: the performance service produces a
  time-weighted index from simple returns, and mixing the two definitions
  changes the result by a few percent on long windows.
- 252 periods per year by default, configurable for calendar-daily series.
  The adapter uses the observed sampling frequency, because some performance
  windows contain monthly valuation snapshots rather than trading days.
- annualized volatility: sample standard deviation of daily returns × √252.
- Sharpe: mean daily excess return over the daily risk-free rate, divided by
  the daily standard deviation, × √252.
- Sortino: mean daily excess return over the daily minimum acceptable return,
  divided by the downside deviation below that target, × √252.
- Calmar: annualized return over the absolute maximum drawdown.
- drawdowns are negative fractions from the running peak; `max_drawdown` is
  the minimum, `current_drawdown` the last.
- annualized return needs at least two observed returns spread over at least
  365 days, and compounds the window return over the elapsed calendar time:
  `(end / start) ** (365.25 / days) - 1`. A window under a year is not raised
  to a yearly rate (the GIPS rule): two returns in a week compounded into
  +109%, and a steep one into a number with dozens of digits. The elapsed days,
  not a periods-per-year rounded from a sparse series, set the exponent, so
  four valuations over 2.76 years are not read as four years. A benchmark
  counts the days of the shared window, up to its end, not up to its last
  close: that close is usually a day or more before the end the portfolio
  reaches, and the index holds its level until then. Calmar divides the
  annualized return, so it is undefined under a year too.
- Sharpe, Sortino and Calmar need at least 60 returns. Volatility and drawdown
  remain available on shorter windows because they describe the observations
  themselves rather than extrapolating a short rally into an annual rate.
- ratios with an undefined denominator are `null`: Sharpe with zero
  volatility, Sortino with no downside days, Calmar with no drawdown. A zero
  would read as a real result.
- fewer than two observations, non-positive values and non-finite numbers
  raise `RiskMetricsError` instead of yielding a number.

The performance response exposes the metrics for the portfolio and every
benchmark, and the Performance tab renders them beside the return chart. The
module remains free of a database, clock and network so agents, MCP clients
and later reports can reuse the same implementation.

Risk metrics apply to the time-weighted return only. A money-weighted return
is one IRR path derived from the timing of cash flows, not a series of
periodic portfolio returns, so the UI and API omit risk when that method is
selected.

Risk starts at the performance engine's observation boundary, the first date
on which the holdings already introduced have real valuations. Earlier flat
points are a display device for the chart, not observations: treating them as
zero-return days understates volatility. Unchanged weekend snapshots are also
left out, because a calendar-day series puts artificial zero returns into the
week while carrying the previous close. A weekend whose value really moved is
kept, so 24/7 holdings such as crypto still contribute their returns. A
requested period longer than the available valuation history
therefore reports the same risk window; the UI states that the window is
limited by available valuations. Sparse sync histories may carry a valid
return between endpoint observations; when that leaves fewer than two points
at the observation boundary, risk is omitted rather than reconstructing a
fake daily path from the chart's flat prefix.

The performance response also reports that observation boundary separately
from the requested start date. The chart can carry display values back to the
requested start (or portfolio inception), but the UI can now distinguish that
potentially incomplete prefix from the observed valuation window instead of
presenting the requested period as a fully measured return history.

The portfolio's observed weekdays are the comparison calendar. Every benchmark
is sampled on those same dates, carrying its last close across a holiday or a
missing quote. This keeps the observation count, volatility and ratios
comparable instead of measuring the portfolio over weekends while the index
only sees trading days. The filled series used to draw the chart still does
not manufacture observations; risk applies the shared calendar explicitly.

## Consequences

- The math is unit-tested on synthetic series with hand-computed values, with
  no database, clock or network in the way.
- The API can expose the same numbers to agents and MCP clients without a
  second implementation in the frontend.
- The risk-free rate is the caller's decision. Zero is the default; the
  Índice DI the performance tab already fetches is the natural CDI proxy.
- Dividends (#1334) and allocation targets (#897) change the inputs of the
  performance service, not the math here.
