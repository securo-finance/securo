import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import {
  filterPortfolioTrend,
  incomeStartDate,
  loadPortfolioRange,
  portfolioRangeWindow,
  savePortfolioRange,
} from './asset-portfolio-range'

describe('portfolioRangeWindow', () => {
  const today = '2026-11-28'

  it('returns null for all', () => {
    expect(portfolioRangeWindow('all', today)).toBeNull()
  })

  it('computes rolling month presets', () => {
    expect(portfolioRangeWindow('3m', today)).toEqual({ from: '2026-08-28', to: today })
    expect(portfolioRangeWindow('6m', today)).toEqual({ from: '2026-05-28', to: today })
    expect(portfolioRangeWindow('1y', today)).toEqual({ from: '2025-11-28', to: today })
    expect(portfolioRangeWindow('3y', today)).toEqual({ from: '2023-11-28', to: today })
    expect(portfolioRangeWindow('5y', today)).toEqual({ from: '2021-11-28', to: today })
  })

  it('clamps month-end dates including leap years', () => {
    expect(portfolioRangeWindow('3m', '2026-05-31')).toEqual({
      from: '2026-02-28',
      to: '2026-05-31',
    })
    expect(portfolioRangeWindow('3m', '2024-05-31')).toEqual({
      from: '2024-02-29',
      to: '2024-05-31',
    })
  })

  it('computes ytd using January by default and financial year start when provided', () => {
    expect(portfolioRangeWindow('ytd', today)).toEqual({ from: '2026-01-01', to: today })
    expect(portfolioRangeWindow('ytd', '2026-03-15', 4)).toEqual({
      from: '2025-04-01',
      to: '2026-03-15',
    })
    expect(portfolioRangeWindow('ytd', '2026-04-01', 4)).toEqual({
      from: '2026-04-01',
      to: '2026-04-01',
    })
    expect(portfolioRangeWindow('ytd', '2026-05-01', 4)).toEqual({
      from: '2026-04-01',
      to: '2026-05-01',
    })
  })
})

describe('filterPortfolioTrend', () => {
  const sample = [
    { date: '2025-01-01', a: 100, _total: 100 },
    { date: '2025-06-01', a: 150, _total: 150 },
    { date: '2026-02-01', a: 200, _total: 200 },
    { date: '2026-10-15', a: 250, _total: 250 },
  ]

  it('returns all rows when window is null', () => {
    expect(filterPortfolioTrend(sample, null)).toEqual(sample)
  })

  it('returns empty for an empty trend with a non-null window', () => {
    expect(filterPortfolioTrend([], { from: '2026-01-01', to: '2026-11-28' })).toEqual([])
  })

  it('carries forward the latest value before window.from and extends flat to window.to', () => {
    expect(
      filterPortfolioTrend(sample, { from: '2026-01-01', to: '2026-11-28' }),
    ).toEqual([
      { date: '2026-01-01', a: 150, _total: 150 },
      { date: '2026-02-01', a: 200, _total: 200 },
      { date: '2026-10-15', a: 250, _total: 250 },
      { date: '2026-11-28', a: 250, _total: 250 },
    ])
  })

  it('does not duplicate boundary dates when points already exist on window.from or window.to', () => {
    expect(
      filterPortfolioTrend(sample, { from: '2026-02-01', to: '2026-10-15' }),
    ).toEqual([
      { date: '2026-02-01', a: 200, _total: 200 },
      { date: '2026-10-15', a: 250, _total: 250 },
    ])
  })

  it('draws a flat line across the window when no updates occurred inside it', () => {
    expect(
      filterPortfolioTrend(sample, { from: '2026-11-01', to: '2026-11-28' }),
    ).toEqual([
      { date: '2026-11-01', a: 250, _total: 250 },
      { date: '2026-11-28', a: 250, _total: 250 },
    ])
  })

  it('keeps a single point on window.to without duplicating it', () => {
    expect(
      filterPortfolioTrend([{ date: '2026-11-28', a: 500, _total: 500 }], {
        from: '2026-08-28',
        to: '2026-11-28',
      }),
    ).toEqual([{ date: '2026-11-28', a: 500, _total: 500 }])
  })

  it('excludes rows after window.to and handles unsorted input', () => {
    const unsorted = [
      { date: '2026-12-05', a: 999, _total: 999 },
      { date: '2026-06-01', a: 220, _total: 220 },
      { date: '2025-12-01', a: 180, _total: 180 },
      { date: '2025-01-01', a: 100, _total: 100 },
      { date: '2026-02-01', a: 200, _total: 200 },
    ]
    expect(
      filterPortfolioTrend(unsorted, { from: '2026-01-01', to: '2026-11-28' }),
    ).toEqual([
      { date: '2026-01-01', a: 180, _total: 180 },
      { date: '2026-02-01', a: 200, _total: 200 },
      { date: '2026-06-01', a: 220, _total: 220 },
      { date: '2026-11-28', a: 220, _total: 220 },
    ])
  })

  it('returns empty when the entire window predates the portfolio history', () => {
    expect(
      filterPortfolioTrend(sample, { from: '2024-01-01', to: '2024-12-31' }),
    ).toEqual([])
  })
})

describe('loadPortfolioRange and savePortfolioRange', () => {
  const store = new Map<string, string>()

  beforeEach(() => {
    store.clear()
    vi.stubGlobal('localStorage', {
      getItem: (key: string) => store.get(key) ?? null,
      setItem: (key: string, value: string) => {
        store.set(key, value)
      },
      removeItem: (key: string) => {
        store.delete(key)
      },
      clear: () => store.clear(),
    })
  })

  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('defaults to all when nothing is stored', () => {
    expect(loadPortfolioRange()).toBe('all')
  })

  it('round-trips valid preset keys', () => {
    savePortfolioRange('ytd')
    expect(loadPortfolioRange()).toBe('ytd')
    savePortfolioRange('3y')
    expect(loadPortfolioRange()).toBe('3y')
  })

  it('falls back to all on unknown or corrupted stored values', () => {
    store.set('securo:assets:portfolioRange', 'invalid')
    expect(loadPortfolioRange()).toBe('all')
    store.set('securo:assets:portfolioRange', '{"key":"ytd"}')
    expect(loadPortfolioRange()).toBe('all')
  })

  it('degrades gracefully when localStorage throws', () => {
    vi.stubGlobal('localStorage', {
      getItem: () => {
        throw new Error('blocked')
      },
      setItem: () => {
        throw new Error('quota')
      },
    })
    expect(loadPortfolioRange()).toBe('all')
    expect(() => savePortfolioRange('6m')).not.toThrow()
  })
})

describe('incomeStartDate', () => {
  it('covers whole months, the current one included', () => {
    expect(incomeStartDate('3m', '2026-12-22')).toBe('2026-10-01')
    expect(incomeStartDate('1y', '2026-12-22')).toBe('2026-01-01')
    expect(incomeStartDate('1y', '2026-12-01')).toBe('2026-01-01')
    expect(incomeStartDate('3m', '2026-05-31')).toBe('2026-03-01')
  })

  it('starts the year to date on the first day of the financial year', () => {
    expect(incomeStartDate('ytd', '2026-12-22')).toBe('2026-01-01')
    expect(incomeStartDate('ytd', '2026-02-10', 4)).toBe('2025-04-01')
  })

  it('has no start for all of it', () => {
    expect(incomeStartDate('all', '2026-12-22')).toBeUndefined()
  })
})
