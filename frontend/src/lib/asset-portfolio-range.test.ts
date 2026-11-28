import { describe, expect, it } from 'vitest'

import {
  filterPortfolioTrend,
  portfolioRangeWindow,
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

  it('computes ytd using January by default and financial year start when provided', () => {
    expect(portfolioRangeWindow('ytd', today)).toEqual({ from: '2026-01-01', to: today })
    expect(portfolioRangeWindow('ytd', '2026-03-15', 4)).toEqual({
      from: '2025-04-01',
      to: '2026-03-15',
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

  it('carries forward the latest value before the window onto window.from', () => {
    expect(
      filterPortfolioTrend(sample, { from: '2026-01-01', to: '2026-11-28' }),
    ).toEqual([
      { date: '2026-01-01', a: 150, _total: 150 },
      { date: '2026-02-01', a: 200, _total: 200 },
      { date: '2026-10-15', a: 250, _total: 250 },
    ])
  })

  it('does not duplicate window.from when a point already exists on that exact date', () => {
    expect(
      filterPortfolioTrend(sample, { from: '2026-02-01', to: '2026-11-28' }),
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

  it('returns empty when the entire window predates the portfolio history', () => {
    expect(
      filterPortfolioTrend(sample, { from: '2024-01-01', to: '2024-12-31' }),
    ).toEqual([])
  })
})
