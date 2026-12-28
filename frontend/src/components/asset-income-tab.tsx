import { useState, type ComponentProps } from 'react'
import { useTranslation } from 'react-i18next'
import { keepPreviousData, useQuery } from '@tanstack/react-query'
import { Bar, BarChart, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts'
import { AlertTriangle, Coins } from 'lucide-react'
import { LoadFailed } from '@/components/asset-income'
import { Skeleton } from '@/components/ui/skeleton'
import { Hint } from '@/components/ui/tooltip'
import { useDateLocale, useDisplayLocale } from '@/hooks/use-display-locale'
import { usePrivacyMode } from '@/hooks/use-privacy-mode'
import { assets as assetsApi } from '@/lib/api'
import { getAssetLabel } from '@/lib/asset-label'
import { PORTFOLIO_RANGE_OPTIONS, type PortfolioRangeKey } from '@/lib/asset-portfolio-range'
import { CHART_COLORS } from '@/lib/chart-colors'
import { formatShortMonth } from '@/lib/date-utils'
import { formatCompactCurrency, formatCurrency } from '@/lib/format'
import { cn } from '@/lib/utils'
import type { AssetIncomeSummary } from '@/types'

type Breakdown = 'holding' | 'type'

/** Holdings drawn in a color of their own; the smaller ones share "Other". */
const MAX_HOLDING_SERIES = 7
const OTHER_KEY = 'other-holdings'
const OTHER_COLOR = 'var(--chart-muted)'

// What each abbreviated period stands for, as the reports' own buttons say it.
const RANGE_HINT_KEYS: Partial<Record<PortfolioRangeKey, string>> = {
  '3m': 'reports.rangeHintLast3m',
  '6m': 'reports.rangeHintLast6m',
  ytd: 'reports.rangeHintYtd',
  '1y': 'reports.rangeHintLast12m',
  '3y': 'reports.rangeHintLast3y',
  '5y': 'reports.rangeHintLast5y',
}

interface Row {
  key: string
  name: string
  note: string[]
  sold: boolean
  net: number
  color: string
}

interface Series {
  key: string
  name: string
  color: string
  /** The month's net this series draws. */
  of: (month: AssetIncomeSummary['months'][number]) => number
}

function SegmentButton({ active, className, ...props }: ComponentProps<'button'> & { active: boolean }) {
  return (
    <button
      type="button"
      aria-pressed={active}
      {...props}
      className={cn(
        'min-h-11 whitespace-nowrap rounded-md px-3 text-xs font-semibold transition-colors outline-none focus-visible:ring-2 focus-visible:ring-ring sm:min-h-9',
        active ? 'bg-card text-foreground shadow-sm' : 'text-muted-foreground hover:bg-card/60 hover:text-foreground',
        className,
      )}
    />
  )
}

/** Income the holdings paid: per month, and by holding or by type (#2457). */
export function AssetIncomeTab({
  workspaceId,
  assetGroupIds,
  currency,
  range,
  onRangeChange,
  startDate,
  canWrite,
}: {
  workspaceId: string
  /** The active collection's wallets; null when there is none. */
  assetGroupIds: string[] | null
  currency: string
  range: PortfolioRangeKey
  onRangeChange: (range: PortfolioRangeKey) => void
  /** First day of the period; undefined for all of it. */
  startDate: string | undefined
  canWrite: boolean
}) {
  const { t } = useTranslation()
  const locale = useDisplayLocale()
  const dateLocale = useDateLocale()
  const { mask, privacyMode } = usePrivacyMode()
  const [breakdown, setBreakdown] = useState<Breakdown>('holding')

  // A collection with no wallets has no holdings, so there is nothing to ask.
  const noWallets = assetGroupIds != null && assetGroupIds.length === 0
  const { data: loaded, isError, isPlaceholderData, refetch } = useQuery({
    // Under 'asset-incomes', which every change to a payout or its credit refreshes.
    queryKey: ['asset-incomes', 'summary', workspaceId, currency, startDate, assetGroupIds && [...assetGroupIds].sort()],
    queryFn: () => assetsApi.incomeSummary({ startDate, assetGroupIds, workspaceId }),
    enabled: !noWallets,
    placeholderData: keepPreviousData,
  })
  const data = noWallets ? undefined : loaded

  // Both speak of the period asked for, never of the one still on screen.
  const leftOut = (!isPlaceholderData && data?.unconverted_currencies) || []
  const waiting = !noWallets && (!data || (isPlaceholderData && data.by_holding.length === 0))

  const money = (value: string | number, code = data?.currency ?? currency) =>
    mask(formatCurrency(Number(value), code, locale))

  const holdings = data?.by_holding ?? []
  const types = data?.by_type ?? []
  const rows: Row[] =
    breakdown === 'holding'
      ? holdings.map((holding, index) => {
          const label = getAssetLabel({ ...holding, name: holding.asset_name, type: holding.asset_type })
          return {
            key: holding.asset_id,
            name: label.primary,
            note: [
              ...(label.secondary ? [label.secondary] : []),
              // What the holding itself shows as received, before conversion.
              ...holding.recorded
                .filter((part) => part.currency !== data?.currency)
                .map((part) => money(part.net, part.currency)),
              ...(Number(holding.tax_withheld) > 0
                ? [t('assetIncome.taxShort', { amount: money(holding.tax_withheld) })]
                : []),
            ],
            sold: holding.is_sold,
            net: Number(holding.net),
            color: index < MAX_HOLDING_SERIES ? CHART_COLORS[index] : OTHER_COLOR,
          }
        })
      : types.map((type, index) => ({
          key: type.income_type,
          name: t(`assetIncome.types.${type.income_type}`),
          note:
            Number(type.tax_withheld) > 0
              ? [t('assetIncome.taxShort', { amount: money(type.tax_withheld) })]
              : [],
          sold: false,
          net: Number(type.net),
          color: CHART_COLORS[index],
        }))

  const ownColor = breakdown === 'holding' ? rows.slice(0, MAX_HOLDING_SERIES) : rows
  const rest = rows.slice(ownColor.length)
  const netOf = (month: AssetIncomeSummary['months'][number], key: string) =>
    Number((breakdown === 'holding' ? month.by_holding : (month.by_type as Record<string, string>))[key] ?? 0)
  const series: Series[] = ownColor.map(({ key, name, color }) => ({
    key,
    name,
    color,
    of: (month) => netOf(month, key),
  }))
  if (rest.length > 0) {
    series.push({
      key: OTHER_KEY,
      name: t('reports.other'),
      color: OTHER_COLOR,
      of: (month) => rest.reduce((sum, row) => sum + netOf(month, row.key), 0),
    })
  }
  const months = data?.months ?? []
  const chartData = months.map((month) => ({
    label: formatShortMonth(month.month, dateLocale),
    net: Number(month.net),
    ...Object.fromEntries(series.map((item) => [item.key, item.of(month)])),
  }))
  const largest = rows[0]?.net ?? 0

  return (
    <section
      className="min-w-0 overflow-hidden rounded-xl border border-border bg-card shadow-sm"
      aria-label={t('assetIncome.sectionTitle')}
      data-testid="asset-income-tab"
    >
      <div className="flex flex-col gap-5 p-4 sm:p-6 lg:flex-row lg:items-start lg:justify-between">
        {data ? (
          <dl className={cn('flex flex-wrap gap-x-8 gap-y-3 transition-opacity', isPlaceholderData && 'opacity-60')}>
            <div className="w-full sm:w-auto">
              <dt className="text-xs text-muted-foreground">{t('assetIncome.net')}</dt>
              <dd className="text-2xl font-bold tabular-nums text-foreground">{money(data.net)}</dd>
            </div>
            <div>
              <dt className="text-xs text-muted-foreground">{t('assetIncome.grossIn', { currency: data.currency })}</dt>
              <dd className="text-sm font-semibold tabular-nums text-foreground sm:mt-2">{money(data.gross)}</dd>
            </div>
            <div>
              <dt className="text-xs text-muted-foreground">{t('assetIncome.taxIn', { currency: data.currency })}</dt>
              <dd className="text-sm font-semibold tabular-nums text-foreground sm:mt-2">{money(data.tax_withheld)}</dd>
            </div>
          </dl>
        ) : (
          <div className="h-12" />
        )}
        {/* As on Performance: wraps four to a row on a phone, 44 px each. */}
        <div
          role="group"
          aria-label={t('assets.performancePeriod')}
          className="flex shrink-0 flex-wrap gap-1 rounded-lg bg-muted/60 p-1"
        >
          {PORTFOLIO_RANGE_OPTIONS.map((option) => {
            const hint = RANGE_HINT_KEYS[option.key]
            const button = (
              <SegmentButton
                key={option.key}
                active={range === option.key}
                onClick={() => onRangeChange(option.key)}
                className="grow basis-[calc(25%-0.25rem)] px-2 sm:grow-0 sm:basis-auto sm:px-3"
              >
                {t(option.labelKey)}
              </SegmentButton>
            )
            return hint ? <Hint key={option.key} label={t(hint)}>{button}</Hint> : button
          })}
        </div>
      </div>

      {leftOut.length > 0 && (
        <div
          role="status"
          className="mx-4 mb-4 flex items-start gap-2 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2.5 text-xs text-amber-800 sm:mx-6 dark:border-amber-900/50 dark:bg-amber-950/30 dark:text-amber-200"
        >
          <AlertTriangle size={14} className="mt-0.5 shrink-0" aria-hidden="true" />
          <span>{t('assetIncome.fxRateMissing', { currencies: leftOut.join(', ') })}</span>
        </div>
      )}

      {isError && !data ? (
        <div className="p-4 pt-0 sm:p-6 sm:pt-0">
          <LoadFailed message={t('assetIncome.summaryLoadFailed')} onRetry={() => void refetch()} />
        </div>
      ) : waiting ? (
        <div className="space-y-3 p-4 pt-0 sm:p-6 sm:pt-0" data-testid="asset-income-loading">
          <Skeleton className="h-64 w-full rounded-lg" />
          <Skeleton className="h-12 w-full rounded-lg" />
        </div>
      ) : rows.length === 0 ? leftOut.length > 0 ? null : (
        <div className="flex flex-col items-center gap-2 border-t border-border px-4 py-12 text-center">
          <Coins size={24} className="text-muted-foreground" aria-hidden="true" />
          <p className="text-sm font-medium text-foreground">{t('assetIncome.nonePeriod')}</p>
          {canWrite && <p className="max-w-md text-xs text-muted-foreground">{t('assetIncome.noneHint')}</p>}
        </div>
      ) : (
        <div className={cn('border-t border-border transition-opacity', isPlaceholderData && 'opacity-60')}>
          <div className="flex flex-wrap items-center justify-between gap-3 px-4 pt-4 sm:px-6">
            <h2 className="text-sm font-semibold text-foreground">{t('assetIncome.monthlyNet')}</h2>
            <div
              role="group"
              aria-label={t('assetIncome.breakdown')}
              className="flex gap-1 rounded-lg bg-muted/60 p-1"
            >
              <SegmentButton active={breakdown === 'holding'} onClick={() => setBreakdown('holding')}>
                {t('assetIncome.byHolding')}
              </SegmentButton>
              <SegmentButton active={breakdown === 'type'} onClick={() => setBreakdown('type')}>
                {t('assetIncome.byType')}
              </SegmentButton>
            </div>
          </div>
          <div className="px-1 pt-4" style={{ height: 280 }}>
            <ResponsiveContainer width="100%" height="100%">
              <BarChart data={chartData} margin={{ top: 8, right: 16, left: 0, bottom: 0 }}>
                <XAxis
                  dataKey="label"
                  tick={{ fontSize: 10, fill: 'var(--muted-foreground)' }}
                  axisLine={false}
                  tickLine={false}
                  interval="preserveStartEnd"
                  minTickGap={12}
                />
                <YAxis
                  tickFormatter={(value: number) => {
                    if (privacyMode) return ''
                    return value === 0 ? '0' : formatCompactCurrency(value, data?.currency, locale)
                  }}
                  tick={{ fontSize: 10, fill: 'var(--muted-foreground)' }}
                  axisLine={false}
                  tickLine={false}
                  width={64}
                  tickCount={5}
                />
                <Tooltip
                  cursor={{ fill: 'var(--muted)', stroke: 'none' }}
                  content={({ active, payload, label }) => {
                    const items = (payload ?? []).filter((item) => Number(item.value) > 0)
                    if (!active || items.length === 0) return null
                    return (
                      <div className="rounded-xl border border-border bg-card px-3 py-2 text-xs text-foreground shadow-md">
                        <p className="mb-1 flex justify-between gap-4 font-medium">
                          <span>{label}</span>
                          <span className="tabular-nums">{money(items[0].payload.net)}</span>
                        </p>
                        {items.map((item) => (
                          <p key={String(item.dataKey)} className="flex items-center gap-2">
                            <span aria-hidden className="size-2 shrink-0 rounded-full" style={{ backgroundColor: item.color }} />
                            <span className="flex-1">{item.name}</span>
                            <span className="ps-4 tabular-nums">{money(Number(item.value))}</span>
                          </p>
                        ))}
                      </div>
                    )
                  }}
                />
                {series.map((item) => (
                  <Bar
                    key={item.key}
                    dataKey={item.key}
                    name={item.name}
                    stackId="income"
                    fill={item.color}
                    maxBarSize={32}
                  />
                ))}
              </BarChart>
            </ResponsiveContainer>
          </div>
          {/* The rows carry the chart's colors, so they are its legend too. */}
          <ul className="flex flex-col gap-4 p-4 sm:p-6">
            {rows.map((row) => (
              <li key={row.key}>
                <div className="flex items-baseline gap-2">
                  <span className="min-w-0 truncate text-sm font-medium text-foreground">{row.name}</span>
                  {row.sold && (
                    <span className="shrink-0 rounded border border-border px-1.5 text-[10px] font-medium text-muted-foreground">
                      {t('assets.sold')}
                    </span>
                  )}
                  <span className="ms-auto shrink-0 text-sm font-semibold tabular-nums text-foreground">{money(row.net)}</span>
                </div>
                {row.note.length > 0 && (
                  <p className="text-xs tabular-nums text-muted-foreground">{row.note.join(' · ')}</p>
                )}
                <div aria-hidden className="mt-1.5 h-1.5 overflow-hidden rounded-full bg-muted">
                  <div
                    className="h-full min-w-0.5 rounded-full"
                    style={{ width: `${largest > 0 ? (row.net / largest) * 100 : 0}%`, backgroundColor: row.color }}
                  />
                </div>
              </li>
            ))}
          </ul>
        </div>
      )}
    </section>
  )
}
