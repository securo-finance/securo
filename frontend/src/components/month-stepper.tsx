import { Hint } from '@/components/ui/tooltip'
import { useState } from 'react'
import { ChevronLeft, ChevronRight } from 'lucide-react'
import { useTranslation } from 'react-i18next'
import { shiftMonth, monthLabel } from '@/lib/month-utils'
import { Popover, PopoverTrigger, PopoverContent } from '@/components/ui/popover'
import { MonthPicker } from '@/components/ui/monthpicker'
import { resolveDateFnsLocale } from '@/lib/date-fns-locale'
import { cn } from '@/lib/utils'

interface MonthStepperProps {
  /** Selected month as `"YYYY-MM"`. */
  value: string
  /** Called with the new `"YYYY-MM"` when the user steps to another month. */
  onChange: (yearMonth: string) => void
  /** BCP-47 locale for the month label (e.g. "pt-BR", "en-US"). */
  locale?: string
  /** Names a month otherwise than by its calendar name (ADR 0105: its dates). */
  formatLabel?: (yearMonth: string, locale: string) => string
  /** Accessible labels for the prev/next buttons. */
  prevLabel?: string
  nextLabel?: string
}

/**
 * Compact month stepper: `‹  Month Year  ›`. Stateless — it only renders the
 * given month and emits onChange. Wiring (URL/date-range/query) lives in the
 * parent so the stepper stays a single source of truth on top of existing filters.
 */
export function MonthStepper({ value, onChange, locale = 'pt-BR', prevLabel, nextLabel, formatLabel }: MonthStepperProps) {
  const { t } = useTranslation()
  const [open, setOpen] = useState(false)
  const previousLabel = prevLabel ?? t('common.previous')
  const followingLabel = nextLabel ?? t('common.next')
  const label = (formatLabel ?? monthLabel)(value, locale).replace(/^\w/, (c) => c.toUpperCase())
  const [year, month] = value.split('-').map(Number)
  const compactLabel = formatLabel
    ? label
    : new Date(year, month - 1, 2).toLocaleDateString(locale, {
        month: '2-digit',
        year: 'numeric',
      })
  const dateFnsLocale = resolveDateFnsLocale(locale)

  return (
    <div className="flex items-center gap-1 min-w-0">
      <Hint label={previousLabel}>
        <button
          type="button"
          aria-label={previousLabel}
          className="flex size-10 shrink-0 items-center justify-center rounded-lg border border-border bg-card text-muted-foreground hover:text-foreground hover:bg-muted/50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring transition-all text-base cursor-pointer sm:size-8"
          onClick={() => onChange(shiftMonth(value, -1))}
        >
          <ChevronLeft aria-hidden="true" className="size-4 rtl:rotate-180" />
        </button>
      </Hint>
      <Popover open={open} onOpenChange={setOpen}>
        <Hint label={label}>
          <PopoverTrigger asChild>
            <button
              type="button"
              aria-label={label}
              // Dates are longer than a month and a year: on a phone they wrap
              // rather than push the next button off the screen.
              className={cn(
                'inline-flex min-h-10 min-w-0 flex-1 items-center justify-center rounded-lg border border-border bg-card px-2 py-1.5 text-center text-sm text-foreground transition-all hover:bg-muted/50 sm:min-h-0 sm:min-w-[160px] sm:flex-none sm:px-3 sm:whitespace-nowrap',
                !formatLabel && 'whitespace-nowrap',
              )}
            >
              <span className="sm:hidden">{compactLabel}</span>
              <span className="hidden sm:inline">{label}</span>
            </button>
          </PopoverTrigger>
        </Hint>
        <PopoverContent align="center" className="w-auto p-0">
          <MonthPicker
            locale={dateFnsLocale}
            selectedMonth={new Date(`${value}-01T00:00:00`)}
            onMonthSelect={(date) => {
              if (!date) return
              const newMonth = `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}`
              onChange(newMonth)
              setOpen(false)
            }}
          />
        </PopoverContent>
      </Popover>
      <Hint label={followingLabel}>
        <button
          type="button"
          aria-label={followingLabel}
          className="flex size-10 shrink-0 items-center justify-center rounded-lg border border-border bg-card text-muted-foreground hover:text-foreground hover:bg-muted/50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring transition-all text-base cursor-pointer sm:size-8"
          onClick={() => onChange(shiftMonth(value, 1))}
        >
          <ChevronRight aria-hidden="true" className="size-4 rtl:rotate-180" />
        </button>
      </Hint>
    </div>
  )
}
