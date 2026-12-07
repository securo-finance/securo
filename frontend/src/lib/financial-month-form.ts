import { DEFAULT_RULE, ruleFor, type FinancialMonthMode, type FinancialMonthRule } from './financial-month'

/** What the form edits. `calendar` is the stored default: every field null. */
export interface FinancialMonthForm {
  mode: 'calendar' | FinancialMonthMode
  day: number
  shiftToBankingDay: boolean
  /** A country or subdivision whose holidays a shifted start avoids, or null for weekends only. */
  holidayCalendar: string | null
}

export const DEFAULT_FORM: FinancialMonthForm = { mode: 'calendar', day: 1, shiftToBankingDay: false, holidayCalendar: null }

interface RuleFields {
  financial_month_mode?: string | null
  financial_month_day?: number | null
  financial_month_shift_to_banking_day?: boolean | null
  financial_month_holiday_calendar?: string | null
}

export function formFromWorkspace(ws: RuleFields | null | undefined): FinancialMonthForm {
  if (!ws?.financial_month_mode) return DEFAULT_FORM
  const rule = ruleFor(ws)
  return { mode: rule.mode, day: rule.day, shiftToBankingDay: rule.shiftToBankingDay, holidayCalendar: rule.holidayCalendar }
}

export function ruleFromForm(form: FinancialMonthForm): FinancialMonthRule {
  if (form.mode === 'calendar') return DEFAULT_RULE
  if (form.mode === 'fixed_day') {
    return { mode: 'fixed_day', day: form.day, shiftToBankingDay: form.shiftToBankingDay, holidayCalendar: form.holidayCalendar }
  }
  return { mode: form.mode, day: 1, shiftToBankingDay: false, holidayCalendar: form.holidayCalendar }
}

/** The four fields the workspace update takes; the calendar month is all null. */
export function payloadFromForm(form: FinancialMonthForm) {
  if (form.mode === 'calendar') {
    return {
      financial_month_mode: null,
      financial_month_day: null,
      financial_month_shift_to_banking_day: null,
      financial_month_holiday_calendar: null,
    }
  }
  if (form.mode !== 'fixed_day') {
    // A day and a shift mean nothing to a working day mode; the calendar is what it counts by.
    return {
      financial_month_mode: form.mode,
      financial_month_day: null,
      financial_month_shift_to_banking_day: null,
      financial_month_holiday_calendar: form.holidayCalendar,
    }
  }
  return {
    financial_month_mode: 'fixed_day' as const,
    financial_month_day: form.day,
    financial_month_shift_to_banking_day: form.shiftToBankingDay,
    // Only a shift looks at the calendar; without one it would be a setting that does nothing.
    financial_month_holiday_calendar: form.shiftToBankingDay ? form.holidayCalendar : null,
  }
}
