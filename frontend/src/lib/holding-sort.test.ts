import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import {
  HOLDING_SORT_STORAGE_KEY,
  holdingTitle,
  loadHoldingSort,
  nextHoldingSort,
  saveHoldingSort,
  sortHoldings,
  type HoldingSort,
} from '@/lib/holding-sort'
import type { Asset } from '@/types'

function row(id: string, over: Partial<Asset> = {}): Asset {
  return {
    id, name: id, ticker: null, currency: 'USD', units: null, average_price: null, last_price: null,
    current_value: null, current_value_primary: null, gain_loss: null, total_invested: null,
    purchase_price: null, sell_price: null, sell_date: null, realized_gain: null, value_count: 1,
    is_sold: false, is_archived: false,
    ...over,
  } as Asset
}

const context = { currency: 'USD', totalPrimary: 1000 }
const ids = (rows: Asset[]) => rows.map((r) => r.id)
const run = (rows: Asset[], sort: HoldingSort) => ids(sortHoldings(rows, sort, context, 'en-US'))

describe('nextHoldingSort', () => {
  it('cycles numbers descending, ascending, unsorted', () => {
    const first = nextHoldingSort(null, 'balance')
    expect(first).toEqual({ key: 'balance', direction: 'desc' })
    const second = nextHoldingSort(first, 'balance')
    expect(second).toEqual({ key: 'balance', direction: 'asc' })
    expect(nextHoldingSort(second, 'balance')).toBeNull()
  })

  it('cycles the asset column ascending, descending, unsorted', () => {
    const first = nextHoldingSort(null, 'asset')
    expect(first).toEqual({ key: 'asset', direction: 'asc' })
    const second = nextHoldingSort(first, 'asset')
    expect(second).toEqual({ key: 'asset', direction: 'desc' })
    expect(nextHoldingSort(second, 'asset')).toBeNull()
  })

  it('drops the previous sort when another column is clicked', () => {
    expect(nextHoldingSort({ key: 'balance', direction: 'asc' }, 'asset'))
      .toEqual({ key: 'asset', direction: 'asc' })
  })
})

describe('sortHoldings', () => {
  it('leaves the manual order alone when unsorted', () => {
    const rows = [row('b'), row('a')]
    expect(sortHoldings(rows, null, context, 'en-US')).toBe(rows)
  })

  it('sorts the asset column by ticker, otherwise name, ignoring case', () => {
    const rows = [row('1', { name: 'zeta' }), row('2', { name: 'Zed', ticker: 'AAA' }), row('3', { name: 'beta' })]
    expect(run(rows, { key: 'asset', direction: 'asc' })).toEqual(['2', '3', '1'])
    expect(run(rows, { key: 'asset', direction: 'desc' })).toEqual(['1', '3', '2'])
  })

  it('titles a Tesouro Direto code by its name', () => {
    expect(holdingTitle({ ticker: 'TD:123', name: 'Tesouro IPCA', type: 'bond', isin: null })).toBe('Tesouro IPCA')
  })

  it('sorts a fund by the name the row shows, not its ticker', () => {
    const rows = [
      row('fund', { type: 'fund', name: 'Amundi World', ticker: 'ZZZ' }),
      row('stock', { type: 'stock', name: 'Apple', ticker: 'BBB' }),
    ]
    expect(run(rows, { key: 'asset', direction: 'asc' })).toEqual(['fund', 'stock'])
  })

  it('sorts quantity numerically', () => {
    const rows = [row('a', { units: 9 }), row('b', { units: 10 }), row('c', { units: 2 })]
    expect(run(rows, { key: 'quantity', direction: 'desc' })).toEqual(['b', 'a', 'c'])
    expect(run(rows, { key: 'quantity', direction: 'asc' })).toEqual(['c', 'a', 'b'])
  })

  it('sorts the balance by the value in the primary currency', () => {
    const rows = [
      row('usd', { current_value: 500, current_value_primary: null }),
      row('eur', { currency: 'EUR', current_value: 400, current_value_primary: 700 }),
      row('small', { current_value: 50 }),
    ]
    expect(run(rows, { key: 'balance', direction: 'desc' })).toEqual(['eur', 'usd', 'small'])
  })

  it('keeps rows with no value at the bottom in both directions', () => {
    const rows = [row('none'), row('low', { units: 1 }), row('high', { units: 5 }), row('also-none')]
    expect(run(rows, { key: 'quantity', direction: 'desc' })).toEqual(['high', 'low', 'none', 'also-none'])
    expect(run(rows, { key: 'quantity', direction: 'asc' })).toEqual(['low', 'high', 'none', 'also-none'])
  })

  it('leaves a foreign holding with no exchange rate at the bottom of the balance', () => {
    const rows = [row('eur', { currency: 'EUR', current_value: 9999 }), row('usd', { current_value: 1 })]
    expect(run(rows, { key: 'balance', direction: 'desc' })).toEqual(['usd', 'eur'])
  })

  it('sorts the return by percentage, not by amount', () => {
    const rows = [
      row('big', { gain_loss: 100, total_invested: 10000 }),
      row('small', { gain_loss: 10, total_invested: 20 }),
      row('loss', { gain_loss: -5, total_invested: 100 }),
    ]
    expect(run(rows, { key: 'return', direction: 'desc' })).toEqual(['small', 'big', 'loss'])
  })

  it('sorts the share of the portfolio and leaves out sold and archived rows', () => {
    const rows = [
      row('archived', { current_value: 900, is_archived: true }),
      row('small', { current_value: 100 }),
      row('big', { current_value: 400 }),
    ]
    expect(run(rows, { key: 'portfolioPct', direction: 'desc' })).toEqual(['big', 'small', 'archived'])
  })

  it('groups money columns by currency, the primary one first, then orders the amounts', () => {
    const rows = [
      row('sek', { currency: 'SEK', average_price: 900 }),
      row('eur-low', { currency: 'EUR', average_price: 5 }),
      row('usd-low', { average_price: 10 }),
      row('eur-high', { currency: 'EUR', average_price: 50 }),
      row('usd-high', { average_price: 20 }),
    ]
    expect(run(rows, { key: 'avgPrice', direction: 'desc' }))
      .toEqual(['usd-high', 'usd-low', 'eur-high', 'eur-low', 'sek'])
    expect(run(rows, { key: 'avgPrice', direction: 'asc' }))
      .toEqual(['usd-low', 'usd-high', 'eur-low', 'eur-high', 'sek'])
  })

  it('sorts the sold columns', () => {
    const rows = [
      row('b', { sell_date: '2025-02-01', sold_cost: 10, sale_proceeds: 30, is_sold: true }),
      row('a', { sell_date: '2025-06-01', sold_cost: 20, sale_proceeds: 25, is_sold: true }),
      row('c', { is_sold: true }),
    ]
    expect(run(rows, { key: 'dates', direction: 'desc' })).toEqual(['a', 'b', 'c'])
    expect(run(rows, { key: 'invested', direction: 'asc' })).toEqual(['b', 'a', 'c'])
    expect(run(rows, { key: 'proceeds', direction: 'desc' })).toEqual(['b', 'a', 'c'])
  })

  it('keeps ties in the manual order', () => {
    const rows = [row('a', { units: 1 }), row('b', { units: 2 }), row('c', { units: 1 }), row('d', { units: 2 })]
    expect(run(rows, { key: 'quantity', direction: 'desc' })).toEqual(['b', 'd', 'a', 'c'])
    expect(run(rows, { key: 'quantity', direction: 'asc' })).toEqual(['a', 'c', 'b', 'd'])
  })
})

describe('the remembered sort', () => {
  const store = new Map<string, string>()
  const localStorage = {
    getItem: (key: string) => store.get(key) ?? null,
    setItem: (key: string, value: string) => { store.set(key, value) },
    removeItem: (key: string) => { store.delete(key) },
  }

  beforeEach(() => {
    store.clear()
    vi.stubGlobal('localStorage', localStorage)
  })

  afterEach(() => {
    vi.unstubAllGlobals()
  })
  it('round-trips each table on its own', () => {
    saveHoldingSort('holding', { key: 'balance', direction: 'asc' })
    saveHoldingSort('sold', { key: 'dates', direction: 'desc' })
    expect(loadHoldingSort('holding')).toEqual({ key: 'balance', direction: 'asc' })
    expect(loadHoldingSort('sold')).toEqual({ key: 'dates', direction: 'desc' })
  })

  it('forgets the sort when it goes back to the manual order', () => {
    saveHoldingSort('holding', { key: 'balance', direction: 'asc' })
    saveHoldingSort('holding', null)
    expect(localStorage.getItem(HOLDING_SORT_STORAGE_KEY.holding)).toBeNull()
    expect(loadHoldingSort('holding')).toBeNull()
  })

  it('ignores a column the table does not have, and junk', () => {
    localStorage.setItem(HOLDING_SORT_STORAGE_KEY.holding, JSON.stringify({ key: 'dates', direction: 'asc' }))
    expect(loadHoldingSort('holding')).toBeNull()
    localStorage.setItem(HOLDING_SORT_STORAGE_KEY.sold, '{nope')
    expect(loadHoldingSort('sold')).toBeNull()
    localStorage.setItem(HOLDING_SORT_STORAGE_KEY.sold, JSON.stringify({ key: 'result', direction: 'up' }))
    expect(loadHoldingSort('sold')).toBeNull()
  })

  it('does not throw when storage is unavailable', () => {
    vi.stubGlobal('localStorage', {
      getItem: () => { throw new Error('denied') },
      setItem: () => { throw new Error('denied') },
      removeItem: () => { throw new Error('denied') },
    })
    expect(loadHoldingSort('holding')).toBeNull()
    expect(() => saveHoldingSort('holding', { key: 'asset', direction: 'asc' })).not.toThrow()
    expect(() => saveHoldingSort('holding', null)).not.toThrow()
  })
})
