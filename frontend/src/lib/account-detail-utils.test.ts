import { format } from 'date-fns'
import { describe, expect, it } from 'vitest'

import {
  applyTransactionToBalance,
  cyclesAfterNewestBill,
  monthsWithoutBill,
  excludeMaterializedProjections,
  mergeRunningBalances,
  runningBalanceChartFrom,
} from './account-detail-utils'

describe('applyTransactionToBalance', () => {
  it('does not change the balance for ignored transactions', () => {
    expect(applyTransactionToBalance(100, {
      amount: 30,
      amount_primary: null,
      currency: 'BRL',
      is_ignored: true,
      source: 'manual',
      type: 'debit',
    }, false, 'BRL')).toBe(100)
  })

  it('uses the selected currency amount for active transactions', () => {
    const transaction = {
      amount: 10,
      amount_primary: 50,
      currency: 'USD',
      is_ignored: false,
      source: 'manual',
      type: 'credit' as const,
    }

    expect(applyTransactionToBalance(100, transaction, false, 'USD')).toBe(110)
    expect(applyTransactionToBalance(100, transaction, true, 'BRL')).toBe(150)
  })

  it('does not treat a missing cross-currency conversion as 1:1', () => {
    const transaction = {
      amount: 13037.13,
      amount_primary: null,
      currency: 'USD',
      is_ignored: false,
      source: 'manual',
      type: 'credit' as const,
    }

    expect(applyTransactionToBalance(8925.76, transaction, true, 'BRL')).toBe(8925.76)
  })

  it('applies an opening balance row when it is inside the visible period', () => {
    expect(applyTransactionToBalance(100, {
      amount: 500,
      amount_primary: null,
      currency: 'BRL',
      is_ignored: false,
      source: 'opening_balance',
      type: 'credit',
    }, false, 'BRL')).toBe(600)
  })
})

describe('excludeMaterializedProjections', () => {
  it('removes only the occurrence already linked and materialized on that date', () => {
    const projections = [
      { recurring_id: 'rec-1', date: '2026-08-25' },
      { recurring_id: 'rec-1', date: '2026-09-25' },
      { recurring_id: 'rec-2', date: '2026-08-25' },
    ]

    const result = excludeMaterializedProjections(projections, [
      { recurring_transaction_id: 'rec-1', date: '2026-08-25' },
      { recurring_transaction_id: null, date: '2026-09-25' },
    ])

    expect(result).toEqual([projections[1], projections[2]])
  })
})

describe('mergeRunningBalances', () => {
  // Real rows as the API sends them: newest first, each with the balance
  // right after it.
  const row = (id: string, date: string, balance: number, balancePrimary: number | null = null) => ({
    id, date, running_balance: balance, running_balance_primary: balancePrimary,
  })
  const projection = (id: string, date: string, amount: number, type: 'debit' | 'credit' = 'debit') => ({
    id, date, amount, amount_primary: null, currency: 'BRL', is_ignored: false, source: 'projected', type,
  })
  const options = { openingBalance: 1000, hasMore: false, usePrimary: false, displayCurrency: 'BRL' }
  const balances = (merged: { id: string; runningBalance: number }[]) =>
    merged.map(({ id, runningBalance }) => [id, runningBalance])

  it('places a projection after the real rows of its date and adds it to later rows', () => {
    const rows = [row('c', '2026-09-20', 700), row('b', '2026-09-10', 900), row('a', '2026-09-10', 950)]

    const merged = mergeRunningBalances(rows, [projection('p', '2026-09-10', 100)], options)

    expect(balances(merged)).toEqual([
      ['c', 600],
      ['p', 800],
      ['b', 900],
      ['a', 950],
    ])
  })

  it('stacks projections dated after the newest row on top of it', () => {
    const rows = [row('a', '2026-09-05', 500)]

    const merged = mergeRunningBalances(rows, [
      projection('p2', '2026-09-28', 50),
      projection('p1', '2026-09-15', 200, 'credit'),
    ], options)

    expect(balances(merged)).toEqual([
      ['p2', 650],
      ['p1', 700],
      ['a', 500],
    ])
  })

  it('starts a projection dated before every row from the opening balance', () => {
    const rows = [row('a', '2026-09-10', 1200)]

    const merged = mergeRunningBalances(rows, [projection('p', '2026-09-02', 100)], options)

    expect(balances(merged)).toEqual([
      ['a', 1100],
      ['p', 900],
    ])
  })

  it('leaves out a projection whose starting row is on a page not loaded yet', () => {
    const rows = [row('b', '2026-09-20', 700), row('a', '2026-09-15', 800)]
    const projections = [projection('p', '2026-09-05', 100)]

    const merged = mergeRunningBalances(rows, projections, { ...options, hasMore: true })

    // The newer rows still count it: it sorts before them either way.
    expect(balances(merged)).toEqual([
      ['b', 600],
      ['a', 700],
    ])

    const older = [...rows, row('z', '2026-09-01', 950)]
    expect(balances(mergeRunningBalances(older, projections, { ...options, hasMore: true }))).toEqual([
      ['b', 600],
      ['a', 700],
      ['p', 850],
      ['z', 950],
    ])
  })

  it('shows projections from the opening balance when the range has no rows', () => {
    const merged = mergeRunningBalances([], [projection('p', '2026-09-10', 100)], options)

    expect(balances(merged)).toEqual([['p', 900]])
    expect(mergeRunningBalances([], [], options)).toEqual([])
  })

  it('reads the primary-currency balance only when the primary currency is shown', () => {
    const rows = [row('a', '2026-09-10', 100, 520)]

    expect(balances(mergeRunningBalances(rows, [], options))).toEqual([['a', 100]])
    expect(balances(mergeRunningBalances(rows, [], { ...options, usePrimary: true }))).toEqual([['a', 520]])
    // An account in the primary currency has no separate primary balance.
    const domestic = [row('a', '2026-09-10', 100)]
    expect(balances(mergeRunningBalances(domestic, [], { ...options, usePrimary: true }))).toEqual([['a', 100]])
  })
})

describe('runningBalanceChartFrom', () => {
  it('keeps a range the endpoint accepts', () => {
    expect(runningBalanceChartFrom('2025-08-01', '2026-10-31')).toBe('2025-08-01')
  })

  it('charts the latest ten years of a longer range', () => {
    expect(runningBalanceChartFrom('2000-01-01', '2026-10-31')).toBe('2016-10-31')
  })

  it('stays inside the cap when the range ends on Feb 29', () => {
    expect(runningBalanceChartFrom('2000-01-01', '2024-02-29')).toBe('2014-03-01')
  })
})

describe('monthsWithoutBill', () => {
  it('lists each month between two bills that has no bill', () => {
    expect(monthsWithoutBill('2026-04-10', '2026-07-08')).toEqual(['2026-05-01', '2026-06-01'])
  })

  it('lists nothing for bills in consecutive months or the same month', () => {
    expect(monthsWithoutBill('2026-04-10', '2026-05-02')).toEqual([])
    expect(monthsWithoutBill('2026-04-01', '2026-04-29')).toEqual([])
  })

  it('crosses the year', () => {
    expect(monthsWithoutBill('2026-11-10', '2027-01-10')).toEqual(['2026-12-01'])
  })

  it('keeps a due date moved into the next month in its own month', () => {
    // Due on the 31st: 31/10/2026 is a Saturday and 02/11 a holiday, so the
    // October bill is due on 03/11. October has a bill, nothing is missing.
    expect(monthsWithoutBill('2026-09-30', '2026-11-03')).toEqual([])
    expect(monthsWithoutBill('2026-11-03', '2026-11-30')).toEqual([])
  })

  it('still finds a missing month next to a moved due date', () => {
    expect(monthsWithoutBill('2026-08-31', '2026-11-03')).toEqual(['2026-09-01'])
  })

  it('never labels a placeholder with the month of the bill after it', () => {
    // The October bill was moved to 03/11, so its bar reads Nov 2026. Only
    // December sits between it and the January bill.
    expect(monthsWithoutBill('2026-11-03', '2027-01-29')).toEqual(['2026-12-01'])
    expect(monthsWithoutBill('2026-02-02', '2026-03-31')).toEqual([])
  })

  it('lists nothing when the bank moved the due day into the next month', () => {
    // Due day changed at the bank from the 5th to the 21st: April then May.
    expect(monthsWithoutBill('2026-04-05', '2026-05-21')).toEqual([])
  })
})

describe('cyclesAfterNewestBill', () => {
  // Close day 3: cycles run from the 3rd to the 2nd of the next month.
  const cycleOf = (ref: Date) => {
    const y = ref.getFullYear()
    const m = ref.getDate() >= 3 ? ref.getMonth() : ref.getMonth() - 1
    return {
      start: format(new Date(y, m, 3), 'yyyy-MM-dd'),
      end: format(new Date(y, m + 1, 2), 'yyyy-MM-dd'),
    }
  }

  it('adds the closed cycle whose bill is not published yet', () => {
    // The newest bill closed on Nov 3, ending the Oct 3 to Nov 2 cycle. On
    // Dec 5 the Nov 3 to Dec 2 cycle has closed but has no bill yet.
    expect(cyclesAfterNewestBill('2026-11-03', new Date(2026, 11, 5), cycleOf)).toEqual([
      { start: '2026-11-03', end: '2026-12-02' },
      { start: '2026-12-03', end: '2027-01-02' },
    ])
  })

  it('adds only the open cycle when the newest bill covers the closed one', () => {
    expect(cyclesAfterNewestBill('2026-12-03', new Date(2026, 11, 5), cycleOf)).toEqual([
      { start: '2026-12-03', end: '2027-01-02' },
    ])
  })

  it('adds every closed cycle since the newest bill', () => {
    expect(cyclesAfterNewestBill('2026-10-03', new Date(2026, 11, 5), cycleOf)).toEqual([
      { start: '2026-10-03', end: '2026-11-02' },
      { start: '2026-11-03', end: '2026-12-02' },
      { start: '2026-12-03', end: '2027-01-02' },
    ])
  })
})
