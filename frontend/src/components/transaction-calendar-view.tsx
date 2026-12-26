import { useEffect, useId, useMemo, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import { useTranslation } from 'react-i18next'
import { ArrowLeftRight, CalendarDays, ChartNoAxesColumn, CircleDot, Clock, EyeClosed, Minus, X } from 'lucide-react'
import type { Account, TransactionCalendarDay, TransactionCalendarItem, TransactionCalendarResponse } from '@/types'
import { Skeleton } from '@/components/ui/skeleton'
import { Button } from '@/components/ui/button'
import { Dialog, DialogClose, DialogContent, DialogTitle } from '@/components/ui/dialog'
import { AccountIcon } from '@/components/account-icon'
import { CategoryIcon } from '@/components/category-icon'
import { SplitCategoryIcon } from '@/components/category-lines-display'
import { ProjectedTransactionBadge } from '@/components/projected-transaction-badge'
import { getAccountName } from '@/lib/account-utils'
import { activityChartData, dayActivity, isCalendarItemInteractive } from '@/lib/calendar-activity'
import { todayInTimezone, weekdayShortLabels } from '@/lib/date-utils'
import { useEffectiveTimezone } from '@/hooks/use-timezone'
import { useMediaQuery } from '@/hooks/use-media-query'
import { cn } from '@/lib/utils'
import { formatCurrency, ltrAmount } from '@/lib/format'
import { shouldShowPendingBadge } from '@/lib/transaction-status'
import {
  saveCalendarDateBasis,
  type CalendarDateBasis,
} from '@/lib/transaction-calendar'

function parseLocalDate(value: string) {
  return new Date(`${value}T00:00:00`)
}

function compactCurrency(value: number, currency = 'USD', locale = 'en-US') {
  const formatted = new Intl.NumberFormat(locale, {
    style: 'currency',
    currency,
    notation: 'compact',
    maximumFractionDigits: 1,
  }).format(value)
  return ltrAmount(formatted)
}

// Expenses below zero are money back (#1177): more came back than was spent.
function expenseSign(expense: number) {
  return expense < 0 ? '+' : '−'
}

function signedAmount(item: TransactionCalendarItem) {
  return item.type === 'credit' ? Math.abs(item.amount) : -Math.abs(item.amount)
}

function displayDayNumber(date: string) {
  return parseLocalDate(date).getDate()
}

// A busy day can hold dozens of rows, and only three fit. Showing the biggest movers
// makes those three worth reading; showing an arbitrary three did not.
function itemSize(item: TransactionCalendarItem) {
  return Math.abs(item.amount_primary ?? item.amount)
}

function topItemsBySize(items: TransactionCalendarItem[], limit: number) {
  return [...items].sort((a, b) => itemSize(b) - itemSize(a)).slice(0, limit)
}

type CalendarMarkerTone = 'income' | 'expense' | 'transfer' | 'projected'
type CalendarDensity = 'compact' | 'detailed'
type CalendarMetric = 'balance' | 'activity'
const CALENDAR_DENSITY_STORAGE_KEY = 'securo.transactionCalendar.density'
const CALENDAR_METRIC_STORAGE_KEY = 'securo.transactionCalendar.metric'

function readCalendarDensity(): CalendarDensity {
  if (typeof window === 'undefined') return 'compact'
  return window.localStorage.getItem(CALENDAR_DENSITY_STORAGE_KEY) === 'detailed' ? 'detailed' : 'compact'
}

function readCalendarMetric(): CalendarMetric {
  if (typeof window === 'undefined') return 'balance'
  return window.localStorage.getItem(CALENDAR_METRIC_STORAGE_KEY) === 'activity' ? 'activity' : 'balance'
}


export function TransactionCalendarView({
  calendar,
  isLoading,
  locale,
  dateLocale,
  mask,
  selectedDate,
  onSelectedDateChange,
  onOpenTransaction,
  accounts,
  userCurrency,
  dateBasis,
  onDateBasisChange,
}: {
  calendar?: TransactionCalendarResponse
  isLoading: boolean
  locale: string
  dateLocale: string
  mask: (value: string) => string
  selectedDate: string
  onSelectedDateChange: (date: string) => void
  onOpenTransaction: (id: string, returnFocusTo?: HTMLButtonElement) => void
  accounts?: Account[]
  userCurrency: string
  dateBasis: CalendarDateBasis
  onDateBasisChange: (value: CalendarDateBasis) => void
}) {
  const { t, i18n } = useTranslation()
  const compactGrid = useMediaQuery('(width < 64rem)')
  const panelId = useId()
  const dayButton = useRef<HTMLButtonElement>(null)
  const [dayDetailsOpen, setDayDetailsOpen] = useState(false)
  const [density, setDensity] = useState<CalendarDensity>(readCalendarDensity)
  const [metric, setMetric] = useState<CalendarMetric>(readCalendarMetric)
  // The server decides which rows are actual and which are projected by its
  // own idea of today, so the highlighted day has to be the same one.
  const timeZone = useEffectiveTimezone()
  const today = todayInTimezone(timeZone)

  const accountById = useMemo(() => {
    const map = new Map<string, Account>()
    for (const account of accounts ?? []) map.set(account.id, account)
    return map
  }, [accounts])

  useEffect(() => {
    window.localStorage.setItem(CALENDAR_DENSITY_STORAGE_KEY, density)
  }, [density])

  useEffect(() => {
    window.localStorage.setItem(CALENDAR_METRIC_STORAGE_KEY, metric)
  }, [metric])

  useEffect(() => {
    saveCalendarDateBasis(dateBasis)
  }, [dateBasis])

  useEffect(() => {
    if (!calendar?.days.length) return
    if (selectedDate && calendar.days.some((day) => day.date === selectedDate)) return
    const inCalendarToday = calendar.days.find((day) => day.date === today)
    const firstInMonth = calendar.days.find((day) => day.in_month)
    onSelectedDateChange((inCalendarToday ?? firstInMonth ?? calendar.days[0]).date)
  }, [calendar, onSelectedDateChange, selectedDate, today])

  const selectedDay = calendar?.days.find((day) => day.date === selectedDate)
  const calendarLocale = compactGrid ? i18n.resolvedLanguage ?? i18n.language : dateLocale
  const weekDays = useMemo(() => weekdayShortLabels(calendarLocale), [calendarLocale])
  // Switching to the layout with a persistent side panel dismisses the sheet.
  if (!compactGrid && dayDetailsOpen) setDayDetailsOpen(false)

  if (isLoading) {
    return (
      <div className="bg-card rounded-xl border border-border shadow-sm overflow-hidden mb-4">
        <div className="p-4 border-b border-border flex items-center justify-between">
          <Skeleton className="h-6 w-44" />
          <Skeleton className="h-8 w-32" />
        </div>
        <div className="grid grid-cols-7">
          {Array.from({ length: 35 }).map((_, index) => (
            <div key={index} className="min-h-12 border-e border-b border-border p-2 lg:min-h-32 lg:p-3">
              <Skeleton className="mx-auto mt-1 h-4 w-5 max-w-full lg:mx-0 lg:mb-4 lg:w-8" />
              <Skeleton className="hidden h-4 w-24 lg:block" />
            </div>
          ))}
        </div>
      </div>
    )
  }

  if (!calendar) return null

  const dayDetails = selectedDay && (
    <SelectedDayDetails
      id={panelId}
      inDialog={compactGrid}
      day={selectedDay}
      currency={calendar.currency}
      locale={locale}
      dateLocale={calendarLocale}
      mask={mask}
      metric={metric}
      accountById={accountById}
      userCurrency={userCurrency}
      onOpenTransaction={(id) => {
        const returnFocusTo = compactGrid ? dayButton.current : null
        if (compactGrid) {
          dayButton.current = null
          setDayDetailsOpen(false)
        }
        onOpenTransaction(id, returnFocusTo ?? undefined)
      }}
    />
  )

  return (
    <div className="mb-4 flex flex-col gap-4 xl:flex-row xl:items-start">
      <section aria-label={t('transactions.calendarView')} className="min-w-0 flex-1 bg-card rounded-xl border border-border shadow-sm overflow-hidden">
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-border px-3 py-2 lg:px-5 lg:py-3">
          {!compactGrid && <CalendarLegend />}
          <div className="flex flex-wrap items-center gap-1.5 lg:gap-2">
            <CalendarDateBasisToggle value={dateBasis} onChange={onDateBasisChange} />
            <CalendarMetricToggle value={metric} onChange={setMetric} />
            {!compactGrid && <CalendarDensityToggle value={density} onChange={setDensity} />}
          </div>
        </div>

        {!compactGrid && (metric === 'balance' ? (
          <BalanceTrend
            days={calendar.days.filter((day) => day.in_month)}
            currency={calendar.currency}
            locale={locale}
            mask={mask}
            selectedDate={selectedDate}
            onSelectDate={onSelectedDateChange}
          />
        ) : (
          <ActivityBars
            days={calendar.days.filter((day) => day.in_month)}
            currency={calendar.currency}
            locale={locale}
            mask={mask}
            selectedDate={selectedDate}
            onSelectDate={onSelectedDateChange}
          />
        ))}

        <div className="grid grid-cols-7 border-b border-border bg-muted/30">
          {weekDays.map((day, index) => (
            <div key={index} className="truncate px-0.5 py-1.5 text-center text-[11px] font-semibold uppercase text-muted-foreground lg:px-3 lg:py-2 lg:text-start lg:text-xs lg:tracking-wide">
              {day}
            </div>
          ))}
        </div>

        <div className="grid grid-cols-7">
          {calendar.days.map((day, index) => compactGrid ? (
            <MobileDayCell
              key={day.date}
              day={day}
              selected={day.date === selectedDate}
              today={day.date === today}
              panelId={dayDetailsOpen && day.date === selectedDate ? panelId : undefined}
              locale={calendarLocale}
              metric={metric}
              onSelect={(button) => {
                dayButton.current = button
                onSelectedDateChange(day.date)
                setDayDetailsOpen(true)
              }}
            />
          ) : (
            <DayCell
              key={day.date}
              day={day}
              selected={day.date === selectedDate}
              today={day.date === today}
              currency={calendar.currency}
              locale={locale}
              mask={mask}
              density={density}
              metric={metric}
              onSelect={() => onSelectedDateChange(day.date)}
              // The container clips the grid with rounded-xl + overflow-hidden, so the
              // two bottom corner cells carry a matching radius (12px outer − 1px
              // border) — otherwise their selection/focus ring loses its corner.
              className={cn(
                index === calendar.days.length - 7 && 'rounded-es-[11px]',
                index === calendar.days.length - 1 && 'rounded-ee-[11px]',
              )}
            />
          ))}
        </div>

        {compactGrid && (
          <div className="px-3 py-2">
            <CalendarLegend compact />
          </div>
        )}
      </section>

      {compactGrid ? (
        <Dialog open={dayDetailsOpen && !!selectedDay} onOpenChange={setDayDetailsOpen}>
          <DialogContent
            id={panelId}
            showCloseButton={false}
            aria-describedby={undefined}
            onCloseAutoFocus={(event) => {
              event.preventDefault()
              dayButton.current?.focus({ preventScroll: true })
            }}
            className="bottom-0 left-0 right-0 top-auto flex max-h-[min(85dvh,36rem)] w-full max-w-none translate-x-0 translate-y-0 flex-col gap-0 overflow-hidden rounded-t-2xl rounded-b-none border-x-0 border-b-0 bg-card p-0 pb-[env(safe-area-inset-bottom)] sm:max-w-none data-[state=open]:slide-in-from-bottom-full data-[state=closed]:slide-out-to-bottom-full data-[state=open]:zoom-in-100 data-[state=closed]:zoom-out-100"
          >
            <DialogClose asChild>
              <Button variant="ghost" size="icon" className="absolute end-2 top-2 size-11 text-muted-foreground" aria-label={t('common.close')}>
                <X aria-hidden="true" className="size-5" />
              </Button>
            </DialogClose>
            {dayDetails}
          </DialogContent>
        </Dialog>
      ) : dayDetails && (
        <aside
          id={panelId}
          aria-labelledby={`${panelId}-heading`}
          className="overflow-hidden rounded-xl border border-border bg-card shadow-sm xl:sticky xl:top-4 xl:flex xl:max-h-[calc(100vh-7rem)] xl:w-[340px] xl:shrink-0 xl:flex-col xl:self-start"
        >
          {dayDetails}
        </aside>
      )}
    </div>
  )
}

// The grid tells you what happened on a day. It cannot show the shape of the month,
// which is the actual question: when does the balance fall, and does it cross zero.
// Reading 31 separate numbers to answer that is the thing this strip removes.
function BalanceTrend({
  days,
  currency,
  locale,
  mask,
  selectedDate,
  onSelectDate,
}: {
  days: TransactionCalendarDay[]
  currency: string
  locale: string
  mask: (value: string) => string
  selectedDate: string
  onSelectDate: (date: string) => void
}) {
  const { t } = useTranslation()
  const W = 1000
  const H = 120

  const geometry = useMemo(() => {
    if (days.length < 2) return null
    const values = days.map((day) => day.ending_balance)
    const rawMin = Math.min(...values, 0)
    const rawMax = Math.max(...values, 0)
    const pad = (rawMax - rawMin) * 0.12 || Math.abs(rawMax || 1) * 0.12
    const min = rawMin - pad
    const max = rawMax + pad
    const span = max - min || 1
    const x = (i: number) => (i / (days.length - 1)) * W
    const y = (v: number) => H - ((v - min) / span) * H
    const points = days.map((day, i) => ({ x: x(i), y: y(day.ending_balance), day }))
    const line = points.map((p, i) => `${i === 0 ? 'M' : 'L'}${p.x.toFixed(2)},${p.y.toFixed(2)}`).join(' ')
    const zeroY = y(0)
    // Close the area on the zero line rather than the bottom edge. Clipped above zero it
    // paints the surplus green; clipped below it paints only the actual shortfall red.
    const area = `${line} L${W},${zeroY.toFixed(2)} L0,${zeroY.toFixed(2)} Z`
    return { points, line, area, zeroY }
  }, [days])

  if (!geometry) return null
  const { points, line, area, zeroY } = geometry
  const selectedPoint = points.find((p) => p.day.date === selectedDate)

  return (
    <div className="border-b border-border px-4 pb-3 pt-2 sm:px-5">
      <p className="mb-1 text-[11px] font-semibold uppercase tracking-wide text-muted-foreground">
        {t('transactions.calendarBalanceTrend')}
      </p>
      <svg
        viewBox={`0 0 ${W} ${H}`}
        preserveAspectRatio="none"
        className="h-16 w-full overflow-visible"
        role="img"
        aria-label={t('transactions.calendarBalanceTrend')}
      >
        <defs>
          <linearGradient id="cal-trend-fill" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="rgb(16 185 129)" stopOpacity="0.28" />
            <stop offset="100%" stopColor="rgb(16 185 129)" stopOpacity="0.02" />
          </linearGradient>
          <clipPath id="cal-trend-positive">
            <rect x="0" y="0" width={W} height={Math.max(0, zeroY)} />
          </clipPath>
          {/* Only the stretch that actually dips under zero reads red. */}
          <clipPath id="cal-trend-negative">
            <rect x="0" y={zeroY} width={W} height={Math.max(0, H - zeroY)} />
          </clipPath>
        </defs>

        <path d={area} fill="url(#cal-trend-fill)" clipPath="url(#cal-trend-positive)" />
        <path d={area} fill="rgb(244 63 94)" fillOpacity="0.25" clipPath="url(#cal-trend-negative)" />

        <line
          x1="0"
          x2={W}
          y1={zeroY}
          y2={zeroY}
          stroke="currentColor"
          strokeWidth="1"
          strokeDasharray="4 4"
          vectorEffect="non-scaling-stroke"
          className="text-rose-400/70"
        />
        <path
          d={line}
          fill="none"
          stroke="currentColor"
          strokeWidth="2"
          strokeLinejoin="round"
          strokeLinecap="round"
          vectorEffect="non-scaling-stroke"
          className="text-emerald-600 dark:text-emerald-400"
        />

        {selectedPoint && (
          <>
            <line
              x1={selectedPoint.x}
              x2={selectedPoint.x}
              y1="0"
              y2={H}
              stroke="currentColor"
              strokeWidth="1"
              vectorEffect="non-scaling-stroke"
              className="text-primary/40"
            />
            <circle
              cx={selectedPoint.x}
              cy={selectedPoint.y}
              r="4"
              vectorEffect="non-scaling-stroke"
              className="fill-background stroke-primary"
              strokeWidth="2"
            />
          </>
        )}

        {/* Invisible hit targets: the strip doubles as a way to pick a day. */}
        {points.map((p, i) => (
          <rect
            key={p.day.date}
            x={i === 0 ? 0 : p.x - W / (points.length - 1) / 2}
            y="0"
            width={W / (points.length - 1)}
            height={H}
            fill="transparent"
            className="cursor-pointer"
            onClick={() => onSelectDate(p.day.date)}
          >
            <title>{`${displayDayNumber(p.day.date)} · ${mask(formatCurrency(p.day.ending_balance, currency, locale))}`}</title>
          </rect>
        ))}
      </svg>
    </div>
  )
}

// The activity strip answers the other monthly question: how much came in and went
// out each day. Actual amounts are solid bars around a zero axis; projected amounts
// stack on top as dashed violet outlines so a forecasted bill never reads as settled.
function ActivityBars({
  days,
  currency,
  locale,
  mask,
  selectedDate,
  onSelectDate,
}: {
  days: TransactionCalendarDay[]
  currency: string
  locale: string
  mask: (value: string) => string
  selectedDate: string
  onSelectDate: (date: string) => void
}) {
  const { t } = useTranslation()
  const W = 1000
  const H = 120
  const data = useMemo(() => activityChartData(days), [days])

  if (days.length === 0) return null

  if (!data.hasActivity) {
    return (
      <div className="border-b border-border px-4 pb-3 pt-2 sm:px-5">
        <p className="mb-1 text-[11px] font-semibold uppercase tracking-wide text-muted-foreground">
          {t('transactions.calendarActivityTrend')}
        </p>
        <p className="flex h-16 items-center justify-center text-sm text-muted-foreground">
          {t('transactions.calendarNoActivity')}
        </p>
      </div>
    )
  }

  const totalSpan = data.maxUp + data.maxDown || 1
  // Leave breathing room so the tallest bar never touches the strip edges.
  const scale = (H * 0.92) / totalSpan
  const axisY = data.maxUp * scale + H * 0.04
  const slot = W / data.days.length
  const barW = slot * 0.55

  const barHeight = (value: number) => (value > 0 ? Math.max(value * scale, 1.5) : 0)

  const tooltipFor = (activity: (typeof data.days)[number]) => {
    const amount = (value: number) => mask(compactCurrency(value, currency, locale))
    const actualParts: string[] = []
    if (activity.actualIncome > 0) actualParts.push(`${t('transactions.summaryIncome')} ${ltrAmount(`+${amount(activity.actualIncome)}`)}`)
    if (activity.actualExpense !== 0) actualParts.push(`${t('transactions.summaryExpenses')} ${ltrAmount(`${expenseSign(activity.actualExpense)}${amount(Math.abs(activity.actualExpense))}`)}`)
    const projectedParts: string[] = []
    if (activity.projectedIncome > 0) projectedParts.push(ltrAmount(`+${amount(activity.projectedIncome)}`))
    if (activity.projectedExpense !== 0) projectedParts.push(ltrAmount(`${expenseSign(activity.projectedExpense)}${amount(Math.abs(activity.projectedExpense))}`))
    const segments = [
      String(displayDayNumber(activity.date)),
      actualParts.length > 0 ? actualParts.join(' · ') : t('transactions.calendarNoMovements'),
    ]
    if (projectedParts.length > 0) {
      segments.push(`${t('transactions.calendarProjected')} ${projectedParts.join(' · ')}`)
    }
    return segments.join(' · ')
  }

  return (
    <div className="border-b border-border px-4 pb-3 pt-2 sm:px-5">
      <p className="mb-1 text-[11px] font-semibold uppercase tracking-wide text-muted-foreground">
        {t('transactions.calendarActivityTrend')}
      </p>
      <svg
        viewBox={`0 0 ${W} ${H}`}
        preserveAspectRatio="none"
        className="h-16 w-full overflow-visible"
        role="img"
        aria-label={t('transactions.calendarActivityTrend')}
      >
        <line
          x1="0"
          x2={W}
          y1={axisY}
          y2={axisY}
          stroke="currentColor"
          strokeWidth="1"
          vectorEffect="non-scaling-stroke"
          className="text-border"
        />

        {data.days.map((activity, i) => {
          const x = slot * i + (slot - barW) / 2
          const selected = activity.date === selectedDate
          const actualIncomeH = barHeight(activity.actualUp)
          const actualExpenseH = barHeight(activity.actualDown)
          const projectedIncomeH = barHeight(activity.projectedUp)
          const projectedExpenseH = barHeight(activity.projectedDown)
          return (
            <g key={activity.date}>
              {selected && (
                <line
                  x1={slot * i + slot / 2}
                  x2={slot * i + slot / 2}
                  y1="0"
                  y2={H}
                  stroke="currentColor"
                  strokeWidth="1"
                  vectorEffect="non-scaling-stroke"
                  className="text-primary/40"
                />
              )}
              {actualIncomeH > 0 && (
                <rect
                  x={x}
                  y={axisY - actualIncomeH}
                  width={barW}
                  height={actualIncomeH}
                  className="fill-emerald-500/80 dark:fill-emerald-400/80"
                />
              )}
              {projectedIncomeH > 0 && (
                <rect
                  x={x}
                  y={axisY - actualIncomeH - projectedIncomeH}
                  width={barW}
                  height={projectedIncomeH}
                  strokeWidth="1"
                  strokeDasharray="3 2"
                  vectorEffect="non-scaling-stroke"
                  className="fill-violet-500/10 stroke-violet-500 dark:stroke-violet-400"
                />
              )}
              {actualExpenseH > 0 && (
                <rect
                  x={x}
                  y={axisY}
                  width={barW}
                  height={actualExpenseH}
                  className="fill-rose-500/80 dark:fill-rose-400/80"
                />
              )}
              {projectedExpenseH > 0 && (
                <rect
                  x={x}
                  y={axisY + actualExpenseH}
                  width={barW}
                  height={projectedExpenseH}
                  strokeWidth="1"
                  strokeDasharray="3 2"
                  vectorEffect="non-scaling-stroke"
                  className="fill-violet-500/10 stroke-violet-500 dark:stroke-violet-400"
                />
              )}
              {/* Full-height hit target: bars can be a couple of pixels tall, so the
                  clickable/focusable area is the whole day column, keyboard included. */}
              <rect
                x={slot * i}
                y="0"
                width={slot}
                height={H}
                fill="transparent"
                role="button"
                tabIndex={0}
                aria-label={tooltipFor(activity)}
                aria-pressed={selected}
                className="cursor-pointer focus:outline-none focus-visible:fill-primary/10"
                onClick={() => onSelectDate(activity.date)}
                onKeyDown={(event) => {
                  if (event.key === 'Enter' || event.key === ' ') {
                    event.preventDefault()
                    onSelectDate(activity.date)
                  }
                }}
              >
                <title>{tooltipFor(activity)}</title>
              </rect>
            </g>
          )
        })}
      </svg>
    </div>
  )
}

function CalendarLegend({ compact = false }: { compact?: boolean }) {
  const { t } = useTranslation()
  return (
    <div className="flex flex-wrap items-center gap-x-2.5 gap-y-1 text-[11px] text-muted-foreground" role="group" aria-label={t('transactions.calendarLegend')}>
      {!compact && <span className="font-semibold uppercase tracking-wide">{t('transactions.calendarLegend')}</span>}
      <LegendItem tone="income" label={t('transactions.summaryIncome')} compact={compact} />
      <LegendItem tone="expense" label={t('transactions.summaryExpenses')} compact={compact} />
      <LegendItem tone="transfer" label={t('transactions.transfer')} compact={compact}>
        <ArrowLeftRight size={9} />
      </LegendItem>
      <LegendItem tone="projected" label={t('transactions.calendarProjected')} compact={compact}>
        <CalendarDays size={9} />
      </LegendItem>
    </div>
  )
}

function SegmentedToggle<T extends string>({
  value,
  onChange,
  options,
  label,
}: {
  value: T
  onChange: (value: T) => void
  options: Array<{ value: T; label: string }>
  label: string
}) {
  return (
    <div className="inline-flex items-center gap-1 rounded-lg border border-border bg-muted/30 p-0.5 text-xs" role="group" aria-label={label}>
      {options.map((option) => (
        <button
          key={option.value}
          type="button"
          onClick={() => onChange(option.value)}
          className={cn(
            'rounded-md px-2.5 py-1 font-semibold text-muted-foreground transition-colors hover:text-foreground focus:outline-none focus:ring-2 focus:ring-primary/40',
            value === option.value && 'bg-card text-foreground shadow-sm dark:bg-background',
          )}
          aria-pressed={value === option.value}
        >
          {option.label}
        </button>
      ))}
    </div>
  )
}

function CalendarDateBasisToggle({
  value,
  onChange,
}: {
  value: CalendarDateBasis
  onChange: (value: CalendarDateBasis) => void
}) {
  const { t } = useTranslation()
  return (
    <SegmentedToggle
      value={value}
      onChange={onChange}
      label={t('transactions.date')}
      options={[
        { value: 'reporting', label: t('transactions.reportingDate') },
        { value: 'bank', label: t('transactions.bankDate') },
      ]}
    />
  )
}


function CalendarDensityToggle({ value, onChange }: { value: CalendarDensity; onChange: (value: CalendarDensity) => void }) {
  const { t } = useTranslation()
  return (
    <SegmentedToggle
      value={value}
      onChange={onChange}
      label={t('transactions.calendarDensity')}
      options={[
        { value: 'compact', label: t('transactions.calendarCompact') },
        { value: 'detailed', label: t('transactions.calendarDetailed') },
      ]}
    />
  )
}

function CalendarMetricToggle({ value, onChange }: { value: CalendarMetric; onChange: (value: CalendarMetric) => void }) {
  const { t } = useTranslation()
  return (
    <SegmentedToggle
      value={value}
      onChange={onChange}
      label={t('transactions.calendarMetric')}
      options={[
        { value: 'balance', label: t('transactions.calendarBalanceMode') },
        { value: 'activity', label: t('transactions.calendarActivityMode') },
      ]}
    />
  )
}

function LegendItem({ tone, label, compact, children }: { tone: CalendarMarkerTone; label: string; compact: boolean; children?: ReactNode }) {
  return (
    <span className="inline-flex items-center gap-1 whitespace-nowrap">
      <BadgeDot tone={tone} label={label} compact={compact}>{children}</BadgeDot>
      <span>{label}</span>
    </span>
  )
}

function DayCell({
  day,
  selected,
  today,
  currency,
  locale,
  mask,
  density,
  metric,
  onSelect,
  className,
}: {
  day: TransactionCalendarDay
  selected: boolean
  today: boolean
  currency: string
  locale: string
  mask: (value: string) => string
  density: CalendarDensity
  metric: CalendarMetric
  onSelect: () => void
  className?: string
}) {
  const { t } = useTranslation()
  // The negative-balance warning belongs to the balance metric; activity mode has
  // no running balance to warn about.
  const isLowBalance = metric === 'balance' && day.ending_balance < 0
  const detailed = density === 'detailed'
  const previewItems = detailed ? topItemsBySize(day.items, 3) : []
  const moreCount = detailed ? Math.max(0, day.items.length - previewItems.length) : 0
  return (
    <div
      role="button"
      tabIndex={0}
      onClick={onSelect}
      onKeyDown={(event) => {
        if (event.key === 'Enter' || event.key === ' ') {
          event.preventDefault()
          onSelect()
        }
      }}
      className={cn(
        // Column flex so a quiet day's marker can claim the leftover height and
        // sit in the middle of the cell instead of hanging under the date.
        'flex flex-col border-e border-b border-border p-3 text-start transition-colors hover:bg-muted/30 focus:outline-none focus:ring-2 focus:ring-inset focus:ring-primary/40',
        detailed ? 'min-h-44' : 'min-h-24',
        !day.in_month && 'bg-muted/20 text-muted-foreground',
        day.in_month && isLowBalance && 'bg-rose-50/60 dark:bg-rose-950/20',
        // Selection is a ring, not a fill, on low-balance days: tinting the cell
        // would hide the negative-balance warning exactly when the user opens it.
        // Inset so the container's overflow-hidden never clips it on edge rows.
        selected && 'z-10 ring-2 ring-inset ring-primary/70',
        selected && !isLowBalance && 'bg-primary/5 dark:bg-primary/10',
        className,
      )}
    >
      <div className="flex items-center justify-between gap-1">
        <span className={cn(
          'inline-flex size-6 shrink-0 items-center justify-center rounded-full text-sm font-bold tabular-nums',
          today && 'bg-primary text-primary-foreground',
          !today && day.in_month && 'text-foreground',
          !today && !day.in_month && 'text-muted-foreground',
        )}>
          {displayDayNumber(day.date)}
        </span>
        {/* Shown in both densities. The rows below only list the top few items, so on a
            busy day the badges are the only thing reporting the income, transfer or
            projection buried in the "+N more". */}
        <CalendarBadges day={day} />
      </div>

      {metric === 'balance' ? (
        /* The balance is plain text on an ordinary day. Almost every day repeats
            yesterday's number, so making all of them loud buries the days that matter.
            Negative days keep the pill; the day it first turns negative is called out
            in words above the grid rather than with an icon nobody can decode. */
        <div className="mt-3 flex items-center gap-1">
          <p
            title={mask(formatCurrency(day.ending_balance, currency, locale))}
            className={cn(
              'whitespace-nowrap text-sm tabular-nums',
              isLowBalance
                ? 'rounded-full border border-rose-300 bg-rose-100 px-1.5 py-0.5 font-bold text-rose-700 dark:border-rose-500/50 dark:bg-rose-500/15 dark:text-rose-300'
                : 'font-semibold text-muted-foreground',
            )}
          >
            {mask(compactCurrency(day.ending_balance, currency, locale))}
          </p>
        </div>
      ) : (
        <DayCellActivity day={day} currency={currency} locale={locale} mask={mask} />
      )}

      {detailed && previewItems.length > 0 && (
        <div className="mt-3 space-y-1.5 pe-1">
          {previewItems.map((item) => (
            <DayPreviewRow
              key={`${item.kind}-${item.id ?? item.recurring_id}-${item.date}`}
              item={item}
              locale={locale}
              mask={mask}
            />
          ))}
          {moreCount > 0 && (
            <p className="truncate text-[11px] font-semibold text-muted-foreground">
              {t('transactions.calendarMoreItems', { count: moreCount })}
            </p>
          )}
        </div>
      )}
    </div>
  )
}

function DayPreviewRow({
  item,
  locale,
  mask,
}: {
  item: TransactionCalendarItem
  locale: string
  mask: (value: string) => string
}) {
  const amount = signedAmount(item)
  const label = [item.description, item.category_name].filter(Boolean).join(' · ')
  return (
    <div
      title={label}
      className={cn(
        'flex items-center gap-1.5 rounded-md px-1.5 py-1 text-[11px] shadow-sm',
        item.kind === 'projected'
          ? 'border border-dashed border-violet-400/70 bg-violet-500/5 dark:border-violet-400/50'
          : 'bg-background/45 dark:bg-background/25',
      )}
    >
      {item.has_category_lines
        ? <SplitCategoryIcon size="xs" />
        : <CategoryIcon icon={item.category_icon ?? undefined} color={item.category_color ?? undefined} size="xs" />}
      <span
        className={cn(
          'min-w-0 flex-1 truncate text-end font-bold tabular-nums whitespace-nowrap',
          amount >= 0 ? 'text-emerald-600 dark:text-emerald-400' : 'text-rose-600 dark:text-rose-400',
        )}
      >
        {mask(ltrAmount(`${amount >= 0 ? '+' : '−'}${compactCurrency(Math.abs(item.amount), item.currency, locale)}`))}
      </span>
    </div>
  )
}

// Activity cells report what actually moved: green income and red expense, real
// amounts only. Projected amounts get a secondary violet line so a forecast never
// blends into settled money. A day with nothing at all gets a centred dash rather
// than a sentence: in a quiet month the same string repeated 30 times is noise,
// and the eye should land on the days that moved. A day whose only entry is a
// projection is not empty, so it shows the violet figure and no dash.
function DayCellActivity({
  day,
  currency,
  locale,
  mask,
}: {
  day: TransactionCalendarDay
  currency: string
  locale: string
  mask: (value: string) => string
}) {
  const { t } = useTranslation()
  const activity = dayActivity(day)
  const projectedParts = [
    activity.projectedIncome > 0 ? mask(ltrAmount(`+${compactCurrency(activity.projectedIncome, currency, locale)}`)) : null,
    activity.projectedExpense !== 0 ? mask(ltrAmount(`${expenseSign(activity.projectedExpense)}${compactCurrency(Math.abs(activity.projectedExpense), currency, locale)}`)) : null,
  ].filter(Boolean)

  if (!activity.hasActual && !activity.hasProjected) {
    return (
      <div className="flex flex-1 items-center justify-center text-muted-foreground/40">
        <Minus size={16} aria-hidden="true" />
        {/* The dash carries no meaning on its own, so the sentence stays for
            screen readers and keeps the string translated in every locale. */}
        <span className="sr-only">{t('transactions.calendarNoMovements')}</span>
      </div>
    )
  }

  return (
    <div className="mt-3 space-y-0.5">
      {activity.hasActual && (
        <p className="flex flex-wrap items-center gap-x-1.5 text-sm font-semibold tabular-nums">
          {activity.actualIncome > 0 && (
            <span className="text-emerald-600 dark:text-emerald-400">
              {mask(ltrAmount(`+${compactCurrency(activity.actualIncome, currency, locale)}`))}
            </span>
          )}
          {activity.actualExpense !== 0 && (
            <span className="text-rose-600 dark:text-rose-400">
              {mask(ltrAmount(`${expenseSign(activity.actualExpense)}${compactCurrency(Math.abs(activity.actualExpense), currency, locale)}`))}
            </span>
          )}
        </p>
      )}
      {projectedParts.length > 0 && (
        <p
          title={t('transactions.calendarProjected')}
          className="text-[11px] font-semibold tabular-nums text-violet-600 dark:text-violet-300"
        >
          {projectedParts.join(' · ')}
        </p>
      )}
    </div>
  )
}

// Markers stay on one line beside the day number. A cell header is ~100px wide and the
// date takes 28px, so the four badges are sized to fit the remainder rather than wrap
// onto a second row, which used to push the balance chip down. They render the same
// in both metrics so a day always reads the same way regardless of the toggle.
function CalendarBadges({ day, compact = false }: { day: TransactionCalendarDay; compact?: boolean }) {
  const { t } = useTranslation()
  return (
    <div className={cn('flex shrink-0 items-center gap-0.5', compact && 'min-h-1.5')}>
      {day.has_income && <BadgeDot tone="income" label={t('transactions.summaryIncome')} compact={compact} />}
      {day.has_expense && <BadgeDot tone="expense" label={t('transactions.summaryExpenses')} compact={compact} />}
      {day.has_transfer && (
        <BadgeDot tone="transfer" label={t('transactions.transfer')} compact={compact}>
          <ArrowLeftRight size={9} />
        </BadgeDot>
      )}
      {day.projected_count > 0 && (
        <BadgeDot tone="projected" label={t('transactions.calendarProjected')} compact={compact}>
          <CalendarDays size={9} />
        </BadgeDot>
      )}
    </div>
  )
}

function BadgeDot({
  tone,
  label,
  compact,
  children,
}: {
  tone: CalendarMarkerTone
  label: string
  compact?: boolean
  children?: ReactNode
}) {
  if (compact) {
    return (
      <span
        aria-hidden="true"
        title={label}
        className={cn(
          'block size-1.5 shrink-0 rounded-full',
          tone === 'income' && 'bg-emerald-600 dark:bg-emerald-400',
          tone === 'expense' && 'bg-rose-600 dark:bg-rose-400',
          tone === 'transfer' && 'bg-sky-600 dark:bg-sky-400',
          tone === 'projected' && 'border border-violet-600 dark:border-violet-400',
        )}
      />
    )
  }
  return (
    <span
      title={label}
      aria-label={label}
      className={cn(
        'inline-flex size-3.5 shrink-0 items-center justify-center rounded border bg-background/80 shadow-sm',
        tone === 'income' && 'border-emerald-500/40 text-emerald-600 dark:text-emerald-400',
        tone === 'expense' && 'border-rose-500/40 text-rose-600 dark:text-rose-400',
        tone === 'transfer' && 'border-sky-500/40 text-sky-600 dark:text-sky-400',
        tone === 'projected' && 'border-violet-500/40 text-violet-600 dark:text-violet-300',
      )}
    >
      {children ?? <CircleDot size={9} />}
    </span>
  )
}

function MobileDayCell({
  day,
  selected,
  today,
  panelId,
  locale,
  metric,
  onSelect,
}: {
  day: TransactionCalendarDay
  selected: boolean
  today: boolean
  panelId?: string
  locale: string
  metric: CalendarMetric
  onSelect: (button: HTMLButtonElement) => void
}) {
  const { t } = useTranslation()
  const lowBalance = metric === 'balance' && day.in_month && day.ending_balance < 0
  const fullDate = parseLocalDate(day.date).toLocaleDateString(locale, { dateStyle: 'full' })
  const label = [
    fullDate,
    t('transactions.calendarItemCount', { count: day.actual_count + day.projected_count }),
    day.has_income && t('transactions.summaryIncome'),
    day.has_expense && t('transactions.summaryExpenses'),
    day.has_transfer && t('transactions.transfer'),
    day.projected_count > 0 && t('transactions.calendarProjected'),
  ].filter(Boolean).join(', ')

  return (
    <button
      type="button"
      onClick={(event) => onSelect(event.currentTarget)}
      aria-label={label}
      aria-pressed={selected}
      aria-current={today ? 'date' : undefined}
      aria-haspopup="dialog"
      aria-expanded={!!panelId}
      aria-controls={panelId}
      className={cn(
        'flex min-h-12 min-w-0 flex-col items-center justify-center gap-0.5 border-e border-b border-border text-foreground transition-colors nth-[7n]:border-e-0 focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-primary',
        !day.in_month && 'bg-muted/25 text-muted-foreground',
        lowBalance && 'bg-rose-50 dark:bg-rose-950/25',
        selected && 'ring-2 ring-inset ring-primary',
        selected && !lowBalance && 'bg-primary/10',
      )}
    >
      <span className={cn(
        'grid size-6 place-items-center rounded-full text-xs font-semibold tabular-nums',
        today && 'bg-primary text-primary-foreground',
      )}>{displayDayNumber(day.date)}</span>
      <CalendarBadges day={day} compact />
    </button>
  )
}

function SelectedDayDetails({
  id,
  inDialog,
  day,
  currency,
  locale,
  dateLocale,
  mask,
  metric,
  accountById,
  userCurrency,
  onOpenTransaction,
}: {
  id: string
  inDialog: boolean
  day: TransactionCalendarDay
  currency: string
  locale: string
  dateLocale: string
  mask: (value: string) => string
  metric: CalendarMetric
  accountById: Map<string, Account>
  userCurrency: string
  onOpenTransaction: (id: string) => void
}) {
  const { t } = useTranslation()
  const activity = dayActivity(day)
  const headline = metric === 'balance' ? day.ending_balance : activity.actualNet
  const headlineLabel = metric === 'balance'
    ? mask(formatCurrency(day.ending_balance, currency, locale))
    : mask(ltrAmount(`${activity.actualNet >= 0 ? '+' : '−'}${formatCurrency(Math.abs(activity.actualNet), currency, locale)}`))
  const dateLabel = parseLocalDate(day.date).toLocaleDateString(dateLocale, { weekday: 'long', day: 'numeric', month: 'long' })
  return (
    <>
      <div className={cn('shrink-0 border-b border-border px-4 py-4', inDialog && 'pe-16')}>
        <div className="flex flex-wrap items-end justify-between gap-x-3 gap-y-1 xl:flex-nowrap">
          <div className="min-w-0">
            <p className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
              {metric === 'balance' ? t('transactions.calendarSelectedDay') : t('transactions.calendarActualNet')}
            </p>
            {inDialog ? (
              <DialogTitle className="text-base font-bold leading-snug text-foreground">{dateLabel}</DialogTitle>
            ) : (
              <h3 id={`${id}-heading`} className="text-base font-bold text-foreground lg:text-lg xl:truncate">{dateLabel}</h3>
            )}
          </div>
          <p
            title={headlineLabel}
            className={cn(
              'min-w-0 text-end text-base font-bold tabular-nums [overflow-wrap:anywhere] lg:text-lg xl:shrink-0',
              headline < 0 ? 'text-rose-600 dark:text-rose-400' : 'text-emerald-600 dark:text-emerald-400',
            )}
          >
            {headlineLabel}
          </p>
        </div>
      </div>

      <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain">
        {metric === 'activity' && (
          <>
            <div className="space-y-2 border-b border-border px-4 py-3">
              <DayPanelRow
                label={t('transactions.summaryIncome')}
                value={mask(ltrAmount(`+${formatCurrency(activity.actualIncome, currency, locale)}`))}
                amount={activity.actualIncome}
              />
              <DayPanelRow
                label={t('transactions.summaryExpenses')}
                value={mask(ltrAmount(`${expenseSign(activity.actualExpense)}${formatCurrency(Math.abs(activity.actualExpense), currency, locale)}`))}
                amount={-activity.actualExpense}
              />
              {day.has_transfer && (
                <p className="flex items-center gap-1.5 pt-0.5 text-xs text-muted-foreground">
                  <ArrowLeftRight size={12} className="shrink-0 text-sky-600 dark:text-sky-400" />
                  {t('transactions.calendarTransfersExcluded')}
                </p>
              )}
            </div>

            {/* A second group of the same rows rather than a callout box. The
                divider and the violet section label already say these figures are
                forecasts, and the amounts keep the colour of their direction so
                they read the same way as the projected rows listed below. */}
            {activity.hasProjected && (
              <div className="space-y-2 border-b border-border px-4 py-3">
                <p className="text-xs font-semibold uppercase tracking-wide text-violet-600 dark:text-violet-400">
                  {t('transactions.calendarProjected')}
                </p>
                {activity.projectedIncome > 0 && (
                  <DayPanelRow
                    label={t('transactions.summaryIncome')}
                    value={mask(ltrAmount(`+${formatCurrency(activity.projectedIncome, currency, locale)}`))}
                    amount={activity.projectedIncome}
                  />
                )}
                {activity.projectedExpense !== 0 && (
                  <DayPanelRow
                    label={t('transactions.summaryExpenses')}
                    value={mask(ltrAmount(`${expenseSign(activity.projectedExpense)}${formatCurrency(Math.abs(activity.projectedExpense), currency, locale)}`))}
                    amount={-activity.projectedExpense}
                  />
                )}
                {activity.projectedIncome > 0 && activity.projectedExpense !== 0 && (
                  <DayPanelRow
                    label={t('transactions.summaryNet')}
                    value={mask(ltrAmount(`${activity.projectedNet >= 0 ? '+' : '−'}${formatCurrency(Math.abs(activity.projectedNet), currency, locale)}`))}
                    amount={activity.projectedNet}
                  />
                )}
              </div>
            )}
          </>
        )}

        <div className="divide-y divide-border">
          {day.items.length === 0 ? (
            <p className="px-4 py-8 text-sm text-muted-foreground text-center">{t('transactions.calendarNoItems')}</p>
          ) : (
            day.items.map((item) => (
              <CalendarItemRow
                key={`${item.kind}-${item.id ?? item.recurring_id}-${item.date}`}
                item={item}
                account={item.account_id ? accountById.get(item.account_id) : undefined}
                locale={locale}
                userCurrency={userCurrency}
                mask={mask}
                onOpenTransaction={onOpenTransaction}
              />
            ))
          )}
        </div>
      </div>
    </>
  )
}

// One label/value line, the shape the rest of the panel and the page already use.
// `amount` only picks the colour, so the caller stays free to format the string.
function DayPanelRow({ label, value, amount }: { label: string; value: string; amount: number }) {
  return (
    <div className="flex items-center justify-between gap-3 text-sm">
      <span className="text-muted-foreground">{label}</span>
      <span
        className={cn(
          'font-semibold tabular-nums',
          amount < 0 ? 'text-rose-600 dark:text-rose-400' : 'text-emerald-600 dark:text-emerald-400',
        )}
      >
        {value}
      </span>
    </div>
  )
}

// Mirrors MobileTransactionRow so a transaction reads the same in the list and
// in the calendar: category icon, description with inline badges, account row,
// colour-coded signed amount with the primary-currency conversion underneath.
function CalendarItemRow({
  item,
  account,
  locale,
  userCurrency,
  mask,
  onOpenTransaction,
}: {
  item: TransactionCalendarItem
  account: Account | undefined
  locale: string
  userCurrency: string
  mask: (value: string) => string
  onOpenTransaction: (id: string) => void
}) {
  const { t } = useTranslation()
  const interactive = isCalendarItemInteractive(item)
  const amountColor = item.is_ignored
    ? 'text-gray-500'
    : item.type === 'credit'
      ? 'text-emerald-600'
      : 'text-rose-500'
  return (
    <button
      type="button"
      disabled={!interactive}
      onClick={() => { if (item.id) onOpenTransaction(item.id) }}
      className={cn(
        'w-full flex items-center gap-3 ps-3 pe-3 py-3 text-start',
        interactive
          ? 'hover:bg-muted/50 active:bg-muted/60 transition-colors'
          : 'cursor-default opacity-80',
      )}
    >
      <div className="shrink-0">
        {item.has_category_lines
          ? <SplitCategoryIcon size="md" />
          : <CategoryIcon icon={item.category_icon ?? undefined} color={item.category_color ?? undefined} size="md" />}
      </div>
      <div className="min-w-0 flex-1">
        <div className="flex items-center gap-1.5">
          <p className="text-sm font-semibold text-foreground truncate leading-tight">{item.description}</p>
          {item.has_category_lines && (
            <span className="inline-flex items-center text-[9px] font-semibold uppercase tracking-wide text-violet-700 bg-violet-50 border border-violet-200 dark:bg-violet-950/40 dark:text-violet-300 dark:border-violet-900 px-1 py-0.5 rounded-full shrink-0">
              {t('categoryLines.badgeShort')}
            </span>
          )}
          {item.kind === 'projected' && item.source === 'recurring' && item.status !== 'pending' && (
            <ProjectedTransactionBadge />
          )}
          {item.is_transfer && (
            <ArrowLeftRight className="h-3 w-3 text-blue-600 shrink-0" />
          )}
          {item.is_ignored && (
            <EyeClosed className="h-3 w-3 text-gray-500 shrink-0" />
          )}
          {item.exclude_from_pnl && !item.is_ignored && (
            <ChartNoAxesColumn
              className="h-3 w-3 text-slate-500 shrink-0"
              aria-label={t('transactions.excludedFromReports')}
            />
          )}
          {shouldShowPendingBadge(item) && (
            <span
              title={t('transactions.pending')}
              className="shrink-0 inline-flex items-center justify-center rounded-full border border-amber-200 bg-amber-50 p-0.5 dark:border-amber-500/30 dark:bg-amber-500/10"
            >
              <Clock size={12} className="text-amber-500" role="img" aria-label={t('transactions.pending')} />
            </span>
          )}
        </div>
        {(account || item.account_name) && (
          <div className="flex items-center gap-1.5 mt-0.5">
            {account && <AccountIcon account={account} size="xs" />}
            <span className="text-xs text-muted-foreground truncate">
              {account ? getAccountName(account) : item.account_name}
            </span>
          </div>
        )}
      </div>
      <div className="shrink-0 text-end">
        <span className={cn('text-sm font-bold tabular-nums', amountColor)}>
          {mask(ltrAmount(`${item.is_ignored ? ' ' : item.type === 'credit' ? '+' : '−'}${formatCurrency(Math.abs(item.amount), item.currency, locale)}`))}
        </span>
        {item.amount_primary != null && item.currency !== userCurrency && (
          <div className="text-[10px] text-muted-foreground tabular-nums mt-0.5">
            {mask(formatCurrency(Math.abs(item.amount_primary), userCurrency, locale))}
          </div>
        )}
      </div>
    </button>
  )
}
