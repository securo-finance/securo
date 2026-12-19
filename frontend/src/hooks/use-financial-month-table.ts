import { useCallback, useMemo } from 'react'
import { useQuery } from '@tanstack/react-query'

import { financialMonths } from '@/lib/api'
import {
  WINDOW_FIRST_YEAR,
  emptyTable,
  localTable,
  needsServer,
  tableFromWindow,
  windowLastYear,
  type FinancialMonthRule,
  type FinancialMonthTable,
} from '@/lib/financial-month'

/**
 * The spans a rule produces (ADR 0094). A fixed day with no shift is worked out
 * here; any other rule asks the server, which holds the holiday calendars. The
 * answer depends on the rule alone and is a few kilobytes, so it is kept for
 * the whole session and the browser's HTTP cache serves it across reloads.
 *
 * `pending` is true until a server rule's spans arrive or the request fails.
 * After a failure `failed` stays true until spans arrive: the table then holds
 * calendar months, which a view of the financial month must not present.
 */
export function useFinancialMonthTable(rule: FinancialMonthRule, today: string, enabled = true) {
  const server = needsServer(rule)
  const toYear = windowLastYear(today)
  const query = useQuery({
    queryKey: ['financial-months', rule.mode, rule.day, rule.shiftToBankingDay, rule.holidayCalendar, WINDOW_FIRST_YEAR, toYear],
    queryFn: () => financialMonths.window(rule, WINDOW_FIRST_YEAR, toYear),
    enabled: enabled && server,
    staleTime: Infinity,
    gcTime: Infinity,
    retry: 1,
    retryDelay: 500,
  })
  const table = useMemo<FinancialMonthTable>(() => {
    if (!server) return localTable(rule, today)
    return query.data ? tableFromWindow(rule, query.data) : emptyTable(rule)
    // `today` only moves the far end of the window, once a year.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [rule, server, query.data, toYear])
  // `errorUpdateCount` outlives a retry, which puts the query back to pending.
  const failed = enabled && server && !query.data && query.errorUpdateCount > 0
  const { refetch } = query
  const retry = useCallback(() => { void refetch() }, [refetch])
  return { table, pending: enabled && server && query.isPending && !failed, failed, retry }
}
