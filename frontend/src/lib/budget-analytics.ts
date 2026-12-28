import type { BudgetVsActual, BudgetHeaderAnalyticsResponse, BudgetCategoryTrendResponse } from '@/types'
import { monthLastDay } from '@/lib/month-utils'

export type BudgetMonth = { month: string; rows: BudgetVsActual[] }
const cents = (value?: number | null) => Math.round(Number(value ?? 0) * 100)
const planned = (row: BudgetVsActual) => cents(row.budget_amount) > 0

export function headerAnalytics(series: BudgetMonth[], today: string): BudgetHeaderAnalyticsResponse {
  const { month, rows } = series[series.length - 1]
  const historical_trend = series.map(({ month, rows }) => {
    let limit = 0, actual = 0, extra = 0
    for (const row of rows) {
      if (planned(row)) {
        limit += cents(row.budget_amount)
        actual += cents(row.actual_amount)
      } else extra += cents(row.actual_amount)
    }
    return { month, month_label: month, is_current_month: month === today.slice(0, 7),
      total_budgeted: limit / 100, total_actual: actual / 100, total_unbudgeted: extra / 100 }
  })
  const budget_limit = historical_trend[series.length - 1].total_budgeted
  const balances = new Map<string, number>()
  const lastDay = monthLastDay(month)
  const elapsed = month === today.slice(0, 7) ? Number(today.slice(-2)) : month < today.slice(0, 7) ? lastDay : 0
  let running = 0
  const daily_burnup = Array.from({ length: lastDay }, (_, i) => {
    const day = i + 1
    let actual = 0, extra = 0
    for (const row of rows) {
      // Keep credits signed until the category's cumulative net is known.
      const net = (balances.get(row.category_id) ?? 0) + cents(row.daily_actual?.[day])
      balances.set(row.category_id, net)
      if (planned(row)) actual += Math.max(0, net)
      else extra += Math.max(0, net)
    }
    if (day <= elapsed) running = actual + extra
    return {
      day, date: month + '-' + String(day).padStart(2, '0'), budget_limit, is_future: day > elapsed,
      cumulative_budgeted_actual: day <= elapsed ? actual / 100 : null,
      cumulative_unbudgeted_actual: day <= elapsed ? extra / 100 : null,
      projected_actual: elapsed && day >= elapsed && elapsed < lastDay ? Math.round(running * day / elapsed) / 100 : null,
    }
  })
  const total = rows.reduce((sum, row) => sum + cents(row.actual_amount), 0)
  const category_composition = rows.filter(row => cents(row.actual_amount) > 0).map(row => ({
    category_id: row.category_id, category_name: row.category_name, category_color: row.category_color,
    category_icon: row.category_icon, amount: Number(row.actual_amount), is_unbudgeted: !planned(row),
    percentage: Math.round(cents(row.actual_amount) * 1000 / total) / 10,
  })).sort((a, b) => b.amount - a.amount)
  return { historical_trend, category_composition, daily_burnup }
}

export type TrendCategory = Pick<BudgetVsActual, 'category_id' | 'category_name' | 'category_icon' | 'category_color'>

export function categoryTrend(series: BudgetMonth[], category: TrendCategory, today: string): BudgetCategoryTrendResponse {
  let total = 0, limit = 0
  let highest: { month: string; amount: number } | null = null
  const points = series.map(({ month, rows }) => {
    const row = rows.find(item => item.category_id === category.category_id)
    const actual = cents(row?.actual_amount)
    const budget = cents(row?.budget_amount)
    total += actual
    limit += budget
    if (actual > (highest?.amount ?? 0) * 100) highest = { month, amount: actual / 100 }
    return {
      month, month_label: month, actual_amount: actual / 100, projected_amount: Number(row?.projected_amount ?? 0),
      budget_amount: budget ? budget / 100 : null, difference: budget ? (budget - actual) / 100 : null,
      percentage_used: budget ? actual * 100 / budget : null,
      is_current_month: month === today.slice(0, 7), is_exceeded: budget > 0 && actual > budget,
    }
  })
  return { ...category, points, summary: {
    total_actual: total / 100, total_budget: limit ? limit / 100 : null,
    average_actual: Math.round(total / points.length) / 100, highest_month: highest,
    months_exceeded: points.filter(p => p.is_exceeded).length, total_months: points.length,
  } }
}
