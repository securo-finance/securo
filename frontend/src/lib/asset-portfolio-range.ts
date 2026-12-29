/**
 * Period range presets, window filtering, and localStorage persistence for the
 * Assets portfolio value chart.
 */

import { addMonthsIso, type PeriodWindow } from './report-period'

export type PortfolioRangeKey = '3m' | '6m' | 'ytd' | '1y' | '3y' | '5y' | 'all'

export interface PortfolioRangeOption {
  key: PortfolioRangeKey
  labelKey: string
}

export const PORTFOLIO_RANGE_OPTIONS: readonly PortfolioRangeOption[] = [
  { key: '3m', labelKey: 'reports.range3m' },
  { key: '6m', labelKey: 'reports.range6m' },
  { key: 'ytd', labelKey: 'reports.rangeYtd' },
  { key: '1y', labelKey: 'reports.range1y' },
  { key: '3y', labelKey: 'reports.range3y' },
  { key: '5y', labelKey: 'reports.range5y' },
  { key: 'all', labelKey: 'assets.rangeAll' },
]

const PORTFOLIO_RANGE_STORAGE = 'securo:assets:portfolioRange'

const VALID_KEYS = new Set<PortfolioRangeKey>(['3m', '6m', 'ytd', '1y', '3y', '5y', 'all'])

export function loadPortfolioRange(): PortfolioRangeKey {
  try {
    const raw = localStorage.getItem(PORTFOLIO_RANGE_STORAGE)
    if (raw && VALID_KEYS.has(raw as PortfolioRangeKey)) {
      return raw as PortfolioRangeKey
    }
    return 'all'
  } catch {
    return 'all'
  }
}

export function savePortfolioRange(range: PortfolioRangeKey): void {
  try {
    localStorage.setItem(PORTFOLIO_RANGE_STORAGE, range)
  } catch {
    // Storage unavailable (private mode or quota)
  }
}

/**
 * Resolve the inclusive `[from, to]` date window for a portfolio range preset,
 * or `null` when the full history should be shown (`all`).
 */
export function portfolioRangeWindow(
  key: PortfolioRangeKey,
  today: string,
  fyStartMonth = 1,
): PeriodWindow | null {
  switch (key) {
    case 'all':
      return null
    case '3m':
      return { from: addMonthsIso(today, -3), to: today }
    case '6m':
      return { from: addMonthsIso(today, -6), to: today }
    case '1y':
      return { from: addMonthsIso(today, -12), to: today }
    case '3y':
      return { from: addMonthsIso(today, -36), to: today }
    case '5y':
      return { from: addMonthsIso(today, -60), to: today }
    case 'ytd': {
      const [y, m] = today.split('-').map(Number)
      const fyYear = m < fyStartMonth ? y - 1 : y
      return {
        from: `${fyYear}-${String(fyStartMonth).padStart(2, '0')}-01`,
        to: today,
      }
    }
  }
}

/**
 * First day of the income shown for a range preset, or `undefined` for all of
 * it. Income is read by month, so a range covers whole months, the current one
 * included: 3M late in December starts on October 1st.
 */
export function incomeStartDate(
  key: PortfolioRangeKey,
  today: string,
  fyStartMonth = 1,
): string | undefined {
  const window = portfolioRangeWindow(key, today, fyStartMonth)
  if (!window || key === 'ytd') return window?.from
  return `${addMonthsIso(window.from, 1).slice(0, 7)}-01`
}

/**
 * Slice a fill-forwarded portfolio trend to `[window.from, window.to]`.
 *
 * Because the backend only emits dates where an asset's value changed, we carry
 * forward the latest row before `window.from` onto `window.from`, and extend
 * the final in-window value flat to `window.to` when the last recorded update
 * predates the end of the window.
 */
export function filterPortfolioTrend<T extends { date: string }>(
  trend: readonly T[],
  window: PeriodWindow | null,
): T[] {
  if (!window) return [...trend]
  if (trend.length === 0) return []

  const inRange: T[] = []
  let prev: T | null = null
  for (const row of trend) {
    if (row.date < window.from) {
      if (!prev || row.date >= prev.date) prev = row
    } else if (row.date <= window.to) {
      inRange.push(row)
    }
  }
  if (inRange.length > 1) {
    inRange.sort((a, b) => a.date.localeCompare(b.date))
  }

  const result: T[] = []
  if (prev && (inRange.length === 0 || inRange[0].date > window.from)) {
    result.push({ ...prev, date: window.from })
  }
  result.push(...inRange)

  if (result.length > 0 && result[result.length - 1].date < window.to) {
    result.push({ ...result[result.length - 1], date: window.to })
  }

  return result
}
