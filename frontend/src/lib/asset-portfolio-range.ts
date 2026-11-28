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

const STORAGE_KEY = 'securo:assets:portfolioRange'

const VALID_KEYS = new Set<PortfolioRangeKey>(['3m', '6m', 'ytd', '1y', '3y', '5y', 'all'])

export function loadPortfolioRange(): PortfolioRangeKey {
  try {
    const raw = localStorage.getItem(STORAGE_KEY)
    if (!raw) return 'all'
    if (VALID_KEYS.has(raw as PortfolioRangeKey)) return raw as PortfolioRangeKey
    // Backwards compatibility with any earlier JSON-encoded value.
    const parsed = JSON.parse(raw) as { key?: unknown } | null
    if (parsed && typeof parsed === 'object' && VALID_KEYS.has(parsed.key as PortfolioRangeKey)) {
      return parsed.key as PortfolioRangeKey
    }
    return 'all'
  } catch {
    return 'all'
  }
}

export function savePortfolioRange(key: PortfolioRangeKey): void {
  try {
    localStorage.setItem(STORAGE_KEY, key)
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
 * Slice a fill-forwarded, ascending portfolio trend to `[window.from, window.to]`.
 *
 * Because the backend only emits dates where an asset's value changed, a
 * portfolio whose value stayed flat across the start of the window would lose
 * its opening point if filtered naively. We carry forward the latest row before
 * `window.from` onto `window.from`, and if no points fell inside the window at
 * all we also anchor `window.to` so Recharts draws a flat line instead of a
 * single dot.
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
      prev = row
    } else if (row.date <= window.to) {
      inRange.push(row)
    }
  }

  const result: T[] = []
  if (prev && (inRange.length === 0 || inRange[0].date > window.from)) {
    result.push({ ...prev, date: window.from })
  }
  result.push(...inRange)

  if (result.length === 1 && result[0].date < window.to) {
    result.push({ ...result[0], date: window.to })
  }

  return result
}
