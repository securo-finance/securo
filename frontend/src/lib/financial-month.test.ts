import { describe, expect, it } from 'vitest'
import cases from './financial-month-cases.json'
import {
  DEFAULT_RULE,
  monthOf,
  monthsBetween,
  ruleFor,
  shiftKey,
  spanOfKey,
  type FinancialMonthRule,
} from './financial-month'

const rules = Object.fromEntries(
  Object.entries(cases.rules).map(([name, r]) => [
    name,
    { mode: r.mode, day: r.day, shiftToBankingDay: r.shift_to_banking_day } as FinancialMonthRule,
  ]),
)

describe('financial month, shared cases', () => {
  it.each(cases.month_of)('month_of $rule $date', (c) => {
    const got = monthOf(rules[c.rule], c.date)
    expect(got).toEqual({ key: c.key, start: c.start, end: c.end })
  })

  it.each(cases.span_of_key)('span_of_key $rule $key', (c) => {
    expect(spanOfKey(rules[c.rule], c.key)).toEqual({ key: c.key, start: c.start, end: c.end })
  })

  it.each(cases.months_between)('months_between $rule $from', (c) => {
    expect(monthsBetween(rules[c.rule], c.from, c.to).map((m) => m.key)).toEqual(c.keys)
  })

  it.each(cases.shift_key)('shift_key $key $delta', (c) => {
    expect(shiftKey(c.key, c.delta)).toBe(c.result)
  })

  it.each(Object.keys(rules))('tiles without gaps and round-trips keys: %s', (name) => {
    const rule = rules[name]
    const months = monthsBetween(rule, '2025-01-01', '2029-12-31')
    for (let i = 1; i < months.length; i++) {
      const prevEnd = Date.parse(months[i - 1].end)
      expect(Date.parse(months[i].start) - prevEnd).toBe(86_400_000)
      expect(months[i].key).not.toBe(months[i - 1].key)
    }
    for (const m of months) expect(spanOfKey(rule, m.key)).toEqual(m)
  })
})

describe('ruleFor', () => {
  it('is the calendar month for a workspace with no rule', () => {
    expect(ruleFor(null)).toEqual(DEFAULT_RULE)
    expect(ruleFor({ financial_month_mode: null })).toEqual(DEFAULT_RULE)
  })

  it('reads a fixed day', () => {
    expect(
      ruleFor({ financial_month_mode: 'fixed_day', financial_month_day: 21, financial_month_shift_to_banking_day: true }),
    ).toEqual({ mode: 'fixed_day', day: 21, shiftToBankingDay: true })
  })
})
