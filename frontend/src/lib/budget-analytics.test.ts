import { describe, expect, it } from 'vitest'
import { categoryTrend, headerAnalytics } from './budget-analytics'
import type { BudgetVsActual } from '@/types'

const row: BudgetVsActual = {
  category_id: 'food', category_name: 'Food', category_color: '#333', category_icon: 'x',
  group_id: null, group_name: null, budget_amount: 20, actual_amount: 15.75,
  projected_amount: 30, prev_month_amount: 0, projected_prev_month_amount: 0,
  percentage_used: 150, is_recurring: false, daily_actual: { 1: -1, 2: 17, 3: -0.25 },
}
const extra = { ...row, category_id: 'transport', budget_amount: 0, actual_amount: 4, daily_actual: { 2: 4 } }

describe('budget analytics', () => {
  it('nets refunds per category, separates unbudgeted costs and projects only the current month', () => {
    const result = headerAnalytics([{ month: '2024-02', rows: [row, extra] }], '2024-02-03')
    expect(result.daily_burnup).toHaveLength(29)
    expect(result.daily_burnup[0].cumulative_budgeted_actual).toBe(0)
    expect(result.daily_burnup[1].cumulative_budgeted_actual).toBe(16)
    expect(result.daily_burnup[2]).toMatchObject({
      cumulative_budgeted_actual: 15.75, cumulative_unbudgeted_actual: 4, projected_actual: 19.75,
    })
    expect(result.daily_burnup[5]).toMatchObject({ projected_actual: 39.5, cumulative_budgeted_actual: null })
    expect(result.historical_trend[0]).toMatchObject({ total_budgeted: 20, total_actual: 15.75, total_unbudgeted: 4 })
    expect(result.category_composition.map(c => c.is_unbudgeted)).toEqual([false, true])
  })

  it('keeps expenses visible without a limit and includes empty months in the average', () => {
    const months = [{ month: '2026-09', rows: [] }, { month: '2026-10', rows: [extra] }]
    const result = headerAnalytics(months, '2026-12-01')
    expect(result.daily_burnup[30]).toMatchObject({ projected_actual: null, cumulative_unbudgeted_actual: 4 })
    expect(result.category_composition[0].percentage).toBe(100)
    const trend = categoryTrend(months, extra, '2026-12-01')
    expect(trend.summary).toMatchObject({ average_actual: 2, total_budget: null, highest_month: { month: '2026-10' } })
    expect(trend.points.map(p => p.actual_amount)).toEqual([0, 4])
  })
})
