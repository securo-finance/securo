import React, { useMemo } from 'react'
import { useTranslation } from 'react-i18next'
import {
  ResponsiveContainer,
  ComposedChart,
  Area,
  Bar,
  Cell,
  XAxis,
  YAxis,
  Tooltip,
} from 'recharts'
import { Plus, TrendingUp, AlertTriangle, CheckCircle2 } from 'lucide-react'
import { Skeleton } from '@/components/ui/skeleton'
import { Button } from '@/components/ui/button'
import { usePrivacyMode } from '@/hooks/use-privacy-mode'
import { useDisplayLocale } from '@/hooks/use-display-locale'
import { useAuth } from '@/contexts/auth-context'
import { formatCurrency } from '@/lib/format'
import type { BudgetCategoryTrendResponse, TrendPeriodMonths } from '@/types'

interface BudgetCategoryTrendProps {
  categoryId: string
  categoryName: string
  categoryColor?: string
  trendData?: BudgetCategoryTrendResponse
  isLoading?: boolean
  selectedMonths: TrendPeriodMonths
  onSelectMonths: (months: TrendPeriodMonths) => void
  onMonthClick?: (month: string) => void
  onSetBudgetFromAverage?: (categoryId: string, averageAmount: number) => void
  canWrite?: boolean
}

export const BudgetCategoryTrend: React.FC<BudgetCategoryTrendProps> = ({
  categoryId,
  categoryColor = '#6B7280',
  trendData,
  isLoading = false,
  selectedMonths,
  onSelectMonths,
  onMonthClick,
  onSetBudgetFromAverage,
  canWrite = false,
}) => {
  const { t } = useTranslation()
  const { mask, privacyMode } = usePrivacyMode()
  const { user } = useAuth()
  const locale = useDisplayLocale()
  const userCurrency = user?.preferences?.currency_display ?? 'USD'

  const gradId = `grad-trend-${React.useId()}`

  const hasProjection = useMemo(() => {
    return trendData?.points?.some(
      (p) => p.is_current_month && Number(p.projected_amount ?? 0) > Number(p.actual_amount ?? 0)
    ) ?? false
  }, [trendData?.points])

  const chartData = useMemo(() => {
    if (!trendData?.points) return []
    const fmt = new Intl.DateTimeFormat(locale, { month: 'short', year: '2-digit' })

    return trendData.points.map((p) => {
      let label = p.month_label
      try {
        const [y, m] = p.month.split('-').map(Number)
        label = fmt.format(new Date(y, m - 1, 1))
      } catch {
        // fallback to server label
      }

      const actualNum = Number(p.actual_amount ?? 0)
      const projectedNum = Number(p.projected_amount ?? 0)
      const budgetNum = p.budget_amount !== null && p.budget_amount !== undefined ? Number(p.budget_amount) : null
      const isCurrentAndProjected = p.is_current_month && projectedNum > actualNum

      return {
        month: p.month,
        label,
        actual: actualNum,
        budget: budgetNum !== null ? budgetNum : undefined,
        budgetBar: budgetNum,
        projectedBar: isCurrentAndProjected ? projectedNum : null,
        projectedAmount: projectedNum,
        difference: p.difference !== null && p.difference !== undefined ? Number(p.difference) : undefined,
        percentage: p.percentage_used !== null && p.percentage_used !== undefined ? Number(p.percentage_used) : undefined,
        isCurrent: p.is_current_month,
        isExceeded: p.is_exceeded,
      }
    })
  }, [trendData, locale])

  const peakMonthFormatted = useMemo(() => {
    if (!trendData?.summary?.highest_month) return null
    try {
      const [y, m] = trendData.summary.highest_month.month.split('-').map(Number)
      return new Intl.DateTimeFormat(locale, { month: 'short', year: '2-digit' }).format(new Date(y, m - 1, 1))
    } catch {
      return trendData.summary.highest_month.month
    }
  }, [trendData, locale])

  const hasBudget = trendData?.summary.total_budget !== null && trendData?.summary.total_budget !== undefined
  const avgActual = Number(trendData?.summary.average_actual ?? 0)
  const budgetedPoints = useMemo(() => {
    return trendData?.points.filter(
      (point) => point.budget_amount !== null && point.budget_amount !== undefined
    ) ?? []
  }, [trendData?.points])

  const withinCount = budgetedPoints.filter((point) => !point.is_exceeded).length
  const complianceTotal = budgetedPoints.length

  return (
    <div className="p-4 sm:p-5 bg-muted/20 border-t border-border/60">
      {/* Header with period switchers and quick badges */}
      <div className="flex flex-wrap items-center justify-between gap-3 mb-4">
        <div className="flex items-center gap-2">
          <TrendingUp className="size-4 text-muted-foreground" />
          <span className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">
            {t('budgets.trend.title', 'Category Evolution')}
          </span>
        </div>

        {/* Period Selector Pills */}
        <div className="flex flex-wrap items-center rounded-lg border border-border bg-background p-0.5">
          {([3, 6, 12] as const).map((months) => {
            const isSelected = selectedMonths === months
            return (
              <button
                key={months}
                type="button"
                aria-pressed={isSelected}
                onClick={() => onSelectMonths(months)}
                className={`px-2.5 py-1 text-xs font-medium rounded-md transition-colors cursor-pointer ${
                  isSelected
                    ? 'bg-primary text-primary-foreground font-semibold shadow-xs'
                    : 'text-muted-foreground hover:bg-accent hover:text-foreground'
                }`}
              >
                {t(`budgets.trend.range${months}m`, `${months}M`)}
              </button>
            )
          })}
        </div>
      </div>

      {isLoading ? (
        <div className="space-y-3">
          <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
            {Array.from({ length: 4 }).map((_, i) => (
              <Skeleton key={i} className="h-14 w-full rounded-lg" />
            ))}
          </div>
          <Skeleton className="w-full rounded-lg" style={{ height: 160 }} />
        </div>
      ) : trendData && (trendData.points?.length ?? 0) > 0 ? (
        <div>
          {/* Summary Metric Cards */}
          <div className="grid grid-cols-2 sm:grid-cols-4 gap-3 mb-4">
            <div className="bg-card rounded-lg border border-border/60 p-3 shadow-2xs">
              <span className="text-[11px] text-muted-foreground block mb-0.5">
                {t('budgets.trend.averageMonthly', 'Monthly Average')}
              </span>
              <span className="text-sm font-semibold font-mono tabular-nums text-foreground">
                {mask(formatCurrency(avgActual, userCurrency, locale))}
              </span>
            </div>

            <div className="bg-card rounded-lg border border-border/60 p-3 shadow-2xs">
              <span className="text-[11px] text-muted-foreground block mb-0.5">
                {t('budgets.trend.totalSpent', 'Total in Period')}
              </span>
              <span className="text-sm font-semibold font-mono tabular-nums text-foreground">
                {mask(formatCurrency(trendData.summary.total_actual, userCurrency, locale))}
              </span>
            </div>

            {hasBudget ? (
              <div className="bg-card rounded-lg border border-border/60 p-3 shadow-2xs">
                <span className="text-[11px] text-muted-foreground block mb-0.5">
                  {t('budgets.trend.targetBudget', 'Target Budget')}
                </span>
                <div className="flex items-center gap-1.5 text-xs font-medium text-foreground">
                  {trendData.summary.months_exceeded === 0 ? (
                    <CheckCircle2 className="size-3.5 text-emerald-700 dark:text-emerald-400 shrink-0" />
                  ) : (
                    <AlertTriangle className="size-3.5 text-rose-700 dark:text-rose-400 shrink-0" />
                  )}
                  <span>
                    {t('budgets.trend.complianceRate', 'Within budget in {{within}} of {{total}} months', {
                      within: withinCount,
                      total: complianceTotal,
                    })}
                  </span>
                </div>
              </div>
            ) : (
              <div className="bg-card rounded-lg border border-border/60 p-3 shadow-2xs">
                <span className="text-[11px] text-muted-foreground block mb-0.5">
                  {t('budgets.planned', 'Budget Target')}
                </span>
                <span className="text-xs text-muted-foreground italic">
                  {t('budgets.statusUnbudgeted', 'Not budgeted')}
                </span>
              </div>
            )}

            {trendData.summary.highest_month ? (
              <div className="bg-card rounded-lg border border-border/60 p-3 shadow-2xs">
                <span className="text-[11px] text-muted-foreground block mb-0.5">
                  {t('budgets.trend.peakMonth', 'Peak Month')} ({peakMonthFormatted})
                </span>
                <span className="text-sm font-semibold font-mono tabular-nums text-rose-700 dark:text-rose-400">
                  {mask(formatCurrency(trendData.summary.highest_month.amount, userCurrency, locale))}
                </span>
              </div>
            ) : (
              <div className="bg-card rounded-lg border border-border/60 p-3 shadow-2xs">
                <span className="text-[11px] text-muted-foreground block mb-0.5">
                  {t('budgets.trend.peakMonth', 'Peak Month')}
                </span>
                <span className="text-xs text-muted-foreground">—</span>
              </div>
            )}
          </div>

          {/* Action trigger for Unbudgeted category */}
          {!hasBudget && avgActual > 0 && canWrite && onSetBudgetFromAverage && (
            <div className="mb-4 p-3 rounded-lg border border-primary/20 bg-primary/5 flex flex-wrap items-center justify-between gap-2">
              <div className="text-xs text-foreground">
                <span className="font-semibold">{t('budgets.unbudgetedExpenses', 'Expenses without Budget')}:</span>{' '}
                {t('budgets.unbudgetedSubtitle', 'Define a monthly limit based on your historical spending.')}
              </div>
              <Button
                size="sm"
                variant="outline"
                className="h-auto min-h-11 w-full min-w-0 max-w-full whitespace-normal text-xs font-semibold sm:w-auto sm:min-h-7 sm:py-1"
                onClick={() => onSetBudgetFromAverage(categoryId, avgActual)}
              >
                <Plus size={14} />
                <span className="min-w-0 wrap-anywhere">
                  {t('budgets.trend.setBudgetFromAverage', 'Set budget based on average ({{amount}})', {
                    amount: mask(formatCurrency(avgActual, userCurrency, locale)),
                  })}
                </span>
              </Button>
            </div>
          )}

          {/* Sparkline Evolution Chart */}
          <div className="w-full bg-card rounded-lg border border-border/60 p-3 shadow-2xs">
            <div className="flex items-center justify-between text-[11px] text-muted-foreground mb-2 px-1">
              {onMonthClick ? (
                <span className="italic">{t('budgets.trend.drillDownHint', 'Click on any month to audit transactions')}</span>
              ) : (
                <span />
              )}
              <div className="flex items-center gap-3">
                <div className="flex items-center gap-1.5">
                  <div className="w-2.5 h-2.5 rounded-full" style={{ backgroundColor: categoryColor }} />
                  <span>{t('budgets.realized', 'Realized')}</span>
                </div>
                {hasProjection && (
                  <div className="flex items-center gap-1.5">
                    <div
                      className="w-3 h-3 rounded-xs border border-dashed"
                      style={{ borderColor: categoryColor, backgroundColor: `${categoryColor}25` }}
                    />
                    <span>{t('budgets.trend.projectedSpending', 'Forecast')}</span>
                  </div>
                )}
                {hasBudget && (
                  <div className="flex items-center gap-1.5">
                    <div className="w-3 h-3 rounded-xs bg-foreground/10 border border-foreground/15" />
                    <span>{t('budgets.planned', 'Budget Target')}</span>
                  </div>
                )}
              </div>
            </div>

            <div className="w-full" style={{ width: '100%', height: 160, minHeight: 160 }}>
              <ResponsiveContainer width="100%" height={160} minWidth={0}>
                <ComposedChart
                  data={chartData}
                  margin={{ top: 8, right: 36, left: 36, bottom: 0 }}
                  className={onMonthClick ? 'cursor-pointer' : undefined}
                  onClick={(state) => {
                    if (state.activeTooltipIndex == null) return
                    const month = chartData[Number(state.activeTooltipIndex)]?.month
                    if (month && onMonthClick) {
                      onMonthClick(month)
                    }
                  }}
                >
                  <defs>
                    <linearGradient id={gradId} x1="0" y1="0" x2="0" y2="1">
                      <stop offset="5%" stopColor={categoryColor} stopOpacity={0.35} />
                      <stop offset="95%" stopColor={categoryColor} stopOpacity={0.02} />
                    </linearGradient>
                  </defs>

                  <XAxis
                    dataKey="label"
                    interval="preserveStartEnd"
                    axisLine={false}
                    tickLine={false}
                    tick={(props) => {
                      const { x, y, payload } = props
                      const monthData = chartData[payload.index] ?? chartData.find((d) => d.label === payload.value)
                      if (!monthData) return null
                      return (
                        <g transform={`translate(${x},${y})`}>
                          <text
                            x={0}
                            y={0}
                            dy={12}
                            textAnchor="middle"
                            fontSize={10}
                            fill="var(--muted-foreground)"
                            role={onMonthClick ? 'button' : undefined}
                            tabIndex={onMonthClick ? 0 : undefined}
                            aria-label={onMonthClick ? `${t('budgets.trend.auditMonth', 'Audit month')}: ${payload.value}` : undefined}
                            className={onMonthClick ? 'cursor-pointer hover:fill-foreground hover:font-medium transition-colors focus:outline-none' : undefined}
                            onClick={(e) => {
                              e.stopPropagation()
                              if (monthData.month && onMonthClick) {
                                onMonthClick(monthData.month)
                              }
                            }}
                            onKeyDown={(e) => {
                              if ((e.key === 'Enter' || e.key === ' ') && onMonthClick) {
                                e.preventDefault()
                                e.stopPropagation()
                                onMonthClick(monthData.month)
                              }
                            }}
                          >
                            {payload.value}
                          </text>
                        </g>
                      )
                    }}
                  />

                  <YAxis hide domain={[0, 'auto']} />

                  <Tooltip
                    content={({ active, payload }) => {
                      if (!active || !payload || payload.length === 0) return null
                      const p = payload[0]?.payload
                      if (!p) return null

                      return (
                        <div className="rounded-lg border border-border bg-card p-2.5 shadow-md text-xs font-mono text-foreground space-y-1">
                          <p className="font-sans font-semibold text-xs text-muted-foreground border-b border-border pb-1">
                            {p.label} {p.isCurrent && `(${t('reports.today', 'Current')})`}
                          </p>
                          <div className="flex justify-between gap-4">
                            <span className="text-muted-foreground">{t('budgets.realized', 'Realized')}:</span>
                            <span className="font-semibold text-foreground">
                              {privacyMode ? '•••' : formatCurrency(p.actual, userCurrency, locale)}
                            </span>
                          </div>
                          {p.isCurrent && p.projectedAmount > p.actual && (
                            <div className="flex justify-between gap-4 text-muted-foreground">
                              <span>{t('budgets.trend.projectedSpending', 'Forecast')}:</span>
                              <span>{privacyMode ? '•••' : formatCurrency(p.projectedAmount, userCurrency, locale)}</span>
                            </div>
                          )}
                          {p.budget !== undefined && (
                            <div className="flex justify-between gap-4">
                              <span className="text-muted-foreground">{t('budgets.planned', 'Budget')}:</span>
                              <span>{privacyMode ? '•••' : formatCurrency(p.budget, userCurrency, locale)}</span>
                            </div>
                          )}
                          {hasBudget && p.difference !== null && p.difference !== undefined && (
                            <div className={`flex justify-between gap-4 font-semibold ${p.difference < 0 ? 'text-rose-700 dark:text-rose-400' : 'text-emerald-700 dark:text-emerald-400'}`}>
                              <span>{t('budgets.difference', 'Difference')}:</span>
                              <span>
                                {p.difference < 0 ? '-' : '+'}
                                {privacyMode ? '•••' : formatCurrency(Math.abs(p.difference), userCurrency, locale)}
                              </span>
                            </div>
                          )}
                        </div>
                      )
                    }}
                  />

                  {/* Pillar Bar for Budget (Previsto) with smooth soft fill and no dashed border */}
                  {hasBudget && (
                    <Bar
                      dataKey="budgetBar"
                      maxBarSize={34}
                      radius={[6, 6, 0, 0]}
                      isAnimationActive={false}
                    >
                      {chartData.map((entry) => (
                        <Cell
                          key={`cell-budget-${entry.month}`}
                          fill={entry.budgetBar ? 'var(--foreground)' : 'transparent'}
                          fillOpacity={entry.budgetBar ? 0.05 : 0}
                          stroke="none"
                        />
                      ))}
                    </Bar>
                  )}

                  {/* Shaded area for actual expenditure */}
                  <Area
                    type="monotone"
                    dataKey="actual"
                    stroke={categoryColor}
                    strokeWidth={2}
                    fill={`url(#${gradId})`}
                    isAnimationActive={false}
                    dot={(props) => {
                      const { cx, cy, payload } = props
                      if (cx === undefined || cy === undefined) return null
                      const isExceeded = payload?.isExceeded
                      return (
                        <circle
                          key={`dot-${payload?.month}`}
                          cx={cx}
                          cy={cy}
                          r={isExceeded ? 3.5 : 2.5}
                          fill={isExceeded ? '#EF4444' : categoryColor}
                          stroke="#ffffff"
                          strokeWidth={1.5}
                        />
                      )
                    }}
                    activeDot={{ r: 4.5, fill: categoryColor, stroke: '#ffffff', strokeWidth: 2 }}
                  />
                </ComposedChart>
              </ResponsiveContainer>
            </div>
          </div>
        </div>
      ) : (
        <div className="py-6 text-center text-xs text-muted-foreground">
          {t('budgets.trend.noHistoricalData', 'No historical data available for this category.')}
        </div>
      )}
    </div>
  )
}
