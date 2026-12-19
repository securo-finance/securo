import { beforeEach, describe, expect, it, vi } from 'vitest'
import {
  benchmarkStorageKey,
  dateToTimestamp,
  equalSplitWeights,
  formatBenchmarkComposition,
  isSameSelection,
  moneyWeightedReturn,
  newViewId,
  percentAxisFractionDigits,
  performanceWindowLimited,
  periodReturn,
  readBenchmarkSelection,
  readBenchmarkSelections,
  readLastSelection,
  readSavedViews,
  requestedPeriodStart,
  sumWeightBps,
  timeAxisTicks,
  timestampToDate,
  weightToBps,
  withSavedViews,
  writeBenchmarkSelection,
  writeBenchmarkSelections,
  writeLastSelection,
} from './portfolio-performance-utils'
import type { MoneyFlow } from '../types'

const values = new Map<string, string>()

beforeEach(() => {
  values.clear()
  vi.stubGlobal('localStorage', {
    getItem: (key: string) => values.get(key) ?? null,
    setItem: (key: string, value: string) => values.set(key, value),
    removeItem: (key: string) => values.delete(key),
  })
})

describe('portfolio benchmark persistence', () => {
  it('is scoped by workspace', () => {
    const benchmark = { symbol: '^TEST', name: 'Test', exchange: 'SNP', provider: 'yahoo' as const }
    writeBenchmarkSelection('workspace-a', benchmark)
    expect(readBenchmarkSelection('workspace-a')).toEqual(benchmark)
    expect(readBenchmarkSelection('workspace-b')).toBeNull()
    expect(benchmarkStorageKey('workspace-a')).toBe('securo.performanceBenchmark.workspace-a')
  })

  it('ignores invalid JSON and invalid provider data', () => {
    values.set(benchmarkStorageKey('workspace-a'), '{bad json')
    expect(readBenchmarkSelection('workspace-a')).toBeNull()
    values.set(
      benchmarkStorageKey('workspace-a'),
      JSON.stringify({ symbol: '^TEST', name: 'Test', exchange: null, provider: 'unknown' }),
    )
    expect(readBenchmarkSelection('workspace-a')).toBeNull()
  })

  it('clears the saved selection', () => {
    writeBenchmarkSelection('workspace-a', {
      symbol: 'B3:DI', name: 'DI', exchange: 'B3', provider: 'b3',
    })
    writeBenchmarkSelection('workspace-a', null)
    expect(readBenchmarkSelection('workspace-a')).toBeNull()
  })

  it('persists multiple unique benchmarks and reads the legacy object format', () => {
    const first = { symbol: '^TEST', name: 'Test', exchange: 'SNP', provider: 'yahoo' as const }
    const second = { symbol: 'B3:DI', name: 'DI', exchange: 'B3', provider: 'b3' as const }
    writeBenchmarkSelections('workspace-a', [first, second])
    expect(readBenchmarkSelections('workspace-a')).toEqual([first, second])

    values.set(benchmarkStorageKey('workspace-a'), JSON.stringify(first))
    expect(readBenchmarkSelections('workspace-a')).toEqual([first])
  })

  it('ignores invalid and duplicate entries in a saved list', () => {
    const benchmark = { symbol: '^TEST', name: 'Test', exchange: null, provider: 'yahoo' as const }
    values.set(
      benchmarkStorageKey('workspace-a'),
      JSON.stringify([benchmark, { ...benchmark }, { symbol: 1, provider: 'b3' }]),
    )
    expect(readBenchmarkSelections('workspace-a')).toEqual([benchmark])
  })

  it('persists custom benchmarks alongside provider benchmarks', () => {
    const custom = {
      symbol: '11111111-1111-1111-1111-111111111111',
      name: '80/20 Global',
      exchange: null,
      provider: 'custom' as const,
    }
    writeBenchmarkSelections('workspace-a', [custom])
    expect(readBenchmarkSelections('workspace-a')).toEqual([custom])
  })
})

describe('custom benchmark weight helpers', () => {
  it('converts and sums weights in integer basis points', () => {
    expect(weightToBps(80)).toBe(8000)
    expect(weightToBps(33.34)).toBe(3334)
    expect(weightToBps(0)).toBe(0)
    expect(weightToBps(-5)).toBe(0)
    expect(weightToBps(Number.NaN)).toBe(0)
    // Classic floating-point trap: 0.1 + 0.2 !== 0.3, yet bps is exact.
    expect(sumWeightBps([33.34, 33.33, 33.33])).toBe(10_000)
    expect(sumWeightBps([60.1, 39.9])).toBe(10_000)
  })

  it('splits 10000 bps evenly across components with remainder on first items', () => {
    expect(equalSplitWeights(2)).toEqual([50, 50])
    expect(equalSplitWeights(3)).toEqual([33.34, 33.33, 33.33])
    expect(equalSplitWeights(6)).toEqual([16.67, 16.67, 16.67, 16.67, 16.66, 16.66])
    for (const count of [2, 3, 4, 5, 6]) {
      expect(sumWeightBps(equalSplitWeights(count))).toBe(10_000)
    }
    expect(equalSplitWeights(0)).toEqual([])
  })

  it('formats component composition cleanly without unnecessary trailing zeros', () => {
    expect(
      formatBenchmarkComposition(
        [
          { symbol: 'IWDA.AS', weight: 80 },
          { symbol: 'AGGH.AS', weight: 20 },
        ],
        'en-US',
      ),
    ).toBe('80% IWDA.AS · 20% AGGH.AS')
    expect(
      formatBenchmarkComposition(
        [
          { symbol: 'IWDA.AS', weight: 33.34 },
          { symbol: 'AGGH.AS', weight: 33.33 },
          { symbol: 'EIMI.AS', weight: 33.33 },
        ],
        'en-US',
      ),
    ).toBe('33.34% IWDA.AS · 33.33% AGGH.AS · 33.33% EIMI.AS')
    expect(
      formatBenchmarkComposition(
        [
          { symbol: 'IWDA.AS', weight: 60.5 },
          { symbol: 'AGGH.AS', weight: 39.5 },
        ],
        'en-US',
      ),
    ).toBe('60.5% IWDA.AS · 39.5% AGGH.AS')
    expect(
      formatBenchmarkComposition(
        [
          { symbol: 'IWDA.AS', weight: 33.34 },
          { symbol: 'AGGH.AS', weight: 33.33 },
          { symbol: 'EIMI.AS', weight: 33.33 },
        ],
        'pt-BR',
      ),
    ).toBe('33,34% IWDA.AS · 33,33% AGGH.AS · 33,33% EIMI.AS')
  })
})

describe('performance selection memory', () => {
  it('restores the last selection per workspace', () => {
    writeLastSelection('ws-1', {
      scope: 'custom',
      walletIds: ['w1'],
      assetIds: ['a1'],
      period: '6m',
      method: 'mwr',
    })
    expect(readLastSelection('ws-1')).toEqual({
      scope: 'custom',
      walletIds: ['w1'],
      assetIds: ['a1'],
      period: '6m',
      method: 'mwr',
    })
    expect(readLastSelection('ws-2')).toBeNull()
  })

  it('restores the one-month period', () => {
    writeLastSelection('ws-1', {
      scope: 'all',
      walletIds: [],
      assetIds: [],
      period: '1m',
      method: 'twr',
    })
    expect(readLastSelection('ws-1')?.period).toBe('1m')
  })

  it('falls back to safe defaults for malformed stored data', () => {
    localStorage.setItem(
      'securo.performanceSelection.ws-1',
      JSON.stringify({ scope: 'weird', walletIds: [1, 'w1'], period: '9y' }),
    )
    expect(readLastSelection('ws-1')).toEqual({
      scope: 'all',
      walletIds: ['w1'],
      assetIds: [],
      period: '1y',
      method: 'twr',
    })
  })
})

describe('saved performance views', () => {
  const view = { id: 'v1', name: 'Retirement', walletIds: ['w1'], assetIds: ['a1'] }

  it('round-trips through preferences without touching other settings or workspaces', () => {
    const preferences = withSavedViews(
      {
        language: 'pt-BR',
        performance_views: {
          other: [{ id: 'x', name: 'Other', wallet_ids: [], asset_ids: ['z'] }],
        },
      },
      'ws-1',
      [view],
    )
    expect(preferences.language).toBe('pt-BR')
    expect(readSavedViews(preferences, 'ws-1')).toEqual([view])
    expect(readSavedViews(preferences, 'other')).toHaveLength(1)
  })

  it('creates view ids over plain http, where crypto.randomUUID is missing', () => {
    const { crypto } = globalThis
    vi.stubGlobal('crypto', { getRandomValues: crypto.getRandomValues.bind(crypto) })
    try {
      const ids = new Set([newViewId(), newViewId()])
      expect(ids.size).toBe(2)
      for (const id of ids) {
        expect(id).toMatch(/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/)
      }
    } finally {
      vi.stubGlobal('crypto', crypto)
    }
  })

  it('matches a selection regardless of order', () => {
    const multi = { walletIds: ['w1', 'w2'], assetIds: ['a1'] }
    expect(isSameSelection(multi, ['w2', 'w1'], ['a1'])).toBe(true)
    expect(isSameSelection(multi, ['w1'], ['a1'])).toBe(false)
  })
})

describe('periodReturn', () => {
  it('compounds rather than subtracts cumulative returns', () => {
    // Going from +10% to -1% cumulative is a -10% move, not -11 points.
    expect(periodReturn(10, -1)).toBeCloseTo(-10, 10)
    expect(periodReturn(0, 21)).toBeCloseTo(21, 10)
    expect(periodReturn(10, 21)).toBeCloseTo(10, 10)
  })

  it('has no defined return after a total loss', () => {
    expect(periodReturn(-100, 5)).toBeNull()
  })
})

describe('requestedPeriodStart', () => {
  it('counts months back from the end date, like the server', () => {
    expect(requestedPeriodStart('1m', '2026-12-01')).toBe('2026-11-01')
    expect(requestedPeriodStart('3m', '2026-12-01')).toBe('2026-09-01')
    expect(requestedPeriodStart('1y', '2026-09-29')).toBe('2025-09-29')
    expect(requestedPeriodStart('3y', '2026-12-01')).toBe('2023-12-01')
    expect(requestedPeriodStart('6m', '2026-03-15')).toBe('2025-09-15')
  })

  it('clamps to the last day of a shorter month', () => {
    expect(requestedPeriodStart('1m', '2026-03-31')).toBe('2026-02-28')
    expect(requestedPeriodStart('3m', '2026-05-31')).toBe('2026-02-28')
    expect(requestedPeriodStart('5y', '2029-02-28')).toBe('2024-02-28')
    expect(requestedPeriodStart('1y', '2025-02-28')).toBe('2024-02-28')
    expect(requestedPeriodStart('3m', '2024-05-31')).toBe('2024-02-29')
  })

  it('starts the year to date on January 1', () => {
    expect(requestedPeriodStart('ytd', '2026-12-01')).toBe('2026-01-01')
  })
})

describe('performanceWindowLimited', () => {
  it('never calls complete all-time history truncated', () => {
    expect(performanceWindowLimited('all', '2020-01-01', '0001-01-01')).toBe(false)
  })

  it('keeps fixed-period truncation checks', () => {
    expect(performanceWindowLimited('1y', '2026-02-01', '2025-12-01')).toBe(true)
    expect(performanceWindowLimited('1y', '2025-12-01', '2025-12-01')).toBe(false)
  })
})

describe('moneyWeightedReturn', () => {
  const day = (offset: number) => new Date(Date.UTC(2025, 0, 1 + offset)).toISOString().slice(0, 10)
  // Money put in (positive) or taken out (negative) per date, as legs.
  const legs = (...amounts: number[]): MoneyFlow[] =>
    amounts.map((amount) => (amount >= 0 ? [amount, 0] : [0, -amount]))

  it('is the plain change when no money moves', () => {
    expect(moneyWeightedReturn([day(0), day(365)], [1000, 1100], legs(0, 0), 0, 1)).toBeCloseTo(10, 6)
  })

  it('matches the server on a dip bought with new money', () => {
    // Same case as the backend: -100 - 100 g^-0.5 + 300 g^-1 = 0.
    const dates = [day(0), day(15), day(30)]
    const flows = legs(0, 100, 0)
    const expected = (36 / (1 + Math.sqrt(13)) ** 2 - 1) * 100
    expect(moneyWeightedReturn(dates, [100, 150, 300], flows, 0, 2)).toBeCloseTo(expected, 6)
    // A range that starts after the top-up is just that range's change.
    expect(moneyWeightedReturn(dates, [100, 150, 300], flows, 1, 2)).toBeCloseTo(100, 6)
  })

  it('ignores the days before the first buy and after selling everything', () => {
    const dates = [day(0), day(181), day(365), day(400)]
    expect(moneyWeightedReturn(dates, [0, 1000, 1100, 1100], legs(0, 1000, 0, 0), 0, 2)).toBeCloseTo(
      10,
      6,
    )
    // 1000 sold for 1100 after a year: +10%, and the idle days after it
    // leave that unchanged.
    const sold = legs(0, 0, -1100, 0)
    expect(moneyWeightedReturn(dates, [1000, 1100, 0, 0], sold, 0, 2)).toBeCloseTo(10, 6)
    expect(moneyWeightedReturn(dates, [1000, 1100, 0, 0], sold, 0, 3)).toBeCloseTo(10, 6)
  })

  it('keeps a same-day buy and sale apart', () => {
    // Bought for 1000 and sold for 990 on one day: 1% lost, not all of the
    // 10 it cost on net.
    const dates = [day(0), day(1), day(5)]
    expect(moneyWeightedReturn(dates, [0, 0, 0], [[0, 0], [1000, 990], [0, 0]], 0, 2)).toBeCloseTo(
      -1,
      6,
    )
  })

  it('picks the same of two rates as the server', () => {
    // 100 in, 230 out halfway, 132 back in at the end: +21% and +44% both
    // balance it; the server's solver lands on +21% from the same start.
    const dates = [day(0), day(10), day(20)]
    expect(moneyWeightedReturn(dates, [100, 0, 0], legs(0, -230, 132), 0, 2)).toBeCloseTo(21, 6)
  })

  it('finds a rate the ends of the search do not separate, like the server', () => {
    // 100 in, 240 out, 120 back in: -49.6% and +185% both balance it.
    const dates = [day(0), day(10), day(20)]
    const expected = (1 / (1 + Math.sqrt(1 / 6)) ** 2 - 1) * 100
    expect(moneyWeightedReturn(dates, [100, 0, 0], legs(0, -240, 120), 0, 2)).toBeCloseTo(
      expected,
      6,
    )
  })

  it('handles nothing invested, a total loss and money that was never put in', () => {
    const dates = [day(0), day(1), day(10)]
    expect(moneyWeightedReturn(dates, [0, 0, 0], legs(0, 0, 0), 0, 2)).toBe(0)
    expect(moneyWeightedReturn(dates, [0, 500, 0], legs(0, 500, 0), 0, 2)).toBe(-100)
    expect(moneyWeightedReturn(dates, [0, 0, 0], legs(0, -500, 0), 0, 2)).toBeNull()
  })
})

describe('performance time axis', () => {
  const day = (date: string) => dateToTimestamp(date)

  it('maps dates to UTC midnight and back without shifting a day', () => {
    expect(day('2026-03-10')).toBe(Date.UTC(2026, 2, 10))
    expect(timestampToDate(day('2026-03-10'))).toBe('2026-03-10')
    // Spacing is by elapsed time, not by position in the series.
    expect(day('2026-08-11') - day('2026-08-10')).toBe(86_400_000)
    expect(day('2026-06-10') - day('2026-03-10')).toBe(92 * 86_400_000)
  })

  it('puts one tick on the 1st of each month over a long span', () => {
    const ticks = timeAxisTicks(day('2026-01-10'), day('2026-11-25'))
    expect(ticks.map(timestampToDate)).toEqual(
      ['02', '03', '04', '05', '06', '07', '08', '09', '10', '11'].map((m) => `2026-${m}-01`),
    )
    expect(timeAxisTicks(day('2025-11-01'), day('2026-07-01')).map(timestampToDate)).toEqual([
      '2025-11-01', '2025-12-01', '2026-01-01', '2026-02-01', '2026-03-01',
      '2026-04-01', '2026-05-01', '2026-06-01', '2026-07-01',
    ])
  })

  it('spaces day ticks evenly over a short span', () => {
    expect(timeAxisTicks(day('2026-03-01'), day('2026-03-05')).map(timestampToDate)).toEqual([
      '2026-03-01', '2026-03-02', '2026-03-03', '2026-03-04', '2026-03-05',
    ])
    expect(timeAxisTicks(day('2026-03-01'), day('2026-03-31')).map(timestampToDate)).toEqual([
      '2026-03-01', '2026-03-08', '2026-03-15', '2026-03-22', '2026-03-29',
    ])
  })
})

describe('percentAxisFractionDigits', () => {
  // The chart's own formatter: percent points in, a percent label out.
  const labels = (values: (number | null)[], ticks: number[], locale = 'en-US') => {
    const format = new Intl.NumberFormat(locale, {
      style: 'percent',
      maximumFractionDigits: percentAxisFractionDigits(values),
    })
    return ticks.map((tick) => format.format(tick / 100))
  }

  it('gives distinct labels to a chart that moves 0.004%', () => {
    // The TWR and MWR returns the QA seed shows over a year (#689).
    for (const top of [0.00385, 0.003927]) {
      const ticks = [0, 0.001, 0.002, 0.003, 0.004]
      const shown = labels([0, 0.001, top, null], ticks)
      expect(new Set(shown).size).toBe(ticks.length)
      expect(shown).toEqual(['0%', '0.001%', '0.002%', '0.003%', '0.004%'])
    }
    expect(labels([0, 0.00385], [0, 0.002, 0.004], 'pt-BR')).toEqual(['0%', '0,002%', '0,004%'])
  })

  it('keeps quarter steps distinct below 1 point', () => {
    expect(labels([-0.1, 0.9], [-0.25, 0, 0.25, 0.5, 0.75, 1])).toEqual([
      '-0.25%', '0%', '0.25%', '0.5%', '0.75%', '1%',
    ])
  })

  it('keeps two digits on wide charts and when nothing moves', () => {
    expect(percentAxisFractionDigits([-12, 48.3])).toBe(2)
    expect(labels([0, 40], [0, 10, 20, 30, 40])).toEqual(['0%', '10%', '20%', '30%', '40%'])
    expect(percentAxisFractionDigits([0, 0, null])).toBe(2)
    expect(percentAxisFractionDigits([])).toBe(2)
  })
})
