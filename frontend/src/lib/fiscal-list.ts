import { currentMonth, monthRange, shiftMonth } from '@/lib/month-utils'

/** Periods as an accountant asks for them. */
export const PERIODS = ['any', 'month', 'lastMonth', 'year', 'custom'] as const
export type FiscalPeriod = (typeof PERIODS)[number]

const DAY = /^\d{4}-\d{2}-\d{2}$/
const asDay = (value: string | null) => (value && DAY.test(value) ? value : undefined)

/** First and last day of a period, both in. The dates are for a custom one. */
export function periodRange(
  period: FiscalPeriod,
  from: string | null = null,
  to: string | null = null,
  month = currentMonth(),
): { from?: string; to?: string } {
  if (period === 'month') return monthRange(month)
  if (period === 'lastMonth') return monthRange(shiftMonth(month, -1))
  if (period === 'year') return { from: `${month.slice(0, 4)}-01-01`, to: `${month.slice(0, 4)}-12-31` }
  if (period === 'custom') return { from: asDay(from), to: asDay(to) }
  return {}
}
