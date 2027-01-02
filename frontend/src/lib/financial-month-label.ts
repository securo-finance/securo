import type { FinancialMonth } from './financial-month'

/**
 * A financial month as people read it: its dates, not its key ("2 Sep – 1 Oct").
 * The year is added when the span crosses a year or is not in `referenceYear`.
 */
export function spanLabel(span: Pick<FinancialMonth, 'start' | 'end'>, locale: string, referenceYear: number): string {
  const [startYear] = span.start.split('-').map(Number)
  const [endYear] = span.end.split('-').map(Number)
  const withYear = startYear !== endYear || endYear !== referenceYear
  const fmt = new Intl.DateTimeFormat(locale, {
    day: 'numeric',
    month: 'short',
    ...(withYear ? { year: 'numeric' as const } : {}),
    timeZone: 'UTC',
  })
  const at = (iso: string) => fmt.format(new Date(`${iso}T00:00:00Z`))
  return `${at(span.start)} – ${at(span.end)}`
}
