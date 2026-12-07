import { DEFAULT_RULE, ruleFor, type FinancialMonthRule } from './financial-month'

/** What the form edits. `calendar` is the stored default: all three fields null. */
export interface FinancialMonthForm {
  mode: 'calendar' | 'fixed_day'
  day: number
  shiftToBankingDay: boolean
}

export const DEFAULT_FORM: FinancialMonthForm = { mode: 'calendar', day: 1, shiftToBankingDay: false }

interface RuleFields {
  financial_month_mode?: string | null
  financial_month_day?: number | null
  financial_month_shift_to_banking_day?: boolean | null
}

export function formFromWorkspace(ws: RuleFields | null | undefined): FinancialMonthForm {
  if (!ws?.financial_month_mode) return DEFAULT_FORM
  const rule = ruleFor(ws)
  return { mode: rule.mode, day: rule.day, shiftToBankingDay: rule.shiftToBankingDay }
}

export function ruleFromForm(form: FinancialMonthForm): FinancialMonthRule {
  if (form.mode === 'calendar') return DEFAULT_RULE
  return { mode: 'fixed_day', day: form.day, shiftToBankingDay: form.shiftToBankingDay }
}

/** The three fields the workspace update takes; the calendar month is all null. */
export function payloadFromForm(form: FinancialMonthForm) {
  if (form.mode === 'calendar') {
    return { financial_month_mode: null, financial_month_day: null, financial_month_shift_to_banking_day: null }
  }
  return {
    financial_month_mode: 'fixed_day' as const,
    financial_month_day: form.day,
    financial_month_shift_to_banking_day: form.shiftToBankingDay,
  }
}
