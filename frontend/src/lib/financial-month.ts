/**
 * The financial month: the span a workspace groups and totals as one month
 * (ADR 0094). The rule itself lives on the server, in
 * `backend/app/services/financial_month.py`, because moving a start off
 * weekends and bank holidays needs the holiday calendars. The browser reads
 * the answer (`GET /api/financial-months`) as a table of spans and looks dates
 * and keys up in it. A fixed day with no shift needs no banking day, so that
 * table is worked out here and the usual case makes no request;
 * `financial-month-cases.json` keeps that arithmetic equal to the server's.
 *
 * Keys are `"YYYY-MM"` strings: a fixed day up to 15 is keyed by its start
 * month, 16 or later by the next month. Dates are `"YYYY-MM-DD"` strings with no time component. All
 * arithmetic is done in UTC so the browser's timezone cannot shift a day.
 */

export type FinancialMonthMode = 'fixed_day' | 'first_working_day' | 'last_working_day'

export interface FinancialMonthRule {
  mode: FinancialMonthMode
  day: number
  shiftToBankingDay: boolean
  /** A country or country-subdivision code (`FI`, `BR-SP`), or null for weekends only. */
  holidayCalendar: string | null
}

export interface FinancialMonth {
  key: string
  start: string
  end: string
}

/** What `GET /api/financial-months` answers: the first key, then each start and the start after the last. */
export interface FinancialMonthWindow {
  first_key: string
  starts: string[]
}

/** The spans a rule produces over a range of years, oldest first, and the rule they follow. */
export interface FinancialMonthTable {
  rule: FinancialMonthRule
  spans: FinancialMonth[]
}

/** The calendar month: what a workspace with no rule set uses. */
export const DEFAULT_RULE: FinancialMonthRule = {
  mode: 'fixed_day',
  day: 1,
  shiftToBankingDay: false,
  holidayCalendar: null,
}

/** The years a table covers: far enough back for any ledger, ten ahead of today. */
export const WINDOW_FIRST_YEAR = 1900
export const windowLastYear = (today: string) => Number(today.slice(0, 4)) + 10

interface RuleFields {
  financial_month_mode?: string | null
  financial_month_day?: number | null
  financial_month_shift_to_banking_day?: boolean | null
  financial_month_holiday_calendar?: string | null
}

/** The rule stored on a workspace; null fields mean the calendar month. */
export function ruleFor(workspace: RuleFields | null | undefined): FinancialMonthRule {
  const mode = workspace?.financial_month_mode
  if (!mode) return DEFAULT_RULE
  const holidayCalendar = workspace?.financial_month_holiday_calendar || null
  if (mode === 'fixed_day') {
    return {
      mode,
      day: workspace?.financial_month_day || 1,
      shiftToBankingDay: !!workspace?.financial_month_shift_to_banking_day,
      holidayCalendar,
    }
  }
  return { mode: mode as FinancialMonthMode, day: 1, shiftToBankingDay: false, holidayCalendar }
}

/** Whether the table needs the server: a start that moves off a closed day needs the calendars. */
export const needsServer = (rule: FinancialMonthRule) => rule.mode !== 'fixed_day' || rule.shiftToBankingDay

const DAY_MS = 86_400_000

const pad = (n: number, width = 2) => String(n).padStart(width, '0')

/** `Date.UTC`, without it reading the years 0 to 99 as 1900 to 1999. */
function utcDate(year: number, monthIndex: number, day: number): Date {
  const date = new Date(0)
  date.setUTCFullYear(year, monthIndex, day)
  return date
}

function toDate(iso: string): Date {
  const [y, m, d] = iso.split('-').map(Number)
  return utcDate(y, m - 1, d)
}

function fromDate(d: Date): string {
  return `${pad(d.getUTCFullYear(), 4)}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())}`
}

/** The date `days` after `iso` (`YYYY-MM-DD`). */
export function addDays(iso: string, days: number): string {
  return fromDate(new Date(toDate(iso).getTime() + days * DAY_MS))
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

/** The window the server answers for a fixed day with no shift, worked out here (see `needsServer`). */
export function calendarWindow(rule: FinancialMonthRule, firstYear: number, lastYear: number): FinancialMonthWindow {
  const startIn = (year: number, month: number) => {
    const last = utcDate(year, month, 0).getUTCDate()
    return `${keyOf(year, month)}-${pad(Math.min(rule.day, last))}`
  }
  const keyedByNextMonth = rule.day >= 16
  const firstDay = `${pad(firstYear, 4)}-01-01`
  const lastDay = `${pad(lastYear, 4)}-12-31`
  // Start from the month before the window, which may still be running on its first day.
  let [year, month] = addMonths(firstYear, 1, -1)
  while (startIn(...addMonths(year, month, 1)) <= firstDay) [year, month] = addMonths(year, month, 1)
  const [keyYear, keyMonth] = addMonths(year, month, keyedByNextMonth ? 1 : 0)
  const starts: string[] = []
  for (;;) {
    const start = startIn(year, month)
    starts.push(start)
    if (start > lastDay) break
    ;[year, month] = addMonths(year, month, 1)
  }
  // The last start is the one after the window: it only gives the last month its end.
  return { first_key: keyOf(keyYear, keyMonth), starts }
}

/** A table of spans from the window the server answers (or `calendarWindow` works out). */
export function tableFromWindow(rule: FinancialMonthRule, window: FinancialMonthWindow): FinancialMonthTable {
  const [year, month] = parseKey(window.first_key)
  const spans = window.starts.slice(0, -1).map((start, i) => {
    const [y, m] = addMonths(year, month, i)
    return { key: keyOf(y, m), start, end: addDays(window.starts[i + 1], -1) }
  })
  return { rule, spans }
}

/** No spans: every lookup falls back to the calendar month, until the server's answer arrives. */
export const emptyTable = (rule: FinancialMonthRule): FinancialMonthTable => ({ rule, spans: [] })

/** The calendar month: no spans, so every lookup falls back to it. */
export const CALENDAR_TABLE: FinancialMonthTable = emptyTable(DEFAULT_RULE)

/** The table for a rule that needs no server, worked out from today's window. */
export function localTable(rule: FinancialMonthRule, today: string): FinancialMonthTable {
  return tableFromWindow(rule, calendarWindow(rule, WINDOW_FIRST_YEAR, windowLastYear(today)))
}

/** What stands in for a month the table does not reach: the calendar month with that key. */
function calendarSpan(key: string): FinancialMonth {
  const [y, m] = parseKey(key)
  return { key, start: `${key}-01`, end: fromDate(utcDate(y, m, 0)) }
}

const keyIndex = (key: string) => {
  const [y, m] = parseKey(key)
  return y * 12 + m - 1
}

/**
 * What stands in outside the table: calendar months, laid end to end with the
 * table's first and last span. The month that meets the table is cut short
 * where the span begins or ends, and keys keep counting from the span's key,
 * so every date has one span, every span one key, and months never overlap.
 */
function fallbackOfDate(table: FinancialMonthTable, date: string): FinancialMonth {
  const first = table.spans[0]
  const last = table.spans[table.spans.length - 1]
  const key = date.slice(0, 7)
  const span = calendarSpan(key)
  if (!first || !last) return span
  if (date < first.start) {
    const before = addDays(first.start, -1)
    const n = keyIndex(before.slice(0, 7)) - keyIndex(key)
    return { key: shiftKey(first.key, -1 - n), start: span.start, end: n === 0 ? before : span.end }
  }
  const after = addDays(last.end, 1)
  const n = keyIndex(key) - keyIndex(after.slice(0, 7))
  return { key: shiftKey(last.key, 1 + n), start: n === 0 ? after : span.start, end: span.end }
}

function fallbackOfKey(table: FinancialMonthTable, key: string): FinancialMonth {
  const first = table.spans[0]
  const last = table.spans[table.spans.length - 1]
  if (!first || !last) return calendarSpan(key)
  if (keyIndex(key) < keyIndex(first.key)) {
    const n = keyIndex(first.key) - 1 - keyIndex(key)
    return fallbackOfDate(table, `${shiftKey(addDays(first.start, -1).slice(0, 7), -n)}-01`)
  }
  const n = keyIndex(key) - keyIndex(last.key) - 1
  const month = shiftKey(addDays(last.end, 1).slice(0, 7), n)
  return fallbackOfDate(table, n === 0 ? addDays(last.end, 1) : `${month}-01`)
}

/** Whether the table holds this key, so that its dates are the ones the server totals. */
export function coversKey(table: FinancialMonthTable, key: string): boolean {
  const first = table.spans[0]
  if (!first) return true
  return key >= first.key && key <= table.spans[table.spans.length - 1].key
}

/** The financial month with this key. */
export function spanOfKey(table: FinancialMonthTable, key: string): FinancialMonth {
  const first = table.spans[0]
  if (!first) return calendarSpan(key)
  // Keys follow each other one calendar month at a time, so the key is its own index.
  return table.spans[keyIndex(key) - keyIndex(first.key)] ?? fallbackOfKey(table, key)
}

/** The financial month containing a date. */
export function monthOf(table: FinancialMonthTable, date: string): FinancialMonth {
  const { spans } = table
  let lo = 0
  let hi = spans.length - 1
  while (lo <= hi) {
    const mid = (lo + hi) >> 1
    if (date < spans[mid].start) hi = mid - 1
    else if (date > spans[mid].end) lo = mid + 1
    else return spans[mid]
  }
  return fallbackOfDate(table, date)
}

/** Every financial month touching [first, last], oldest first. */
export function monthsBetween(table: FinancialMonthTable, first: string, last: string): FinancialMonth[] {
  if (last < first) return []
  const out = [monthOf(table, first)]
  while (out[out.length - 1].end < last) {
    out.push(monthOf(table, addDays(out[out.length - 1].end, 1)))
  }
  return out
}

/** The key `delta` financial months after (or before) this one. */
export function shiftKey(key: string, delta: number): string {
  const [y, m] = parseKey(key)
  const [year, month] = addMonths(y, m, delta)
  return keyOf(year, month)
}

/** Whole days from `from` to `to` (`YYYY-MM-DD`); negative when `to` is earlier. */
export function daysBetween(from: string, to: string): number {
  return Math.round((toDate(to).getTime() - toDate(from).getTime()) / DAY_MS)
}
