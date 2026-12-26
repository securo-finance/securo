/**
 * A card's bill countdown with the real English strings: one day is singular.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { billNotice } from '@/lib/card-bill-status'
import { i18n } from '@/test/utils'

const t = i18n.getFixedT('en')

beforeEach(() => {
  vi.useFakeTimers()
  vi.setSystemTime(new Date('2026-06-09T12:00:00'))
})

afterEach(() => {
  vi.useRealTimers()
})

describe('card bill countdown', () => {
  it('says "day" for one day and "days" for more', () => {
    expect(billNotice(t, null, '2026-06-10')?.text).toBe('Due in 1 day')
    expect(billNotice(t, null, '2026-06-12')?.text).toBe('Due in 3 days')
  })

  it('says "day" for one day overdue', () => {
    expect(t('accounts.overdueDays', { count: 1 })).toBe('Overdue by 1 day')
    expect(t('accounts.overdueDays', { count: 12 })).toBe('Overdue by 12 days')
  })
})
