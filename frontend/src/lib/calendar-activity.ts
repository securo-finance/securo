import type { TransactionCalendarDay, TransactionCalendarItem } from '../types'

/** Persisted forecast rows remain editable; only virtual occurrences lack an id. */
export function isCalendarItemInteractive(item: TransactionCalendarItem): boolean {
  return item.id != null
}

export interface CalendarDayActivity {
  date: string
  actualIncome: number
  actualExpense: number
  actualNet: number
  projectedIncome: number
  projectedExpense: number
  projectedNet: number
  // What the chart draws on each side of the axis. Money back can leave a
  // day's expenses below zero (#1177): that part goes up, with the income.
  actualUp: number
  actualDown: number
  projectedUp: number
  projectedDown: number
  hasActual: boolean
  hasProjected: boolean
}

export function dayActivity(day: TransactionCalendarDay): CalendarDayActivity {
  const actualIncome = day.actual_income ?? 0
  const actualExpense = day.actual_expense ?? 0
  const projectedIncome = day.projected_income ?? 0
  const projectedExpense = day.projected_expense ?? 0
  return {
    date: day.date,
    actualIncome,
    actualExpense,
    actualNet: actualIncome - actualExpense,
    projectedIncome,
    projectedExpense,
    projectedNet: projectedIncome - projectedExpense,
    actualUp: actualIncome + Math.max(0, -actualExpense),
    actualDown: Math.max(0, actualExpense),
    projectedUp: projectedIncome + Math.max(0, -projectedExpense),
    projectedDown: Math.max(0, projectedExpense),
    hasActual: actualIncome > 0 || actualExpense !== 0,
    hasProjected: projectedIncome > 0 || projectedExpense !== 0,
  }
}

export interface ActivityChartData {
  days: CalendarDayActivity[]
  // Chart scale: projected amounts stack on top of the actual bar in each
  // direction, so the axis must fit the combined height.
  maxUp: number
  maxDown: number
  hasActivity: boolean
}

export function activityChartData(days: TransactionCalendarDay[]): ActivityChartData {
  const mapped = days.map(dayActivity)
  let maxUp = 0
  let maxDown = 0
  for (const day of mapped) {
    maxUp = Math.max(maxUp, day.actualUp + day.projectedUp)
    maxDown = Math.max(maxDown, day.actualDown + day.projectedDown)
  }
  return {
    days: mapped,
    maxUp,
    maxDown,
    hasActivity: maxUp > 0 || maxDown > 0,
  }
}
