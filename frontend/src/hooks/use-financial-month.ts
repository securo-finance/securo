import { useContext, useMemo } from 'react'
import { useTranslation } from 'react-i18next'

import { WorkspaceContext } from '@/contexts/workspace-context'
import { todayInTimezone } from '@/lib/date-utils'
import { localTable, monthOf, ruleFor, spanOfKey } from '@/lib/financial-month'
import { spanLabel } from '@/lib/financial-month-label'
import { monthLabel } from '@/lib/month-utils'
import { useEffectiveTimezone, useTimezones } from '@/hooks/use-timezone'

/**
 * The active workspace's financial month (ADR 0105): which month is current,
 * the dates a month key covers, and how to name it. A workspace on the default
 * rule gets exactly the calendar behaviour.
 */
export function useFinancialMonth() {
  // Read through the context object so a tree without a workspace (a preview,
  // an isolated test) is the calendar month instead of an error.
  const context = useContext(WorkspaceContext)
  const workspace = context?.current
  // Pages render before the workspace list and the spans arrive; until then the rule is unknown.
  const { i18n } = useTranslation()
  const timeZone = useEffectiveTimezone()
  // A workspace with no timezone of its own takes the application's, and until
  // that answers "today" is the browser's. A failed request does not hold.
  const { isPending: timezonesPending } = useTimezones()
  const timeZoneUnknown = !!workspace && !workspace.timezone && timezonesPending
  const ready = !context?.isLoading && !context?.financialMonthPending && !context?.financialMonthFailed && !timeZoneUnknown
  const mode = workspace?.financial_month_mode ?? null
  const day = workspace?.financial_month_day ?? null
  const shift = workspace?.financial_month_shift_to_banking_day ?? null
  const holidayCalendar = workspace?.financial_month_holiday_calendar ?? null
  const rule = useMemo(
    () =>
      ruleFor({
        financial_month_mode: mode,
        financial_month_day: day,
        financial_month_shift_to_banking_day: shift,
        financial_month_holiday_calendar: holidayCalendar,
      }),
    [mode, day, shift, holidayCalendar],
  )
  const isDefault = !mode
  // With the timezone request failed, "today" stays the browser's: fine to show, not to pin.
  const timeZoneKnown = !workspace || !!timeZone
  const today = todayInTimezone(timeZone)
  const locale = i18n.resolvedLanguage ?? i18n.language
  // The provider holds the spans of the active workspace; outside one, the rule is the calendar month.
  const provided = context?.financialMonthTable
  const table = useMemo(() => provided ?? localTable(rule, today), [provided, rule, today])

  return useMemo(
    () => ({
      rule,
      /** The spans the rule produces: what the pure helpers in `lib/financial-month` look dates and keys up in. */
      table,
      isDefault,
      ready,
      /** False while "today" is the browser's and may not be the workspace's. */
      timeZoneKnown,
      /** Today in the workspace's calendar, `YYYY-MM-DD`. */
      today,
      /** Key of the financial month containing today. */
      currentKey: monthOf(table, today).key,
      /** First and last day of a key's financial month, `YYYY-MM-DD`. */
      range: (key: string) => {
        const span = spanOfKey(table, key)
        return { from: span.start, to: span.end }
      },
      /** The key whose month is exactly [from, to], or null. */
      keyOfRange: (from: string | null | undefined, to: string | null | undefined) => {
        if (!from || !to || !/^\d{4}-\d{2}-\d{2}$/.test(from)) return null
        const span = monthOf(table, from)
        return span.start === from && span.end === to ? span.key : null
      },
      /** What people read: the month name by default, otherwise the dates. */
      label: (key: string, forLocale = locale) =>
        isDefault
          ? monthLabel(key, forLocale)
          : spanLabel(spanOfKey(table, key), forLocale, Number(today.slice(0, 4))),
    }),
    [rule, table, isDefault, ready, timeZoneKnown, today, locale],
  )
}
