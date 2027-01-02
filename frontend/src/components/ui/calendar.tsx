import { useTranslation } from 'react-i18next'
import { Hint } from '@/components/ui/tooltip'
import { useState } from 'react'
import {
  startOfMonth,
  endOfMonth,
  startOfWeek,
  endOfWeek,
  addDays,
  addMonths,
  subMonths,
  addYears,
  subYears,
  isSameMonth,
  isSameDay,
  isToday,
  startOfDay,
  format,
  setMonth as dfSetMonth,
  setYear as dfSetYear,
  type Locale,
} from 'date-fns'
import { ChevronLeftIcon, ChevronRightIcon } from 'lucide-react'
import { cn } from '@/lib/utils'

interface CalendarProps {
  mode?: 'single'
  selected?: Date
  defaultMonth?: Date
  locale?: Locale
  onSelect?: (date: Date | undefined) => void
  className?: string
  /** Days before this one cannot be picked. */
  minDate?: Date
  /** Days after this one cannot be picked. */
  maxDate?: Date
}

type View = 'days' | 'months' | 'years'
const YEAR_PAGE_SIZE = 12

function Calendar({
  selected,
  defaultMonth,
  locale,
  onSelect,
  className,
  minDate,
  maxDate,
}: CalendarProps) {
  const { t } = useTranslation()
  const firstDay = minDate ? startOfDay(minDate) : undefined
  const lastDay = maxDate ? startOfDay(maxDate) : undefined
  const [viewMonth, setViewMonth] = useState(defaultMonth ?? selected ?? new Date())
  const [view, setView] = useState<View>('days')

  const currentYear = viewMonth.getFullYear()
  const yearPageStart = Math.floor(currentYear / YEAR_PAGE_SIZE) * YEAR_PAGE_SIZE

  const goPrev = () => {
    if (view === 'days') setViewMonth(subMonths(viewMonth, 1))
    else if (view === 'months') setViewMonth(subYears(viewMonth, 1))
    else setViewMonth(subYears(viewMonth, YEAR_PAGE_SIZE))
  }
  const goNext = () => {
    if (view === 'days') setViewMonth(addMonths(viewMonth, 1))
    else if (view === 'months') setViewMonth(addYears(viewMonth, 1))
    else setViewMonth(addYears(viewMonth, YEAR_PAGE_SIZE))
  }

  const headerLabel =
    view === 'days'
      ? format(viewMonth, 'LLLL yyyy', { locale })
      : view === 'months'
        ? format(viewMonth, 'yyyy', { locale })
        : `${yearPageStart} – ${yearPageStart + YEAR_PAGE_SIZE - 1}`

  const onHeaderClick = () => {
    if (view === 'days') setView('months')
    else if (view === 'months') setView('years')
  }

  const monthStart = startOfMonth(viewMonth)
  const monthEnd = endOfMonth(viewMonth)
  const calStart = startOfWeek(monthStart, { locale })
  const calEnd = endOfWeek(monthEnd, { locale })

  const weeks: Date[][] = []
  let day = calStart
  while (day <= calEnd) {
    const week: Date[] = []
    for (let i = 0; i < 7; i++) {
      week.push(day)
      day = addDays(day, 1)
    }
    weeks.push(week)
  }

  const weekdayLabels: string[] = []
  for (let i = 0; i < 7; i++) {
    weekdayLabels.push(format(addDays(calStart, i), 'EEEEEE', { locale }))
  }

  return (
    <div className={cn('p-3 w-[252px]', className)}>
      {/* Header: nav + caption */}
      <div className="flex items-center justify-between mb-3">
        <Hint label={t('common.previous')}>
          <button
            type="button"
            aria-label={t('common.previous')}
            // Keep initial popup focus without opening a hint that consumes Escape.
            onFocus={(event) => event.preventDefault()}
            onClick={goPrev}
            className="size-7 inline-flex items-center justify-center rounded-lg border border-border bg-transparent text-muted-foreground hover:text-foreground hover:bg-muted/50 transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            <ChevronLeftIcon className="size-4" />
          </button>
        </Hint>
        <button
          type="button"
          onClick={onHeaderClick}
          disabled={view === 'years'}
          className={cn(
            'text-sm font-medium text-foreground capitalize px-2 py-1 rounded-md transition-colors',
            view !== 'years' && 'hover:bg-muted/60 cursor-pointer',
            view === 'years' && 'cursor-default',
          )}
        >
          {headerLabel}
        </button>
        <Hint label={t('common.next')}>
          <button
            type="button"
            aria-label={t('common.next')}
            // Keep initial popup focus without opening a hint that consumes Escape.
            onFocus={(event) => event.preventDefault()}
            onClick={goNext}
            className="size-7 inline-flex items-center justify-center rounded-lg border border-border bg-transparent text-muted-foreground hover:text-foreground hover:bg-muted/50 transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
          >
            <ChevronRightIcon className="size-4" />
          </button>
        </Hint>
      </div>

      {view === 'days' && (
        <>
          <div className="grid grid-cols-7 mb-1">
            {weekdayLabels.map((label, i) => (
              <div key={i} className="text-center text-[11px] font-medium text-muted-foreground py-1">
                {label}
              </div>
            ))}
          </div>
          {/* Keep six weeks of space so a shorter month never moves the popup
              or makes its collision handling switch sides. */}
          <div className="grid grid-cols-7 min-h-48 content-start">
            {weeks.map((week, wi) =>
              week.map((d, di) => {
                const inMonth = isSameMonth(d, viewMonth)
                const isSelected = selected && isSameDay(d, selected)
                const today = isToday(d)
                const outOfRange =
                  (firstDay !== undefined && d < firstDay) || (lastDay !== undefined && d > lastDay)

                return (
                  <button
                    key={`${wi}-${di}`}
                    type="button"
                    aria-pressed={Boolean(isSelected)}
                    disabled={outOfRange}
                    onClick={() => onSelect?.(d)}
                    className={cn(
                      'size-8 inline-flex items-center justify-center rounded-lg text-sm transition-colors',
                      'disabled:opacity-30 disabled:pointer-events-none',
                      !inMonth && !isSelected && 'text-muted-foreground hover:bg-muted/60',
                      inMonth && !isSelected && 'text-foreground hover:bg-muted/60',
                      today && !isSelected && 'bg-accent text-accent-foreground font-medium',
                      isSelected && 'bg-foreground text-card hover:bg-accent hover:text-accent-foreground font-semibold',
                    )}
                  >
                    {d.getDate()}
                  </button>
                )
              }),
            )}
          </div>
        </>
      )}

      {view === 'months' && (
        <div className="grid grid-cols-3 gap-1">
          {Array.from({ length: 12 }).map((_, i) => {
            const monthDate = dfSetMonth(viewMonth, i)
            const isCurrent =
              selected &&
              selected.getFullYear() === monthDate.getFullYear() &&
              selected.getMonth() === i
            return (
              <Hint key={i} label={format(monthDate, 'LLLL yyyy', { locale })}>
                <button
                  type="button"
                  onClick={() => {
                    setViewMonth(monthDate)
                    setView('days')
                  }}
                  className={cn(
                    'h-10 rounded-lg text-sm capitalize transition-colors',
                    isCurrent
                      ? 'bg-foreground text-card hover:bg-accent hover:text-accent-foreground font-semibold'
                      : 'text-foreground hover:bg-muted/60',
                  )}
                >
                  {format(monthDate, 'MMM', { locale })}
                </button>
              </Hint>
            )
          })}
        </div>
      )}

      {view === 'years' && (
        <div className="grid grid-cols-3 gap-1">
          {Array.from({ length: YEAR_PAGE_SIZE }).map((_, i) => {
            const y = yearPageStart + i
            const isCurrent = selected && selected.getFullYear() === y
            return (
              <button
                key={y}
                type="button"
                onClick={() => {
                  setViewMonth(dfSetYear(viewMonth, y))
                  setView('months')
                }}
                className={cn(
                  'h-10 rounded-lg text-sm transition-colors',
                  isCurrent
                    ? 'bg-foreground text-card hover:bg-accent hover:text-accent-foreground font-semibold'
                    : 'text-foreground hover:bg-muted/60',
                )}
              >
                {y}
              </button>
            )
          })}
        </div>
      )}
    </div>
  )
}

export { Calendar }
export type { CalendarProps }
