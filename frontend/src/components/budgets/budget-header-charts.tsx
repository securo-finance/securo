import React, { useState, useMemo } from 'react'
import { useTranslation } from 'react-i18next'
import {
  ResponsiveContainer,
  ComposedChart,
  AreaChart,
  Area,
  Bar,
  Line,
  Cell,
  XAxis,
  YAxis,
  Tooltip,
  ReferenceLine,
  PieChart,
  Pie,
} from 'recharts'
import {
  Activity,
  BarChart3,
  PieChart as PieIcon,
  AlertTriangle,
  CheckCircle2,
} from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Skeleton } from '@/components/ui/skeleton'
import { usePrivacyMode } from '@/hooks/use-privacy-mode'
import { useDisplayLocale } from '@/hooks/use-display-locale'
import { useAuth } from '@/contexts/auth-context'
import { formatCurrency } from '@/lib/format'
import type { BudgetHeaderAnalyticsResponse, TrendPeriodMonths } from '@/types'

export type BudgetHeaderTab = 'burnup' | 'trend' | 'composition'

interface BudgetHeaderChartsProps {
  data?: BudgetHeaderAnalyticsResponse
  isLoading?: boolean
  selectedMonths: TrendPeriodMonths
  onSelectMonths: (months: TrendPeriodMonths) => void
  onMonthSelect?: (monthStr: string) => void
  onCategorySelect?: (categoryId: string | null) => void
}

function formatCompact(value: number, currency = 'USD', locale = 'en-US'): string {
  if (value === 0) return '0'
  try {
    return new Intl.NumberFormat(locale, {
      style: 'currency',
      currency,
      notation: 'compact',
      maximumFractionDigits: 1,
    }).format(value)
  } catch {
    return `${value}`
  }
}

export const BudgetHeaderCharts: React.FC<BudgetHeaderChartsProps> = ({
  data,
  isLoading = false,
  selectedMonths,
  onSelectMonths,
  onMonthSelect,
  onCategorySelect,
}) => {
  const { t } = useTranslation()
  const { mask, privacyMode } = usePrivacyMode()
  const { user } = useAuth()
  const locale = useDisplayLocale()
  const shareFormat = new Intl.NumberFormat(locale, { maximumFractionDigits: 1 })
  const userCurrency = user?.preferences?.currency_display ?? 'USD'

  const [groupUnplanned, setGroupUnplanned] = useState(false)
  const [alphabetical, setAlphabetical] = useState(false)
  const [activeTab, setActiveTab] = useState<BudgetHeaderTab>('burnup')

  // Run-rate projection metrics for Burn-up
  const burnupMetrics = useMemo(() => {
    if (!data?.daily_burnup || data.daily_burnup.length === 0) return null

    const points = data.daily_burnup
    const lastPastPoint = [...points].reverse().find((p) => !p.is_future) ?? points[0]
    const lastProjectedPoint = points[points.length - 1]

    const totalBudget = Number(lastPastPoint.budget_limit) || 0
    const actualSpent =
      Number(lastPastPoint.cumulative_budgeted_actual ?? 0) +
      Number(lastPastPoint.cumulative_unbudgeted_actual ?? 0)
    const projectedEnd =
      lastProjectedPoint.projected_actual !== null && lastProjectedPoint.projected_actual !== undefined
        ? Number(lastProjectedPoint.projected_actual)
        : actualSpent

    const exceeds = totalBudget > 0 && projectedEnd > totalBudget
    const diff = Math.abs(projectedEnd - totalBudget)

    const pastDaysCount = points.filter((p) => !p.is_future).length
    const dailyPace = pastDaysCount > 0 ? actualSpent / pastDaysCount : 0

    return {
      totalBudget,
      actualSpent,
      projectedEnd,
      exceeds,
      diff,
      dailyPace,
    }
  }, [data])

  // Identify whether displayed month has future days (current active month)
  const isCurrentMonth = useMemo(() => {
    return data?.daily_burnup?.some((p) => p.is_future) ?? false
  }, [data])

  const todayDay = useMemo(() => {
    if (!isCurrentMonth || !data?.daily_burnup) return null
    const pastPoints = data.daily_burnup.filter((p) => !p.is_future)
    return pastPoints.length > 0 ? pastPoints[pastPoints.length - 1].day : null
  }, [data, isCurrentMonth])

  // Formatted data for Daily Burn-up (Stacked Area with Total Realized)
  const burnupData = useMemo(() => {
    if (!data?.daily_burnup) return []
    return data.daily_burnup.map((p) => {
      const isPast = !p.is_future
      const isToday = p.day === todayDay
      const budgetedActual =
        isPast && p.cumulative_budgeted_actual !== null && p.cumulative_budgeted_actual !== undefined
          ? Number(p.cumulative_budgeted_actual)
          : null
      const unbudgetedActual =
        isPast && p.cumulative_unbudgeted_actual !== null && p.cumulative_unbudgeted_actual !== undefined
          ? Number(p.cumulative_unbudgeted_actual)
          : null
      const totalActual =
        isPast && (budgetedActual !== null || unbudgetedActual !== null)
          ? (budgetedActual ?? 0) + (unbudgetedActual ?? 0)
          : null

      return {
        ...p,
        budget_limit: Number(p.budget_limit) || 0,
        cumulative_budgeted_actual: budgetedActual,
        cumulative_unbudgeted_actual: unbudgetedActual,
        total_actual: totalActual,
        is_today: isToday,
        projected_actual:
          p.projected_actual !== null && p.projected_actual !== undefined
            ? Number(p.projected_actual)
            : null,
      }
    })
  }, [data, todayDay])

  // Formatted data for Historical Trend
  const trendData = useMemo(() => {
    if (!data?.historical_trend) return []
    const fmt = new Intl.DateTimeFormat(locale, { month: 'short', year: '2-digit' })

    return data.historical_trend.map((m) => {
      let label = m.month_label
      try {
        const [y, mo] = m.month.split('-').map(Number)
        label = fmt.format(new Date(y, mo - 1, 1))
      } catch {
        // fallback
      }
      const budgeted = Number(m.total_budgeted) || 0
      const budgetedActual = Number(m.total_actual) || 0
      const unbudgetedActual = Number(m.total_unbudgeted) || 0
      const totalSpent = budgetedActual + unbudgetedActual
      const isExceeded = budgeted > 0 && totalSpent > budgeted
      const diff = budgeted > 0 ? budgeted - totalSpent : null

      return {
        ...m,
        total_budgeted: budgeted,
        budgeted_actual: budgetedActual,
        unbudgeted_actual: unbudgetedActual,
        total_actual: budgetedActual,
        total_unbudgeted: unbudgetedActual,
        total_spent: totalSpent,
        is_exceeded: isExceeded,
        diff,
        displayLabel: label,
      }
    })
  }, [data, locale])

  // Summary metrics for Historical Trend
  const trendMetrics = useMemo(() => {
    if (!trendData || trendData.length === 0) return null

    const totalRealizedPeriod = trendData.reduce((acc, curr) => acc + curr.total_spent, 0)
    const avgMonthlySpent = trendData.length > 0 ? totalRealizedPeriod / trendData.length : 0

    const budgetedMonths = trendData.filter((m) => m.total_budgeted > 0)
    const withinCount = budgetedMonths.filter((m) => !m.is_exceeded).length
    const totalWithBudget = budgetedMonths.length
    const hasAnyExceeded = budgetedMonths.some((m) => m.is_exceeded)

    return {
      avgMonthlySpent,
      totalRealizedPeriod,
      withinCount,
      totalWithBudget,
      hasAnyExceeded,
    }
  }, [trendData])

  // Formatted data for Category Composition Donut
  const compositionData = useMemo(() => {
    if (!data?.category_composition) return []
    const rows = data.category_composition.map(c => ({
      ...c, amount: Number(c.amount), percentage: Number(c.percentage),
    }))
    const unplanned = rows.filter(row => row.is_unbudgeted)
    const result = groupUnplanned ? rows.filter(row => !row.is_unbudgeted) : rows
    if (groupUnplanned && unplanned.length) {
      const sum = (items: typeof rows) => items.reduce((n, row) => n + Math.round(row.amount * 100), 0)
      const cents = sum(unplanned)
      result.push({
        category_id: null, category_name: t('budgets.unbudgetedExpenses'), category_icon: 'alert-circle',
        category_color: '#f43f5e', is_unbudgeted: true, amount: cents / 100,
        percentage: Math.round(cents * 1000 / (sum(rows) || 1)) / 10,
      })
    }
    return result.sort((a, b) => alphabetical
      ? a.category_name.localeCompare(b.category_name, locale) : b.amount - a.amount)
  }, [data, groupUnplanned, alphabetical, locale, t])

  const totalCompositionAmount = useMemo(() => {
    return compositionData.reduce((acc, curr) => acc + curr.amount, 0)
  }, [compositionData])

  const topCategory = useMemo(() => {
    if (!compositionData || compositionData.length === 0) return null
    return compositionData.reduce((best, row) => row.amount > best.amount ? row : best)
  }, [compositionData])

  if (isLoading) {
    return (
      <div className="pt-6 border-t border-border mt-6">
        <div className="flex justify-between items-center mb-6">
          <Skeleton className="h-9 w-64 rounded-lg" />
          <Skeleton className="h-8 w-32 rounded-lg" />
        </div>
        <Skeleton className="h-56 w-full rounded-xl" />
      </div>
    )
  }

  if (!data) {
    return (
      <div className="pt-6 border-t border-border mt-6 text-center py-8 text-sm text-muted-foreground">
        {t('budgets.headerCharts.noData', 'Sem dados suficientes para os gráficos.')}
      </div>
    )
  }

  return (
    <div className="pt-6 border-t border-border mt-6">
      {/* Top Toolbar: Tabs and Controls */}
      <div className="flex flex-col sm:flex-row flex-wrap justify-between items-start sm:items-center gap-4 mb-6">
        {/* Segmented Tab Controls */}
        <div
          role="tablist"
          aria-label={t('budgets.headerCharts.dailyBurnup', 'Gráficos do Orçamento')}
          className="inline-flex flex-wrap p-1 bg-muted/60 dark:bg-muted/30 rounded-lg border border-border"
        >
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === 'burnup'}
            onClick={() => setActiveTab('burnup')}
            className={`flex items-center gap-2 px-3 py-1.5 text-xs font-medium rounded-md transition-all cursor-pointer ${
              activeTab === 'burnup'
                ? 'bg-foreground text-background shadow-sm hover:opacity-90'
                : 'text-muted-foreground hover:bg-accent hover:text-foreground'
            }`}
          >
            <Activity size={14} />
            {t('budgets.headerCharts.dailyBurnup', 'Ritmo Diário')}
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === 'trend'}
            onClick={() => setActiveTab('trend')}
            className={`flex items-center gap-2 px-3 py-1.5 text-xs font-medium rounded-md transition-all cursor-pointer ${
              activeTab === 'trend'
                ? 'bg-foreground text-background shadow-sm hover:opacity-90'
                : 'text-muted-foreground hover:bg-accent hover:text-foreground'
            }`}
          >
            <BarChart3 size={14} />
            {t('budgets.headerCharts.historicalTrend', 'Tendência Histórica')}
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === 'composition'}
            onClick={() => setActiveTab('composition')}
            className={`flex items-center gap-2 px-3 py-1.5 text-xs font-medium rounded-md transition-all cursor-pointer ${
              activeTab === 'composition'
                ? 'bg-foreground text-background shadow-sm hover:opacity-90'
                : 'text-muted-foreground hover:bg-accent hover:text-foreground'
            }`}
          >
            <PieIcon size={14} />
            {t('budgets.headerCharts.categoryComposition', 'Composição por Categoria')}
          </button>
        </div>

        {/* Right contextual action / badge */}
        {activeTab === 'trend' && (
          <div className="flex flex-wrap items-center gap-3 text-xs">
            {trendMetrics && (
              <span className="text-muted-foreground">
                {t('budgets.headerCharts.averageMonthlySpent', 'Média mensal realizada: {{amount}}', {
                  amount: mask(formatCurrency(trendMetrics.avgMonthlySpent, userCurrency, locale)),
                })}
              </span>
            )}
            {trendMetrics && trendMetrics.totalWithBudget > 0 && (
              <div
                className={`flex items-center gap-1.5 px-2.5 py-1 rounded-full font-medium ${
                  !trendMetrics.hasAnyExceeded
                    ? 'bg-emerald-500/10 text-emerald-700 dark:text-emerald-400 border border-emerald-500/20'
                    : 'bg-amber-500/10 text-amber-700 dark:text-amber-400 border border-amber-500/20'
                }`}
              >
                {!trendMetrics.hasAnyExceeded ? (
                  <>
                    <CheckCircle2 size={13} />
                    <span>
                      {t(
                        'budgets.headerCharts.complianceAllWithin',
                        'Dentro do teto em todos os {{total}} meses',
                        { total: trendMetrics.totalWithBudget }
                      )}
                    </span>
                  </>
                ) : (
                  <>
                    <AlertTriangle size={13} />
                    <span>
                      {t(
                        'budgets.headerCharts.complianceRate',
                        'Dentro do teto em {{within}} de {{total}} meses',
                        { within: trendMetrics.withinCount, total: trendMetrics.totalWithBudget }
                      )}
                    </span>
                  </>
                )}
              </div>
            )}
            <div className="flex items-center gap-1 bg-muted/50 dark:bg-muted/20 p-1 rounded-lg border border-border">
              {([3, 6, 12] as TrendPeriodMonths[]).map((period) => (
                <Button
                  key={period}
                  variant="ghost"
                  size="sm"
                  className={`h-7 px-2.5 text-xs rounded-md cursor-pointer transition-all ${
                    selectedMonths === period
                      ? 'bg-foreground text-background shadow-sm hover:opacity-90 font-semibold'
                      : 'text-muted-foreground hover:bg-accent hover:text-foreground'
                  }`}
                  onClick={() => onSelectMonths(period)}
                >
                  {t(`budgets.headerCharts.range${period}m`, `${period} Meses`)}
                </Button>
              ))}
            </div>
          </div>
        )}

        {activeTab === 'burnup' && burnupMetrics && (
          <div className="flex flex-wrap items-center gap-3 text-xs">
            <span className="text-muted-foreground">
              {t('budgets.headerCharts.currentRunRatePace', 'Ritmo diário médio: {{amount}}/dia', {
                amount: mask(formatCurrency(burnupMetrics.dailyPace, userCurrency, locale)),
              })}
            </span>
            {burnupMetrics.totalBudget > 0 && (
              <div
                className={`flex items-center gap-1.5 px-2.5 py-1 rounded-full font-medium ${
                  burnupMetrics.exceeds
                    ? 'bg-rose-500/10 text-rose-700 dark:text-rose-400 border border-rose-500/20'
                    : 'bg-emerald-500/10 text-emerald-700 dark:text-emerald-400 border border-emerald-500/20'
                }`}
              >
                {burnupMetrics.exceeds ? (
                  <>
                    <AlertTriangle size={13} />
                    {isCurrentMonth
                      ? t(
                          'budgets.headerCharts.projectedWarning',
                          'Risco de ultrapassar o orçamento em {{amount}}',
                          { amount: mask(formatCurrency(burnupMetrics.diff, userCurrency, locale)) }
                        )
                      : t(
                          'budgets.headerCharts.budgetExceeded',
                          'Orçamento ultrapassado em {{amount}}',
                          { amount: mask(formatCurrency(burnupMetrics.diff, userCurrency, locale)) }
                        )}
                  </>
                ) : (
                  <>
                    <CheckCircle2 size={13} />
                    {isCurrentMonth
                      ? t('budgets.headerCharts.projectedSafe', 'Projeção dentro do teto orçado')
                      : t('budgets.headerCharts.budgetSafe', 'Fechado dentro do teto orçado')}
                  </>
                )}
              </div>
            )}
          </div>
        )}

        {activeTab === 'composition' && topCategory && (
          <div className="text-xs text-muted-foreground">
            {t(
              'budgets.headerCharts.topCategoryShare',
              'Maior despesa: {{name}} ({{percentage}}%)',
              { name: topCategory.category_name, percentage: shareFormat.format(topCategory.percentage) }
            )}
          </div>
        )}
      </div>

      {/* Tab 1: Daily Burn-up */}
      {activeTab === 'burnup' && (
        <div className="w-full">
          <div className="flex items-center justify-end gap-4 text-xs text-muted-foreground mb-3 flex-wrap">
            <div className="flex items-center gap-1.5">
              <span className="w-4 h-0.5 bg-indigo-500 rounded-full" />
              <span className="font-medium text-foreground">{t('budgets.headerCharts.totalRealized', 'Total Realizado')}</span>
            </div>
            <div className="flex items-center gap-1.5">
              <span className="w-2.5 h-2.5 bg-blue-500/80 rounded-xs" />
              <span>{t('budgets.headerCharts.cumulativeBudgeted', 'Gastos Orçados')}</span>
            </div>
            <div className="flex items-center gap-1.5">
              <span className="w-2.5 h-2.5 bg-rose-500/80 rounded-xs" />
              <span>{t('budgets.headerCharts.cumulativeUnbudgeted', 'Gastos Não Orçados')}</span>
            </div>
            {isCurrentMonth && (
              <div className="flex items-center gap-1.5">
                <span className="w-3.5 h-0.5 border-b-2 border-dashed border-amber-500" />
                <span>{t('budgets.headerCharts.projectedRunRate', 'Projeção de Fechamento')}</span>
              </div>
            )}
            <div className="flex items-center gap-1.5">
              <span className="w-3.5 h-0.5 border-b-2 border-dashed border-muted-foreground opacity-60" />
              <span>{t('budgets.headerCharts.budgetCeiling', 'Teto Orçado')}</span>
            </div>
          </div>
          <div className="w-full h-60 min-w-0">
            <ResponsiveContainer width="100%" height={240} minWidth={0}>
              <AreaChart data={burnupData} margin={{ top: 10, right: 16, left: 14, bottom: 0 }}>
                <defs>
                  <linearGradient id="grad-burnup-budgeted" x1="0" y1="0" x2="0" y2="1">
                    <stop offset="0%" stopColor="#3B82F6" stopOpacity={0.25} />
                    <stop offset="100%" stopColor="#3B82F6" stopOpacity={0.02} />
                  </linearGradient>
                  <linearGradient id="grad-burnup-unbudgeted" x1="0" y1="0" x2="0" y2="1">
                    <stop offset="0%" stopColor="#F43F5E" stopOpacity={0.25} />
                    <stop offset="100%" stopColor="#F43F5E" stopOpacity={0.03} />
                  </linearGradient>
                </defs>
                <XAxis
                  dataKey="day"
                  stroke="currentColor"
                  className="text-[11px] text-muted-foreground"
                  tickLine={false}
                  axisLine={false}
                  dy={6}
                  interval="preserveStartEnd"
                  tickFormatter={(val) => `${val}`}
                />
                <YAxis
                  width={82}
                  stroke="currentColor"
                  className="text-[11px] font-medium text-muted-foreground"
                  tickLine={false}
                  axisLine={false}
                  dx={-4}
                  tickFormatter={(val) => (privacyMode ? '' : formatCompact(Number(val), userCurrency, locale))}
                />
                <Tooltip
                  content={({ active, payload }) => {
                    if (!active || !payload || !payload.length) return null
                    const p = payload[0].payload
                    const totalActual = p.total_actual as number | null
                    const budgetLimit = Number(p.budget_limit) || 0
                    const diff = totalActual !== null && budgetLimit > 0 ? budgetLimit - totalActual : null

                    return (
                      <div className="bg-popover border border-border rounded-lg shadow-lg p-3 text-xs space-y-2 min-w-[220px]">
                        <div className="flex items-center justify-between border-b border-border pb-1.5 font-semibold text-foreground">
                          <span>{p.date}</span>
                          {p.is_today && (
                            <span className="px-1.5 py-0.5 rounded text-[10px] font-bold bg-amber-500/20 text-amber-700 dark:text-amber-400">
                              {t('common.today', 'Hoje')}
                            </span>
                          )}
                          {p.is_future && !p.is_today && (
                            <span className="px-1.5 py-0.5 rounded text-[10px] font-medium bg-muted text-muted-foreground">
                              {t('budgets.headerCharts.projectedRunRate', 'Projeção')}
                            </span>
                          )}
                        </div>

                        {/* Total Realizado em destaque */}
                        {totalActual !== null && (
                          <div className="space-y-1">
                            <div className="flex justify-between items-center text-foreground font-semibold">
                              <span className="flex items-center gap-1.5">
                                <span className="w-2 h-2 rounded-xs bg-indigo-500 inline-block" />
                                {t('budgets.headerCharts.totalRealized', 'Total Realizado')}:
                              </span>
                              <span className="font-mono text-sm font-bold text-indigo-700 dark:text-indigo-400">
                                {mask(formatCurrency(totalActual, userCurrency, locale))}
                              </span>
                            </div>
                            <div className="pl-2 border-l-2 border-border/80 space-y-1 text-[11px]">
                              {p.cumulative_budgeted_actual !== null && (
                                <div className="flex justify-between items-center text-muted-foreground">
                                  <span className="flex items-center gap-1.5">
                                    <span className="w-2 h-2 rounded-xs bg-blue-500 inline-block" />
                                    {t('budgets.headerCharts.cumulativeBudgeted', 'Gastos Orçados')}:
                                  </span>
                                  <span className="font-mono text-foreground font-medium">
                                    {mask(formatCurrency(p.cumulative_budgeted_actual, userCurrency, locale))}
                                  </span>
                                </div>
                              )}
                              {Number(p.cumulative_unbudgeted_actual) > 0 && (
                                <div className="flex justify-between items-center text-rose-700 dark:text-rose-400">
                                  <span className="flex items-center gap-1.5">
                                    <span className="w-2 h-2 rounded-xs bg-rose-500 inline-block" />
                                    {t('budgets.headerCharts.cumulativeUnbudgeted', 'Não Orçados')}:
                                  </span>
                                  <span className="font-mono font-medium">
                                    {mask(formatCurrency(p.cumulative_unbudgeted_actual, userCurrency, locale))}
                                  </span>
                                </div>
                              )}
                            </div>
                          </div>
                        )}

                        {/* Teto Orçado */}
                        {budgetLimit > 0 && (
                          <div className="flex justify-between items-center pt-1 border-t border-border/60 text-muted-foreground">
                            <span>{t('budgets.headerCharts.budgetCeiling', 'Teto Orçado')}:</span>
                            <span className="font-mono text-foreground font-medium">
                              {mask(formatCurrency(budgetLimit, userCurrency, locale))}
                            </span>
                          </div>
                        )}

                        {/* Saldo / Desvio Instantâneo */}
                        {diff !== null && (
                          <div className={`flex justify-between items-center text-[11px] font-medium ${
                            diff >= 0 ? 'text-emerald-700 dark:text-emerald-400' : 'text-rose-700 dark:text-rose-400'
                          }`}>
                            <span>
                              {diff >= 0
                                ? t('budgets.available', 'Saldo Restante')
                                : t('budgets.statusExceeded', 'Acima do Teto')}:
                            </span>
                            <span className="font-mono font-bold">
                              {diff < 0 ? '+' : ''}{mask(formatCurrency(Math.abs(diff), userCurrency, locale))}
                            </span>
                          </div>
                        )}

                        {/* Projeção de Fechamento nos dias futuros */}
                        {p.is_future && p.projected_actual !== null && (
                          <div className="flex justify-between items-center pt-1 border-t border-border/60 text-amber-700 dark:text-amber-400 font-medium">
                            <span>{t('budgets.headerCharts.projectedRunRate', 'Projeção de Fechamento')}:</span>
                            <span className="font-mono font-bold">
                              {mask(formatCurrency(p.projected_actual, userCurrency, locale))}
                            </span>
                          </div>
                        )}
                      </div>
                    )
                  }}
                />
                {/* Budget Ceiling Reference Line */}
                <Line
                  type="monotone"
                  dataKey="budget_limit"
                  stroke="currentColor"
                  className="text-muted-foreground opacity-50"
                  strokeDasharray="4 4"
                  strokeWidth={1.5}
                  dot={false}
                  isAnimationActive={false}
                />
                {/* Cumulative Budgeted Actual (soft base area) */}
                <Area
                  type="monotone"
                  dataKey="cumulative_budgeted_actual"
                  stackId="burnup"
                  stroke="#3B82F6"
                  strokeWidth={1.5}
                  strokeOpacity={0.7}
                  fill="url(#grad-burnup-budgeted)"
                  connectNulls={false}
                  isAnimationActive={false}
                />
                {/* Cumulative Unbudgeted Actual (soft stacked top area) */}
                <Area
                  type="monotone"
                  dataKey="cumulative_unbudgeted_actual"
                  stackId="burnup"
                  stroke="#F43F5E"
                  strokeWidth={1.5}
                  strokeOpacity={0.7}
                  fill="url(#grad-burnup-unbudgeted)"
                  connectNulls={false}
                  isAnimationActive={false}
                />
                {/* Solid Total Realized Master Line (Indigo) */}
                <Line
                  type="monotone"
                  dataKey="total_actual"
                  stroke="#6366F1"
                  strokeWidth={2.5}
                  dot={false}
                  connectNulls={false}
                />
                {/* Run-rate Projection Line with Today Anchor Dot */}
                <Line
                  type="monotone"
                  dataKey="projected_actual"
                  stroke="#F59E0B"
                  strokeDasharray="4 4"
                  strokeWidth={2}
                  dot={(dotProps: { cx?: number; cy?: number; index?: number; payload?: { day?: number; is_today?: boolean } }) => {
                    const { cx, cy, payload } = dotProps
                    if (payload && payload.is_today && cx !== undefined && cy !== undefined) {
                      return (
                        <g key={`today-dot-${payload.day}`}>
                          <circle cx={cx} cy={cy} r={7} fill="#F59E0B" fillOpacity={0.25} />
                          <circle cx={cx} cy={cy} r={4} fill="#F59E0B" stroke="#ffffff" strokeWidth={2} />
                        </g>
                      )
                    }
                    return <React.Fragment key={`dot-${dotProps.index}`} />
                  }}
                  connectNulls={false}
                />
              </AreaChart>
            </ResponsiveContainer>
          </div>
        </div>
      )}

      {/* Tab 2: Historical Trend */}
      {activeTab === 'trend' && (
        <div className="w-full">
          <div className="flex items-center justify-end gap-4 text-xs text-muted-foreground mb-3 flex-wrap">
            <div className="flex items-center gap-1.5">
              <span className="w-2.5 h-2.5 bg-muted-foreground/30 rounded-xs" />
              <span>{t('budgets.headerCharts.totalPlanned', 'Previsto')}</span>
            </div>
            <div className="flex items-center gap-1.5">
              <span className="flex items-center overflow-hidden rounded-xs">
                <span className="w-1.5 h-2.5 bg-blue-500 inline-block" />
                <span className="w-1.5 h-2.5 bg-rose-500 inline-block" />
              </span>
              <span>{t('budgets.headerCharts.totalRealizedStacked', 'Total Realizado (Orçado + Não Orçado)')}</span>
            </div>
            {trendMetrics && trendMetrics.avgMonthlySpent > 0 && (
              <div className="flex items-center gap-1.5">
                <span className="w-3.5 h-0.5 border-b-2 border-dashed border-slate-400 dark:border-slate-500" />
                <span>{t('budgets.trend.averageMonthly', 'Média')}</span>
              </div>
            )}
          </div>
          <div className="w-full h-60 min-w-0">
            <ResponsiveContainer width="100%" height={240} minWidth={0}>
              <ComposedChart
                data={trendData}
                barCategoryGap="25%"
                margin={{ top: 10, right: 16, left: 14, bottom: 0 }}
                onClick={(state) => {
                  if (state.activeTooltipIndex == null) return
                  const m = trendData[Number(state.activeTooltipIndex)]?.month
                  if (m && onMonthSelect) {
                    onMonthSelect(m)
                  }
                }}
                className={onMonthSelect ? 'cursor-pointer' : undefined}
              >
                <XAxis
                  dataKey="displayLabel"
                  stroke="currentColor"
                  className="text-[11px] text-muted-foreground"
                  tickLine={false}
                  axisLine={false}
                  dy={6}
                  tick={(props) => {
                    const { x, y, payload } = props
                    const item = trendData.find((d) => d.displayLabel === payload.value)
                    const isCurrent = item?.is_current_month
                    return (
                      <g
                        transform={`translate(${x},${y})`}
                        role="button"
                        tabIndex={0}
                        className="cursor-pointer group focus:outline-none"
                        onClick={event => { event.stopPropagation(); if (item) onMonthSelect?.(item.month) }}
                        onKeyDown={(e) => {
                          if ((e.key === 'Enter' || e.key === ' ') && item) {
                            e.preventDefault()
                            onMonthSelect?.(item.month)
                          }
                        }}
                      >
                        <text
                          x={0}
                          y={0}
                          dy={12}
                          textAnchor="middle"
                          className={`text-[11px] font-sans transition-colors ${
                            isCurrent
                              ? 'font-bold fill-primary underline'
                              : 'fill-muted-foreground group-hover:fill-foreground'
                          }`}
                        >
                          {payload.value}
                        </text>
                      </g>
                    )
                  }}
                />
                <YAxis
                  width={82}
                  stroke="currentColor"
                  className="text-[11px] font-medium text-muted-foreground"
                  tickLine={false}
                  axisLine={false}
                  dx={-4}
                  tickFormatter={(val) => (privacyMode ? '' : formatCompact(Number(val), userCurrency, locale))}
                />
                <Tooltip
                  content={({ active, payload }) => {
                    if (!active || !payload || !payload.length) return null
                    const p = payload[0].payload
                    const totalSpent = Number(p.total_spent) || 0
                    const totalBudget = Number(p.total_budgeted) || 0
                    const diff = totalBudget > 0 ? totalBudget - totalSpent : null

                    return (
                      <div className="bg-popover border border-border rounded-lg shadow-lg p-3 text-xs space-y-2 min-w-[210px]">
                        <div className="flex items-center justify-between border-b border-border pb-1.5 font-semibold text-foreground">
                          <span>{p.displayLabel}</span>
                          {p.is_current_month && (
                            <span className="px-1.5 py-0.5 rounded text-[10px] font-medium bg-amber-500/20 text-amber-700 dark:text-amber-400">
                              {t('accounts.thisMonth', 'Mês Atual')}
                            </span>
                          )}
                        </div>

                        {/* Total Realizado em destaque */}
                        <div className="space-y-1">
                          <div className="flex justify-between items-center text-foreground font-semibold">
                            <span className="flex items-center gap-1.5">
                              <span className="flex items-center overflow-hidden rounded-xs">
                                <span className="w-1.5 h-2 bg-blue-500 inline-block" />
                                <span className="w-1.5 h-2 bg-rose-500 inline-block" />
                              </span>
                              {t('budgets.headerCharts.totalRealized', 'Total Realizado')}:
                            </span>
                            <span className="font-mono text-sm font-bold text-foreground">
                              {mask(formatCurrency(totalSpent, userCurrency, locale))}
                            </span>
                          </div>

                          <div className="pl-2 border-l-2 border-border/80 space-y-1 text-[11px]">
                            <div className="flex justify-between items-center text-muted-foreground">
                              <span className="flex items-center gap-1.5">
                                <span className="w-2 h-2 rounded-xs bg-blue-500 inline-block" />
                                {t('budgets.headerCharts.cumulativeBudgeted', 'Gastos Orçados')}:
                              </span>
                              <span className="font-mono text-foreground font-medium">
                                {mask(formatCurrency(p.budgeted_actual, userCurrency, locale))}
                              </span>
                            </div>
                            {Number(p.unbudgeted_actual) > 0 && (
                              <div className="flex justify-between items-center text-rose-700 dark:text-rose-400">
                                <span className="flex items-center gap-1.5">
                                  <span className="w-2 h-2 rounded-xs bg-rose-500 inline-block" />
                                  {t('budgets.headerCharts.unbudgetedExpenses', 'Não Orçados')}:
                                </span>
                                <span className="font-mono font-medium">
                                  {mask(formatCurrency(p.unbudgeted_actual, userCurrency, locale))}
                                </span>
                              </div>
                            )}
                          </div>
                        </div>

                        {/* Teto Orçado */}
                        {totalBudget > 0 && (
                          <div className="flex justify-between items-center pt-1 border-t border-border/60 text-muted-foreground">
                            <span>{t('budgets.headerCharts.budgetCeiling', 'Teto Orçado')}:</span>
                            <span className="font-mono text-foreground font-medium">
                              {mask(formatCurrency(totalBudget, userCurrency, locale))}
                            </span>
                          </div>
                        )}

                        {/* Saldo / Desvio Instantâneo */}
                        {diff !== null && (
                          <div className={`flex justify-between items-center text-[11px] font-medium ${
                            diff >= 0 ? 'text-emerald-700 dark:text-emerald-400' : 'text-rose-700 dark:text-rose-400'
                          }`}>
                            <span>
                              {diff >= 0
                                ? t('budgets.available', 'Saldo Restante')
                                : t('budgets.statusExceeded', 'Acima do Teto')}:
                            </span>
                            <span className="font-mono font-bold">
                              {diff < 0 ? '+' : ''}{mask(formatCurrency(Math.abs(diff), userCurrency, locale))}
                            </span>
                          </div>
                        )}
                      </div>
                    )
                  }}
                />

                {/* Linha de Referência da Média Mensal */}
                {trendMetrics && trendMetrics.avgMonthlySpent > 0 && (
                  <ReferenceLine
                    y={trendMetrics.avgMonthlySpent}
                    stroke="#94A3B8"
                    strokeDasharray="3 3"
                    strokeWidth={1.5}
                  />
                )}

                {/* Total Budgeted Bar */}
                <Bar
                  dataKey="total_budgeted"
                  name={t('budgets.headerCharts.totalPlanned', 'Previsto')}
                  fill="currentColor"
                  className="text-muted-foreground/30 fill-current"
                  radius={[4, 4, 0, 0]}
                  maxBarSize={trendData.length <= 3 ? 44 : 32}
                />

                {/* Total Actual Stacked - Budgeted Portion */}
                <Bar
                  dataKey="budgeted_actual"
                  name={t('budgets.headerCharts.cumulativeBudgeted', 'Gastos Orçados')}
                  fill="#3B82F6"
                  stackId="actual"
                  maxBarSize={trendData.length <= 3 ? 44 : 32}
                />

                {/* Total Actual Stacked - Unbudgeted Portion */}
                <Bar
                  dataKey="unbudgeted_actual"
                  name={t('budgets.headerCharts.unbudgetedExpenses', 'Não Orçados')}
                  fill="#F43F5E"
                  stackId="actual"
                  radius={[4, 4, 0, 0]}
                  maxBarSize={trendData.length <= 3 ? 44 : 32}
                />
              </ComposedChart>
            </ResponsiveContainer>
          </div>
          <div className="text-center mt-2 text-[11px] text-muted-foreground">
            {t('budgets.headerCharts.clickMonthHint', 'Clique em um mês para navegar')}
          </div>
        </div>
      )}

      {/* Tab 3: Category Composition Donut */}
      {activeTab === 'composition' && (
        <div className="flex flex-wrap gap-2">
          <Button size="sm" variant={alphabetical ? 'outline' : 'default'} aria-pressed={!alphabetical}
            onClick={() => setAlphabetical(false)}>{t('budgets.highestFirst')}</Button>
          <Button size="sm" variant={alphabetical ? 'default' : 'outline'} aria-pressed={alphabetical}
            onClick={() => setAlphabetical(true)}>A–Z</Button>
          <Button size="sm" className="ms-auto" variant={groupUnplanned ? 'default' : 'outline'} aria-pressed={groupUnplanned}
            onClick={() => setGroupUnplanned(value => !value)}>{t('budgets.groupUnplanned')}</Button>
        </div>
      )}
      {activeTab === 'composition' && (
        <div className="grid grid-cols-1 md:grid-cols-2 gap-6 items-center">
          {/* Donut Chart with Center Metric */}
          <div className="w-full h-60 min-w-0 min-h-[240px] relative flex items-center justify-center">
            <ResponsiveContainer width="100%" height={240} minWidth={0}>
              <PieChart margin={{ top: 0, right: 0, bottom: 0, left: 0 }}>
                <Pie
                  data={compositionData}
                  cx="50%"
                  cy="50%"
                  innerRadius={65}
                  outerRadius={95}
                  paddingAngle={2}
                  dataKey="amount"
                  onClick={(_, index) => onCategorySelect?.(compositionData[index].category_id)}
                  className="cursor-pointer"
                >
                  {compositionData.map((entry, index) => (
                    <Cell
                      key={`cell-${entry.category_id || index}`}
                      fill={entry.category_color || '#6B7280'}
                      className="hover:opacity-80 transition-opacity outline-none"
                    />
                  ))}
                </Pie>
                <Tooltip
                  content={({ active, payload }) => {
                    if (!active || !payload || !payload.length) return null
                    const p = payload[0].payload
                    return (
                      <div className="bg-popover border border-border rounded-lg shadow-lg p-2.5 text-xs space-y-1">
                        <div className="font-semibold text-foreground flex items-center gap-1.5">
                          <span
                            className="w-2.5 h-2.5 rounded-full inline-block flex-shrink-0"
                            style={{ backgroundColor: p.category_color }}
                          />
                          <span className="truncate">{p.category_name}</span>
                        </div>
                        <div className="flex justify-between items-center gap-4 text-muted-foreground">
                          <span>{shareFormat.format(p.percentage)}%</span>
                          <span className="font-mono text-foreground font-medium">
                            {mask(formatCurrency(p.amount, userCurrency, locale))}
                          </span>
                        </div>
                      </div>
                    )
                  }}
                />
              </PieChart>
            </ResponsiveContainer>
            {/* Center Total in Donut hole */}
            <div className="absolute inset-0 flex flex-col items-center justify-center pointer-events-none">
              <span className="text-[10px] text-muted-foreground font-medium uppercase tracking-wider">
                {t('budgets.totalRealized', 'Realizado')}
              </span>
              <span className="text-sm sm:text-base font-bold font-mono text-foreground tabular-nums">
                {mask(formatCurrency(totalCompositionAmount, userCurrency, locale))}
              </span>
            </div>
          </div>

          {/* Slices legend list */}
          <div className="space-y-1.5 max-h-56 overflow-y-auto pr-2">
            {compositionData.map((item, idx) => (
              <button
                key={`item-${item.category_id || idx}`}
                type="button"
                onClick={() => onCategorySelect?.(item.category_id)}
                className="w-full flex items-center justify-between p-2 rounded-lg hover:bg-muted/50 transition-colors text-left text-xs cursor-pointer group"
              >
                <div className="flex items-center gap-2 min-w-0">
                  <div
                    className="w-2.5 h-2.5 rounded-full flex-shrink-0"
                    style={{ backgroundColor: item.category_color }}
                  />
                  <span className="truncate font-medium text-foreground group-hover:underline">
                    {item.category_name}
                  </span>
                </div>
                <div className="flex items-center gap-3 flex-shrink-0 font-mono">
                  <span className="text-muted-foreground">{shareFormat.format(item.percentage)}%</span>
                  <span className="font-semibold text-foreground">
                    {mask(formatCurrency(item.amount, userCurrency, locale))}
                  </span>
                </div>
              </button>
            ))}
            <div className="text-[11px] text-muted-foreground text-center pt-2">
              {t('budgets.headerCharts.clickSliceHint', 'Clique em uma fatia para ver na tabela')}
            </div>
          </div>
        </div>
      )}
    </div>
  )
}
