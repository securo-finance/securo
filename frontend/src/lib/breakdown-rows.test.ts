import { describe, expect, it } from 'vitest'

import { foldIntoSlots, rowsThatFit } from '@/lib/breakdown-rows'

describe('rowsThatFit', () => {
  it('counts the rows that fit, with the gaps between them', () => {
    // 5 rows of 40 with 4 gaps of 8: 232.
    expect(rowsThatFit(232, { rowHeight: 40, gap: 8 })).toBe(5)
    expect(rowsThatFit(231, { rowHeight: 40, gap: 8 })).toBe(4)
  })

  it('never shows fewer than the minimum', () => {
    expect(rowsThatFit(0, { rowHeight: 40, min: 3 })).toBe(3)
  })

  it('never shows more than the maximum', () => {
    expect(rowsThatFit(10_000, { rowHeight: 40, max: 10 })).toBe(10)
  })
})

describe('foldIntoSlots', () => {
  const rows = [{ total: 50 }, { total: 30 }, { total: 15 }, { total: 5 }]

  it('shows every row when they all fit, with nothing left over', () => {
    expect(foldIntoSlots(rows, 4)).toEqual({ shown: rows, rest: 0 })
    expect(foldIntoSlots(rows, 6)).toEqual({ shown: rows, rest: 0 })
  })

  it('keeps the last slot for the sum of the rows that do not fit', () => {
    expect(foldIntoSlots(rows, 3)).toEqual({ shown: rows.slice(0, 2), rest: 20 })
  })
})
