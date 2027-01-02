import { describe, expect, it } from 'vitest'

import { parseAmountInput } from './format'
import { addMonths, displayDue, installmentsPayload, installmentsTotal, splitEvenly } from './installment-utils'

describe('addMonths', () => {
  it('steps by calendar months and clamps in shorter ones', () => {
    expect(addMonths('2026-01-31', 1)).toBe('2026-02-28')
    expect(addMonths('2026-01-31', 2)).toBe('2026-03-31')
    expect(addMonths('2026-11-15', 2)).toBe('2027-01-15')
    expect(addMonths('2026-03-05', 0)).toBe('2026-03-05')
  })
})

describe('splitEvenly', () => {
  it('divides to the cent and puts the remainder on the last installment', () => {
    const rows = splitEvenly(100, 3, '2026-10-01')
    expect(rows.map((r) => r.amount)).toEqual(['33.33', '33.33', '33.34'])
    expect(rows.map((r) => r.due_date)).toEqual(['2026-10-01', '2026-11-01', '2026-12-01'])
    expect(installmentsTotal(rows)).toBeCloseTo(100, 2)
  })

  it('writes the amounts in the notation the form reads them in', () => {
    const ptBR = (value: string) => parseAmountInput(value, 'pt-BR')
    const rows = splitEvenly(3000, 2, '2026-10-01', 'pt-BR')
    expect(rows.map((r) => r.amount)).toEqual(['1500,00', '1500,00'])
    expect(installmentsTotal(rows, ptBR)).toBe(3000)
  })

  it('never makes fewer than two', () => {
    expect(splitEvenly(10, 1, '2026-10-01')).toHaveLength(2)
  })
})

describe('installmentsTotal', () => {
  it('ignores what is not a number yet', () => {
    expect(installmentsTotal([{ due_date: '2026-10-01', amount: '10' }, { due_date: '2026-11-01', amount: '' }])).toBe(10)
  })
})

describe('installmentsPayload', () => {
  const ptBR = (value: string) => parseAmountInput(value, 'pt-BR')

  it('sends the typed amounts as plain decimals to the cent', () => {
    expect(
      installmentsPayload(
        [{ due_date: '2026-10-01', amount: '1.000,50', label: null }, { due_date: '2026-11-01', amount: '12,505', label: 'B' }],
        ptBR,
      ),
    ).toEqual([
      { due_date: '2026-10-01', amount: '1000.50', label: null },
      { due_date: '2026-11-01', amount: '12.51', label: 'B' },
    ])
  })

  it('holds the schedule back while an amount cannot be read', () => {
    expect(installmentsPayload([{ due_date: '2026-10-01', amount: '12abc' }], ptBR)).toBeNull()
    expect(installmentsPayload([{ due_date: '2026-10-01', amount: '' }], ptBR)).toBeNull()
  })

  // The API refuses these with a 422 that names no field.
  it('holds the schedule back while a date is missing or an amount is not above zero', () => {
    const row = { due_date: '2026-10-01', amount: '10,00' }
    expect(installmentsPayload([row, { ...row, due_date: '' }], ptBR)).toBeNull()
    for (const amount of ['0,00', '0,004', '-5']) {
      expect(installmentsPayload([row, { ...row, amount }], ptBR)).toBeNull()
    }
  })
})

describe('displayDue', () => {
  it('prefers the next unpaid date while money is owed', () => {
    expect(displayDue({ due_date: '2026-12-01', next_due_date: '2026-10-01' })).toBe('2026-10-01')
    expect(displayDue({ due_date: '2026-12-01', next_due_date: null })).toBe('2026-12-01')
  })
})
