import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { TFunction } from 'i18next'

import type { BillSettlement } from '@/types'
import { billNotice, dueDateToPay } from './card-bill-status'

const t = ((key: string, options?: { count?: number }) =>
  options?.count == null ? key : `${key}:${options.count}`) as unknown as TFunction

function bill(overrides: Partial<BillSettlement> = {}): BillSettlement {
  return {
    due_date: '2026-05-10',
    total_amount: 280,
    currency: 'BRL',
    status: 'open',
    paid_amount: 0,
    pending_amount: 0,
    remaining_amount: 280,
    last_payment_date: null,
    ...overrides,
  }
}

const paid = bill({ status: 'paid', paid_amount: 280, remaining_amount: 0 })

beforeEach(() => {
  vi.useFakeTimers()
  vi.setSystemTime(new Date('2026-05-08T12:00:00'))
})
afterEach(() => vi.useRealTimers())

describe('billNotice', () => {
  it('says paid, with no due date', () => {
    expect(billNotice(t, paid, '2026-05-10')).toEqual({ text: 'accounts.billPaid', covered: true, days: null })
  })

  it('says processing only when the pending payment covers what is left', () => {
    expect(billNotice(t, bill({ pending_amount: 280 }), null)?.text).toBe('accounts.billProcessing')
    expect(
      billNotice(t, bill({ status: 'partial', paid_amount: 100, remaining_amount: 180, pending_amount: 180 }), null)?.text,
    ).toBe('accounts.billProcessing')
    expect(billNotice(t, bill({ pending_amount: 100 }), null)).toEqual({ text: 'accounts.dueIn:2', covered: false, days: 2 })
  })

  it('keeps an unpaid bill overdue, even when the card already counts to the next one', () => {
    vi.setSystemTime(new Date('2026-05-12T12:00:00'))
    expect(billNotice(t, bill(), '2026-06-10')).toEqual({ text: 'accounts.overdue', covered: false, days: -2 })
  })

  it('falls back to the due date when nothing is known about the bill', () => {
    expect(billNotice(t, null, '2026-05-08')?.text).toBe('accounts.dueToday')
    expect(billNotice(t, undefined, null)).toBeNull()
  })
})

describe('dueDateToPay', () => {
  it('is the bill due date until it is covered', () => {
    expect(dueDateToPay({ current_bill: bill(), next_due_date: '2026-06-10' })).toBe('2026-05-10')
    expect(dueDateToPay({ current_bill: null, next_due_date: '2026-05-10' })).toBe('2026-05-10')
  })

  it('skips the covered bill, also when the bank moved its date by some days', () => {
    expect(dueDateToPay({ current_bill: paid, next_due_date: '2026-05-10' })).toBeNull()
    expect(dueDateToPay({ current_bill: paid, next_due_date: '2026-05-12' })).toBeNull()
    expect(dueDateToPay({ current_bill: paid, next_due_date: '2026-06-10' })).toBe('2026-06-10')
  })
})
