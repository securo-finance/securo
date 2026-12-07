import { useContext, useMemo } from 'react'
import { useTranslation } from 'react-i18next'

import { WorkspaceContext } from '@/contexts/workspace-context'
import { todayInTimezone } from '@/lib/date-utils'
import { monthOf, ruleFor, spanOfKey } from '@/lib/financial-month'
import { spanLabel } from '@/lib/financial-month-label'
import { monthLabel } from '@/lib/month-utils'
import { useEffectiveTimezone } from '@/hooks/use-timezone'

/**
 * The active workspace's financial month (ADR 0086): which month is current,
 * the dates a month key covers, and how to name it. A workspace on the default
 * rule gets exactly the calendar behaviour.
 */
export function useFinancialMonth() {
  // Read through the context object so a tree without a workspace (a preview,
  // an isolated test) is the calendar month instead of an error.
  const context = useContext(WorkspaceContext)
  const workspace = context?.current
  // Pages render before the workspace list arrives; until then the rule is unknown.
  const ready = !context?.isLoading
  const { i18n } = useTranslation()
  const timeZone = useEffectiveTimezone()
  const mode = workspace?.financial_month_mode ?? null
  const day = workspace?.financial_month_day ?? null
  const shift = workspace?.financial_month_shift_to_banking_day ?? null
  const rule = useMemo(
    () => ruleFor({ financial_month_mode: mode, financial_month_day: day, financial_month_shift_to_banking_day: shift }),
    [mode, day, shift],
  )
  const isDefault = !mode
  const today = todayInTimezone(timeZone)
  const locale = i18n.resolvedLanguage ?? i18n.language

  return useMemo(
    () => ({
      rule,
      isDefault,
      ready,
      /** Today in the workspace's calendar, `YYYY-MM-DD`. */
      today,
      /** Key of the financial month containing today. */
      currentKey: monthOf(rule, today).key,
      /** First and last day of a key's financial month, `YYYY-MM-DD`. */
      range: (key: string) => {
        const span = spanOfKey(rule, key)
        return { from: span.start, to: span.end }
      },
      /** What people read: the month name by default, otherwise the dates. */
      label: (key: string, forLocale = locale) =>
        isDefault
          ? monthLabel(key, forLocale)
          : spanLabel(spanOfKey(rule, key), forLocale, Number(today.slice(0, 4))),
    }),
    [rule, isDefault, ready, today, locale],
  )
}
