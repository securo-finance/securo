import { useId, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { isAxiosError } from 'axios'
import { useTranslation } from 'react-i18next'
import { Button } from '@/components/ui/button'
import { DatePickerInput } from '@/components/ui/date-picker-input'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { useDateLocale, useDisplayLocale } from '@/hooks/use-display-locale'
import { reports } from '@/lib/api'
import { formatCurrency, readTypedAmount, toCents } from '@/lib/format'
import type { CashFlowTimingChange } from '@/types'

interface Props {
  months: number
  interval: string
  baseline: boolean
  accountIds?: string[]
  currency: string
  /** The workspace the form belongs to. The request is pinned to it, so a
   * switch in another tab cannot answer with another workspace's forecast. */
  workspaceId?: string | null
}

export function CashFlowScenario({ months, interval, baseline, accountIds, currency, workspaceId }: Props) {
  const { t } = useTranslation()
  const locale = useDisplayLocale()
  const dateLocale = useDateLocale()
  const id = useId()
  const [fromDate, setFromDate] = useState('')
  const [toDate, setToDate] = useState('')
  const [amount, setAmount] = useState('')
  const [change, setChange] = useState<CashFlowTimingChange | null>(null)
  const parsed = readTypedAmount(amount, locale)
  const roundedAmount = parsed === null ? null : toCents(parsed)

  const preview = useQuery({
    queryKey: ['reports', 'cash-flow-scenario', workspaceId, months, interval, baseline, accountIds, change],
    queryFn: () => reports.cashFlowScenario(
      // Only enabled once a change is set, so `change` is never null here.
      { months, interval, baseline, account_ids: accountIds, ...(change as CashFlowTimingChange) },
      workspaceId,
    ),
    enabled: change !== null,
    retry: false,
  })
  const meta = preview.data?.meta
  const result = meta?.scenario
  const detail = isAxiosError<{ detail?: string }>(preview.error) ? preview.error.response?.data.detail : null
  const errorKey = detail === 'cash_flow_scenario_dates_outside_forecast'
    ? 'reports.cashScenario.datesError'
    : detail === 'cash_flow_scenario_exceeds_scheduled_amount'
      ? 'reports.cashScenario.amountError'
      : 'reports.cashScenario.error'

  const formatDate = (value: string | null | undefined) => value
    ? new Date(value + 'T00:00:00').toLocaleDateString(dateLocale)
    : t('reports.cashScenario.noShortfall')

  return (
    <details className="mb-5 rounded-xl border border-border bg-card px-5 py-3 shadow-sm">
      <summary className="min-h-11 cursor-pointer py-3 text-sm font-semibold">
        {t('reports.cashScenario.title')}
      </summary>
      <form className="space-y-3 pb-2" onSubmit={(event) => {
        event.preventDefault()
        if (!fromDate || !toDate || fromDate === toDate || !roundedAmount) return
        if (change) {
          void preview.refetch()
          return
        }
        setChange({ from_date: fromDate, to_date: toDate, amount: roundedAmount.toFixed(2) })
      }}>
        <div className="flex flex-wrap items-end gap-3">
          <div className="space-y-1">
            <Label id={id + '-from-label'} htmlFor={id + '-from'}>{t('reports.cashScenario.from')}</Label>
            <DatePickerInput id={id + '-from'} labelledBy={id + '-from-label'} className="min-h-11" value={fromDate} onChange={(date) => { setFromDate(date); setChange(null) }} />
          </div>
          <div className="space-y-1">
            <Label id={id + '-to-label'} htmlFor={id + '-to'}>{t('reports.cashScenario.to')}</Label>
            <DatePickerInput id={id + '-to'} labelledBy={id + '-to-label'} className="min-h-11" value={toDate} onChange={(date) => { setToDate(date); setChange(null) }} />
          </div>
          <div className="space-y-1">
            <Label htmlFor={id + '-amount'}>{t('reports.cashScenario.amount', { currency })}</Label>
            <Input id={id + '-amount'} className="min-h-11" value={amount} onChange={(event) => { setAmount(event.target.value); setChange(null) }} />
          </div>
          <Button className="min-h-11" disabled={!fromDate || !toDate || fromDate === toDate || !roundedAmount || preview.isFetching}>
            {t('reports.cashScenario.compare')}
          </Button>
        </div>
      </form>

      <div aria-live="polite">
        {change && preview.isFetching && <p className="pb-2 text-sm text-muted-foreground">{t('common.loading')}</p>}
        {change && preview.isError && <p role="alert" className="pb-2 text-sm text-destructive">{t(errorKey)}</p>}
        {change && result && meta && !preview.isFetching && (
          <div className="overflow-x-auto">
            <table className="w-full border-collapse text-start text-sm">
              <thead>
                <tr className="border-b border-border">
                  <td aria-hidden="true" />
                  <th scope="col" className="px-3 py-2 text-start">{t('reports.forecast')}</th>
                  <th scope="col" className="px-3 py-2 text-start">{t('reports.cashScenario.scenario')}</th>
                </tr>
              </thead>
              <tbody>
                <tr>
                  <th scope="row" className="py-2 text-start font-medium">{t('reports.cashScenario.shortfall')}</th>
                  <td className="px-3 py-2">{formatDate(meta.runway_date)}</td>
                  <td className="px-3 py-2">{formatDate(result.runway_date)}</td>
                </tr>
                <tr>
                  <th scope="row" className="py-2 text-start font-medium">{t('reports.lowestBalance')}</th>
                  <td className="px-3 py-2">{formatCurrency(meta.lowest_balance ?? 0, currency, locale)} · {formatDate(meta.lowest_balance_date)}</td>
                  <td className="px-3 py-2">{formatCurrency(Number(result.lowest_balance), currency, locale)} · {formatDate(result.lowest_balance_date)}</td>
                </tr>
              </tbody>
            </table>
          </div>
        )}
      </div>
    </details>
  )
}
