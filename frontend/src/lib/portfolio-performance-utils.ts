import type {
  BenchmarkMatch,
  CustomBenchmarkComponent,
  PortfolioPerformancePeriod,
  UserPreferences,
} from '../types'

const STORAGE_PREFIX = 'securo.performanceBenchmark.'
export const MAX_PERFORMANCE_BENCHMARKS = 5
export const MIN_CUSTOM_BENCHMARK_COMPONENTS = 2
export const MAX_CUSTOM_BENCHMARK_COMPONENTS = 6

export function benchmarkStorageKey(workspaceId: string): string {
  return STORAGE_PREFIX + workspaceId
}

function isBenchmarkMatch(value: unknown): value is BenchmarkMatch {
  if (!value || typeof value !== 'object') return false
  const benchmark = value as Partial<BenchmarkMatch>
  return (
    typeof benchmark.symbol === 'string' &&
    typeof benchmark.name === 'string' &&
    (benchmark.provider === 'yahoo' ||
      benchmark.provider === 'b3' ||
      benchmark.provider === 'custom') &&
    (benchmark.exchange === null || typeof benchmark.exchange === 'string')
  )
}

export function weightToBps(weight: number): number {
  if (!Number.isFinite(weight) || weight <= 0) return 0
  return Math.round(weight * 100)
}

export function sumWeightBps(weights: number[]): number {
  return weights.reduce((sum, weight) => sum + weightToBps(weight), 0)
}

export function equalSplitWeights(count: number): number[] {
  if (!Number.isInteger(count) || count <= 0) return []
  const base = Math.floor(10_000 / count)
  const remainder = 10_000 - base * count
  return Array.from(
    { length: count },
    (_, index) => (base + (index < remainder ? 1 : 0)) / 100,
  )
}

export function formatBenchmarkComposition(
  components: Pick<CustomBenchmarkComponent, 'symbol' | 'weight'>[],
  locale?: string,
): string {
  const formatter = new Intl.NumberFormat(locale, {
    style: 'percent',
    maximumFractionDigits: 2,
  })
  return components
    .map((component) => {
      const numeric = Number(component.weight)
      const label = formatter.format(Number.isFinite(numeric) ? numeric / 100 : 0)
      return `${label} ${component.symbol}`
    })
    .join(' · ')
}

export function readBenchmarkSelections(workspaceId: string): BenchmarkMatch[] {
  if (!workspaceId) return []
  try {
    const raw = localStorage.getItem(benchmarkStorageKey(workspaceId))
    if (!raw) return []
    const parsed = JSON.parse(raw) as unknown
    // Migrate the original one-object format without changing the storage key.
    const values = Array.isArray(parsed) ? parsed : [parsed]
    const selections: BenchmarkMatch[] = []
    const seen = new Set<string>()
    for (const value of values) {
      if (!isBenchmarkMatch(value)) continue
      const key = `${value.provider}:${value.symbol}`
      if (seen.has(key)) continue
      seen.add(key)
      selections.push(value)
      if (selections.length === MAX_PERFORMANCE_BENCHMARKS) break
    }
    return selections
  } catch {
    return []
  }
}

export function writeBenchmarkSelections(
  workspaceId: string,
  benchmarks: BenchmarkMatch[],
): void {
  if (!workspaceId) return
  const key = benchmarkStorageKey(workspaceId)
  if (benchmarks.length) {
    localStorage.setItem(
      key,
      JSON.stringify(benchmarks.slice(0, MAX_PERFORMANCE_BENCHMARKS)),
    )
  }
  else localStorage.removeItem(key)
}

// Compatibility helpers for callers/tests written for the original feature.
export function readBenchmarkSelection(workspaceId: string): BenchmarkMatch | null {
  return readBenchmarkSelections(workspaceId)[0] ?? null
}

export function writeBenchmarkSelection(
  workspaceId: string,
  benchmark: BenchmarkMatch | null,
): void {
  writeBenchmarkSelections(workspaceId, benchmark ? [benchmark] : [])
}

const SELECTION_PREFIX = 'securo.performanceSelection.'
const PERIODS: PortfolioPerformancePeriod[] = ['3m', '6m', 'ytd', '1y', '3y', '5y']

/** What the performance chart is showing; restored when the tab reopens. */
export interface PerformanceSelection {
  scope: 'all' | 'custom'
  walletIds: string[]
  assetIds: string[]
  period: PortfolioPerformancePeriod
}

/** A named set of wallets and holdings, saved to the user's preferences. */
export interface PerformanceView {
  id: string
  name: string
  walletIds: string[]
  assetIds: string[]
}

function stringList(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((item): item is string => typeof item === 'string') : []
}

export function readLastSelection(workspaceId: string): PerformanceSelection | null {
  if (!workspaceId) return null
  try {
    const raw = localStorage.getItem(SELECTION_PREFIX + workspaceId)
    if (!raw) return null
    const parsed = JSON.parse(raw) as Partial<PerformanceSelection>
    return {
      scope: parsed.scope === 'custom' ? 'custom' : 'all',
      walletIds: stringList(parsed.walletIds),
      assetIds: stringList(parsed.assetIds),
      period: PERIODS.includes(parsed.period as PortfolioPerformancePeriod)
        ? (parsed.period as PortfolioPerformancePeriod)
        : '1y',
    }
  } catch {
    return null
  }
}

export function writeLastSelection(workspaceId: string, selection: PerformanceSelection): void {
  if (!workspaceId) return
  try {
    localStorage.setItem(SELECTION_PREFIX + workspaceId, JSON.stringify(selection))
  } catch {
    // Storage unavailable (private mode): the selection just isn't remembered.
  }
}

export function readSavedViews(
  preferences: UserPreferences | null | undefined,
  workspaceId: string,
): PerformanceView[] {
  const views: unknown = preferences?.performance_views?.[workspaceId]
  if (!Array.isArray(views)) return []
  return views.flatMap((value: unknown) => {
    if (!value || typeof value !== 'object') return []
    const view = value as Record<string, unknown>
    if (typeof view.id !== 'string' || typeof view.name !== 'string') return []
    return [
      {
        id: view.id,
        name: view.name,
        walletIds: stringList(view.wallet_ids),
        assetIds: stringList(view.asset_ids),
      },
    ]
  })
}

/**
 * A random id for a new saved view. `crypto.randomUUID` only exists in
 * secure contexts, and self-hosted installs are often opened over plain
 * http on a LAN address; `getRandomValues` works on both.
 */
export function newViewId(): string {
  if (typeof crypto.randomUUID === 'function') return crypto.randomUUID()
  const bytes = crypto.getRandomValues(new Uint8Array(16))
  bytes[6] = (bytes[6] & 0x0f) | 0x40
  bytes[8] = (bytes[8] & 0x3f) | 0x80
  const hex = Array.from(bytes, (byte) => byte.toString(16).padStart(2, '0')).join('')
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`
}

/** Preferences with this workspace's saved views replaced, others untouched. */
export function withSavedViews(
  preferences: UserPreferences | null | undefined,
  workspaceId: string,
  views: PerformanceView[],
): UserPreferences {
  return {
    ...(preferences ?? {}),
    performance_views: {
      ...(preferences?.performance_views ?? {}),
      [workspaceId]: views.map((view) => ({
        id: view.id,
        name: view.name,
        wallet_ids: view.walletIds,
        asset_ids: view.assetIds,
      })),
    },
  }
}

export function isSameSelection(
  view: Pick<PerformanceView, 'walletIds' | 'assetIds'>,
  walletIds: string[],
  assetIds: string[],
): boolean {
  const same = (a: string[], b: string[]) =>
    a.length === b.length && [...a].sort().every((id, index) => id === [...b].sort()[index])
  return same(view.walletIds, walletIds) && same(view.assetIds, assetIds)
}

/**
 * Return between two points of a cumulative return series, in percent.
 * Cumulative returns compound, so the change from A to B is the ratio of
 * their growth factors, not the difference of the percentages.
 */
export function periodReturn(startPercent: number, endPercent: number): number | null {
  const startGrowth = 1 + startPercent / 100
  if (!(startGrowth > 0)) return null
  return ((1 + endPercent / 100) / startGrowth - 1) * 100
}

const DAY_MS = 86_400_000
/** Above this span, month labels alone are distinct; below it the day shows too. */
export const SHORT_SPAN_DAYS = 186

/**
 * A `YYYY-MM-DD` date as the timestamp of its UTC midnight, for the chart's
 * time axis. UTC keeps the day intact in every time zone; format the
 * timestamp back with `timeZone: 'UTC'`.
 */
export function dateToTimestamp(date: string): number {
  const [year, month, day] = date.split('-').map(Number)
  return Date.UTC(year, month - 1, day)
}

export function timestampToDate(timestamp: number): string {
  return new Date(timestamp).toISOString().slice(0, 10)
}

export function isShortSpan(start: number, end: number): boolean {
  return end - start <= SHORT_SPAN_DAYS * DAY_MS
}

/**
 * Ticks for a time axis from `start` to `end` (UTC-midnight timestamps). Over
 * a long span, one per month, on the 1st. Over a short one, days spaced
 * evenly from the start, or the 1st of each month once that is too many.
 */
export function timeAxisTicks(start: number, end: number, maxTicks = 8): number[] {
  const firstsOfMonth = () => {
    const first = new Date(start)
    const year = first.getUTCFullYear()
    // Date.UTC rolls month 12 over into January of the next year.
    let month = first.getUTCMonth() + (first.getUTCDate() === 1 ? 0 : 1)
    const ticks: number[] = []
    for (let tick = Date.UTC(year, month, 1); tick <= end; tick = Date.UTC(year, ++month, 1)) {
      ticks.push(tick)
    }
    return ticks
  }
  if (!isShortSpan(start, end)) return firstsOfMonth()
  const days = Math.round((end - start) / DAY_MS)
  const step = [1, 2, 7, 14].find((candidate) => Math.floor(days / candidate) + 1 <= maxTicks)
  if (step === undefined) return firstsOfMonth()
  const ticks: number[] = []
  for (let day = 0; day <= days; day += step) ticks.push(start + day * DAY_MS)
  return ticks
}
