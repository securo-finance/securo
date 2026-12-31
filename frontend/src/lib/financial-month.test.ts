import { describe, expect, it } from 'vitest'
import cases from './financial-month-cases.json'
import {
  DEFAULT_RULE,
  addDays,
  calendarWindow,
  daysBetween,
  localTable,
  monthOf,
  monthsBetween,
  needsServer,
  ruleFor,
  shiftKey,
  spanOfKey,
  tableFromWindow,
  type FinancialMonthRule,
  type FinancialMonthTable,
} from './financial-month'

const rules: Record<string, FinancialMonthRule> = Object.fromEntries(
  Object.entries(cases.rules).map(([name, r]) => [
    name,
    {
      mode: r.mode,
      day: r.day,
      shiftToBankingDay: r.shift_to_banking_day,
      holidayCalendar: 'holiday_calendar' in r ? r.holiday_calendar : null,
    } as FinancialMonthRule,
  ]),
)
// The rules the browser works out itself. The others are the server's: their
// cases run in pytest, and here a table built from a window stands in for it.
const local = Object.keys(rules).filter((name) => !needsServer(rules[name]))
const tables: Record<string, FinancialMonthTable> = Object.fromEntries(
  local.map((name) => [name, localTable(rules[name], '2026-06-15')]),
)
const forLocal = <T extends { rule: string }>(list: T[]) => list.filter((c) => c.rule in tables)

describe('financial month, shared cases for a fixed day with no shift', () => {
  it.each(forLocal(cases.month_of))('month_of $rule $date', (c) => {
    expect(monthOf(tables[c.rule], c.date)).toEqual({ key: c.key, start: c.start, end: c.end })
  })

  it.each(forLocal(cases.span_of_key))('span_of_key $rule $key', (c) => {
    expect(spanOfKey(tables[c.rule], c.key)).toEqual({ key: c.key, start: c.start, end: c.end })
  })

  it.each(forLocal(cases.months_between))('months_between $rule $from', (c) => {
    expect(monthsBetween(tables[c.rule], c.from, c.to).map((m) => m.key)).toEqual(c.keys)
  })

  it.each(cases.shift_key)('shift_key $key $delta', (c) => {
    expect(shiftKey(c.key, c.delta)).toBe(c.result)
  })

  it.each(local)('tiles without gaps and round-trips keys: %s', (name) => {
    const table = tables[name]
    const months = monthsBetween(table, '2025-01-01', '2029-12-31')
    for (let i = 1; i < months.length; i++) {
      expect(Date.parse(months[i].start) - Date.parse(months[i - 1].end)).toBe(86_400_000)
      expect(months[i].key).not.toBe(months[i - 1].key)
    }
    for (const m of months) expect(spanOfKey(table, m.key)).toEqual(m)
  })
})

describe('a table from the server', () => {
  // What `GET /api/financial-months` answers for the 25th shifted by the Finnish calendar.
  const window = {
    first_key: '2026-10',
    starts: ['2026-09-25', '2026-10-23', '2026-11-25', '2026-12-23', '2027-01-25'],
  }
  const table = tableFromWindow(rules.day25_shift_fi, window)

  it('gives each month its key, start and the day before the next start', () => {
    expect(table.spans).toEqual([
      { key: '2026-10', start: '2026-09-25', end: '2026-10-22' },
      { key: '2026-11', start: '2026-10-23', end: '2026-11-24' },
      { key: '2026-12', start: '2026-11-25', end: '2026-12-22' },
      { key: '2027-01', start: '2026-12-23', end: '2027-01-24' },
    ])
  })

  it('looks a date and a key up', () => {
    expect(monthOf(table, '2026-12-23').key).toBe('2027-01')
    expect(spanOfKey(table, '2027-01').start).toBe('2026-12-23')
  })

  it('carries on with calendar months, keyed to follow the first and last span, outside the window', () => {
    // Keys count on from the span's own, so a rule keyed by the month it ends in
    // reads a calendar month as the key after it.
    expect(spanOfKey(table, '2031-03')).toEqual({ key: '2031-03', start: '2031-02-01', end: '2031-02-28' })
    expect(monthOf(table, '1999-02-10')).toEqual({ key: '1999-02', start: '1999-02-01', end: '1999-02-28' })
  })
})

describe('outside the table', () => {
  const table = localTable({ ...DEFAULT_RULE, day: 21 }, '2026-12-11')

  it('keeps a year below 100 as it is', () => {
    expect(spanOfKey(table, '0050-03')).toMatchObject({ start: '0050-03-01', end: '0050-03-31' })
    expect(addDays('0050-02-28', 1)).toBe('0050-03-01')
  })

  it('stops a fallback month where the first or last span begins, so months never overlap', () => {
    const before = monthsBetween(table, '1899-12-01', '1900-01-10')
    expect(before.map((m) => [m.start, m.end])).toEqual([
      ['1899-12-01', '1899-12-20'],
      ['1899-12-21', '1900-01-20'],
    ])
    const last = table.spans[table.spans.length - 1]
    const after = monthsBetween(table, last.end, addDays(last.end, 20))
    expect(after[1].start).toBe(addDays(last.end, 1))
    expect(after[0].end).toBe(last.end)
  })

  it('gives every month outside the table its own key, and finds it again by that key', () => {
    const last = table.spans[table.spans.length - 1]
    const first = table.spans[0]
    const from = addDays(first.start, -70)
    const to = addDays(last.end, 70)
    for (const [a, b] of [[from, first.end], [last.start, to]]) {
      for (const m of monthsBetween(table, a, b)) {
        expect(spanOfKey(table, m.key)).toEqual(m)
        expect(monthOf(table, m.start)).toEqual(m)
        expect(monthOf(table, m.end)).toEqual(m)
      }
    }
    const keys = monthsBetween(table, from, to).map((m) => m.key)
    expect(new Set(keys).size).toBe(keys.length)
  })
})

describe('calendarWindow', () => {
  it('is the same answer the server gives', () => {
    // `window_starts(FinancialMonthRule("fixed_day", 21), 2026, 2026)` in Python.
    const w = calendarWindow({ ...DEFAULT_RULE, day: 21 }, 2026, 2026)
    expect(w.first_key).toBe('2026-01')
    expect(w.starts[0]).toBe('2025-12-21')
    expect(w.starts.slice(-2)).toEqual(['2026-12-21', '2027-01-21'])
    expect(w.starts).toHaveLength(14)
  })

  it('starts on the first for the calendar month', () => {
    const w = calendarWindow(DEFAULT_RULE, 2026, 2026)
    expect(w.first_key).toBe('2026-01')
    expect(w.starts[0]).toBe('2026-01-01')
    expect(w.starts).toHaveLength(13)
  })
})

describe('ruleFor', () => {
  it('is the calendar month for a workspace with no rule', () => {
    expect(ruleFor(null)).toEqual(DEFAULT_RULE)
    expect(ruleFor({ financial_month_mode: null })).toEqual(DEFAULT_RULE)
  })

  it('reads a fixed day, its shift and its calendar', () => {
    expect(
      ruleFor({
        financial_month_mode: 'fixed_day',
        financial_month_day: 21,
        financial_month_shift_to_banking_day: true,
        financial_month_holiday_calendar: 'FI',
      }),
    ).toEqual({ mode: 'fixed_day', day: 21, shiftToBankingDay: true, holidayCalendar: 'FI' })
  })

  it('needs the server only for a start that moves off a closed day', () => {
    expect(needsServer(DEFAULT_RULE)).toBe(false)
    expect(needsServer({ ...DEFAULT_RULE, day: 21 })).toBe(false)
    expect(needsServer({ ...DEFAULT_RULE, shiftToBankingDay: true })).toBe(true)
  })
})

describe('daysBetween', () => {
  it('counts whole days across month ends and DST', () => {
    expect(daysBetween('2026-09-21', '2026-10-20')).toBe(29)
    expect(daysBetween('2026-03-01', '2026-11-01')).toBe(245)
    expect(daysBetween('2026-09-02', '2026-09-01')).toBe(-1)
  })
})
