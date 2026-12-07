/**
 * The financial month: the span a workspace groups and totals as one month
 * (ADR 0086). Mirrors `backend/app/services/financial_month.py`; both run the
 * cases in `frontend/src/lib/financial-month-cases.json`, so change them together.
 *
 * Keys are `"YYYY-MM"` strings naming the calendar month that holds most of
 * the span. Dates are `"YYYY-MM-DD"` strings with no time component. All
 * arithmetic is done in UTC so the browser's timezone cannot shift a day.
 */

export type FinancialMonthMode = 'fixed_day'

export interface FinancialMonthRule {
  mode: FinancialMonthMode
  day: number
  shiftToBankingDay: boolean
}

export interface FinancialMonth {
  key: string
  start: string
  end: string
}

/** The calendar month: what a workspace with no rule set uses. */
export const DEFAULT_RULE: FinancialMonthRule = { mode: 'fixed_day', day: 1, shiftToBankingDay: false }

interface RuleFields {
  financial_month_mode?: string | null
  financial_month_day?: number | null
  financial_month_shift_to_banking_day?: boolean | null
}

/** The rule stored on a workspace; null fields mean the calendar month. */
export function ruleFor(workspace: RuleFields | null | undefined): FinancialMonthRule {
  if (!workspace?.financial_month_mode) return DEFAULT_RULE
  return {
    mode: 'fixed_day',
    day: workspace.financial_month_day || 1,
    shiftToBankingDay: !!workspace.financial_month_shift_to_banking_day,
  }
}

const DAY_MS = 86_400_000

const pad = (n: number, width = 2) => String(n).padStart(width, '0')

function toDate(iso: string): Date {
  const [y, m, d] = iso.split('-').map(Number)
  return new Date(Date.UTC(y, m - 1, d))
}

function fromDate(d: Date): string {
  return `${pad(d.getUTCFullYear(), 4)}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())}`
}

function addDays(iso: string, days: number): string {
  return fromDate(new Date(toDate(iso).getTime() + days * DAY_MS))
}

/** Monday is 0 and Sunday is 6, as in Python's `date.weekday()`. */
function weekday(iso: string): number {
  return (toDate(iso).getUTCDay() + 6) % 7
}

function addMonths(year: number, month: number, delta: number): [number, number] {
  const index = year * 12 + (month - 1) + delta
  return [Math.floor(index / 12), (index % 12) + 1]
}

const keyOf = (year: number, month: number) => `${pad(year, 4)}-${pad(month)}`

function parseKey(key: string): [number, number] {
  const [y, m] = key.split('-').map(Number)
  return [y, m]
}

const backToFriday = (iso: string) => addDays(iso, -Math.max(weekday(iso) - 4, 0))

/** Whether a month starting in calendar month M is keyed M + 1 (by the day, not the shifted date). */
function keyedByNextMonth(rule: FinancialMonthRule): boolean {
  return rule.day >= 16
}

/** The start of the financial month that begins in calendar month M. */
function startIn(rule: FinancialMonthRule, year: number, month: number): string {
  const last = new Date(Date.UTC(year, month, 0)).getUTCDate()
  const d = `${pad(year, 4)}-${pad(month)}-${pad(Math.min(rule.day, last))}`
  return rule.shiftToBankingDay ? backToFriday(d) : d
}

function byStartMonth(rule: FinancialMonthRule, year: number, month: number): FinancialMonth {
  const start = startIn(rule, year, month)
  const [ny, nm] = addMonths(year, month, 1)
  const end = addDays(startIn(rule, ny, nm), -1)
  const [ky, km] = addMonths(year, month, keyedByNextMonth(rule) ? 1 : 0)
  return { key: keyOf(ky, km), start, end }
}

/** The financial month with this key. */
export function spanOfKey(rule: FinancialMonthRule, key: string): FinancialMonth {
  let [year, month] = parseKey(key)
  if (keyedByNextMonth(rule)) [year, month] = addMonths(year, month, -1)
  return byStartMonth(rule, year, month)
}

/** The financial month containing a date. */
export function monthOf(rule: FinancialMonthRule, date: string): FinancialMonth {
  const [y, m] = parseKey(date.slice(0, 7))
  // A weekend shift can pull the next month's start into this calendar month.
  for (const delta of [1, 0, -1]) {
    const [year, month] = addMonths(y, m, delta)
    if (startIn(rule, year, month) <= date) return byStartMonth(rule, year, month)
  }
  throw new Error('unreachable: a start always falls within a month of the date')
}

/** Every financial month touching [first, last], oldest first. */
export function monthsBetween(rule: FinancialMonthRule, first: string, last: string): FinancialMonth[] {
  if (last < first) return []
  const out = [monthOf(rule, first)]
  while (out[out.length - 1].end < last) {
    out.push(monthOf(rule, addDays(out[out.length - 1].end, 1)))
  }
  return out
}

/** The key `delta` financial months after (or before) this one. */
export function shiftKey(key: string, delta: number): string {
  const [y, m] = parseKey(key)
  const [year, month] = addMonths(y, m, delta)
  return keyOf(year, month)
}
