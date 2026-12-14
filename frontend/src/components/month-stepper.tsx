import { useState } from 'react'
import { ChevronLeft, ChevronRight } from 'lucide-react'
import { useTranslation } from 'react-i18next'
import { shiftMonth, monthLabel } from '@/lib/month-utils'
import { Popover, PopoverTrigger, PopoverContent } from '@/components/ui/popover'
import { MonthPicker } from '@/components/ui/monthpicker'
import { resolveDateFnsLocale } from '@/lib/date-fns-locale'

interface MonthStepperProps {
  /** Selected month as `"YYYY-MM"`. */
  value: string
  /** Called with the new `"YYYY-MM"` when the user steps to another month. */
  onChange: (yearMonth: string) => void
  /** BCP-47 locale for the month label (e.g. "pt-BR", "en-US"). */
  locale?: string
  /** Accessible labels for the prev/next buttons. */
  prevLabel?: string
  nextLabel?: string
}

/**
 * Compact month stepper: `‹  Month Year  ›`. Stateless — it only renders the
 * given month and emits onChange. Wiring (URL/date-range/query) lives in the
 * parent so the stepper stays a single source of truth on top of existing filters.
 */
export function MonthStepper({ value, onChange, locale = 'pt-BR', prevLabel, nextLabel }: MonthStepperProps) {
  const { t } = useTranslation()
  const [open, setOpen] = useState(false)
  const label = monthLabel(value, locale).replace(/^\w/, (c) => c.toUpperCase())
  const [year, month] = value.split('-').map(Number)
  const compactLabel = new Date(year, month - 1, 2).toLocaleDateString(locale, {
    month: '2-digit',
    year: 'numeric',
  })
  const dateFnsLocale = resolveDateFnsLocale(locale)

  return (
    <div className="flex items-center gap-1 min-w-0">
      <button
        type="button"
        aria-label={prevLabel ?? t('common.previous')}
        className="flex size-10 shrink-0 items-center justify-center rounded-lg border border-border bg-card text-base text-muted-foreground transition-colors hover:text-foreground sm:size-8"
        onClick={() => onChange(shiftMonth(value, -1))}
      >
        <ChevronLeft aria-hidden="true" className="size-4 rtl:rotate-180" />
      </button>
      <Popover open={open} onOpenChange={setOpen}>
        <PopoverTrigger asChild>
          <button
            type="button"
            aria-label={label}
            title={label}
            className="inline-flex min-h-10 flex-1 items-center justify-center whitespace-nowrap rounded-lg border border-border bg-card px-2 py-1.5 text-sm text-foreground transition-colors hover:bg-muted/50 sm:min-h-0 sm:min-w-[160px] sm:flex-none sm:px-3"
          >
            <span className="sm:hidden">{compactLabel}</span>
            <span className="hidden sm:inline">{label}</span>
          </button>
        </PopoverTrigger>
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
      <button
        type="button"
        aria-label={nextLabel ?? t('common.next')}
        className="flex size-10 shrink-0 items-center justify-center rounded-lg border border-border bg-card text-base text-muted-foreground transition-colors hover:text-foreground sm:size-8"
        onClick={() => onChange(shiftMonth(value, 1))}
      >
        <ChevronRight aria-hidden="true" className="size-4 rtl:rotate-180" />
      </button>
    </div>
  )
}
