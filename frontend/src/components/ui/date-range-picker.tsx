import { useState } from 'react'
import { useTranslation } from 'react-i18next'
import { AlertCircle, Calendar as CalendarIcon } from 'lucide-react'
import { addYears } from 'date-fns'

import { Button } from '@/components/ui/button'
import { Calendar } from '@/components/ui/calendar'
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from '@/components/ui/popover'
import { cn } from '@/lib/utils'
import { localDateString } from '@/lib/date-utils'
import { formatDateRange } from '@/lib/date-range-format'
import { resolveDateFnsLocale } from '@/lib/date-fns-locale'
import { useDateLocale } from '@/hooks/use-display-locale'

export interface DateRangePickerProps {
  /** Inclusive start date as YYYY-MM-DD, or empty string when unset. */
  from: string
  /** Inclusive end date as YYYY-MM-DD, or empty string when unset. */
  to: string
  /** Fired when the user confirms a new range. Empty strings clear it. */
  onChange: (from: string, to: string) => void
  /** Optional label used in the trigger and popover header. */
  label?: string
  /** Extra classes applied to the trigger button. */
  className?: string
  /** Compact styling suitable for report toolbars. */
  size?: 'default' | 'sm'
  /** Trigger content when nothing is selected. */
  placeholder?: string
  /**
   * 'segment' renders the trigger as a plain segment cell (no border/icon of
   * its own) so it can sit inside a segmented control, e.g. a range-preset
   * button group, instead of appearing as a separate floating control.
   */
  variant?: 'button' | 'segment' | 'icon'
  /** Highlight state for the segment and icon triggers. */
  active?: boolean
  /**
   * Fired as soon as the popover starts opening — before the calendar is
   * shown. This is a notification only; committed values change on Apply.
   */
  onOpen?: () => void
  /**
   * Seed the drafts when the picker opens with no committed selection.
   * Defaults are committed only when the user clicks Apply.
   */
  defaultFrom?: string
  defaultTo?: string
  /** Reject a candidate range whose (normalized) end date is after today. */
  disallowFuture?: boolean
  /**
   * Reject a candidate range whose end date is more than this many calendar
   * years after the start date (the 10-year anniversary, not a fixed day
   * count — leap days inside the window would otherwise let a day-count cap
   * drift past the intended boundary).
   */
  maxRangeYears?: number
}

/**
 * A self-contained "from → to" date picker, mirroring the popover the
 * transactions filter bar uses. Isolated so multiple pages (Reports, Assets,
 * …) can share the same interaction without duplicating state juggling.
 *
 * Deliberately independent of the transactions filter bar's rich chip UI:
 * this variant is a single trigger + popover, which is what report toolbars
 * actually need.
 */
export function DateRangePicker({
  from,
  to,
  onChange,
  label,
  className,
  size = 'sm',
  placeholder,
  variant = 'button',
  active = false,
  onOpen,
  defaultFrom,
  defaultTo,
  disallowFuture = false,
  maxRangeYears,
}: DateRangePickerProps) {
  const { t, i18n } = useTranslation()
  // The trigger label has to read in the same language as the calendar below
  // it, so both follow the app language rather than the currency locale.
  const dateLocale = useDateLocale()
  const dateFnsLocale = resolveDateFnsLocale(i18n.resolvedLanguage ?? i18n.language)
  const [open, setOpen] = useState(false)
  const [draftFrom, setDraftFrom] = useState(from)
  const [draftTo, setDraftTo] = useState(to)

  // Mirrors the Apply-time normalization (a one-sided pick mirrors into the
  // other bound; a reversed pick swaps) so validation always judges the same
  // range Apply would actually commit.
  const normalizeDraft = (f: string, toDate: string): { from: string; to: string } => {
    const nextFrom = f || toDate
    const nextTo = toDate || f
    return nextFrom && nextTo && nextFrom > nextTo
      ? { from: nextTo, to: nextFrom }
      : { from: nextFrom, to: nextTo }
  }
  const normalizedDraft = normalizeDraft(draftFrom, draftTo)

  // An empty draft is always valid — it's how Apply clears a saved range.
  const draftError = (() => {
    const { from: draftStart, to: draftEnd } = normalizedDraft
    if (!draftStart && !draftEnd) return null
    if (disallowFuture && draftEnd > localDateString()) {
      return t('transactions.filtersBar.futureDateError')
    }
    if (maxRangeYears && draftStart && draftEnd) {
      // Compare against the calendar-year anniversary of the start date,
      // not a fixed day count — a day count would let leap days inside the
      // window push the effective cap past the intended N years.
      const maxEnd = addYears(new Date(draftStart + 'T00:00:00'), maxRangeYears)
      if (new Date(draftEnd + 'T00:00:00') > maxEnd) {
        return t('transactions.filtersBar.rangeTooWideError', { years: maxRangeYears })
      }
    }
    return null
  })()

  // Reset the drafts every time the popover opens so a preset switch above
  // the picker (which mutates the controlled `from`/`to` props) doesn't
  // surface stale values the next time the user opens it. Done via the
  // Popover callback rather than an effect on props to avoid the cascading
  // renders that react-hooks/set-state-in-effect flags.
  const handleOpenChange = (next: boolean) => {
    if (next) {
      onOpen?.()
      // Seed only drafts; closing without Apply leaves the controlled range intact.
      const seedFrom = from || to ? from : defaultFrom ?? from
      const seedTo = from || to ? to : defaultTo ?? to
      setDraftFrom(seedFrom)
      setDraftTo(seedTo)
    }
    setOpen(next)
  }

  const headerLabel = label ?? t('transactions.filtersBar.customRange')
  const emptyLabel =
    placeholder ?? t('transactions.filtersBar.pickRange')
  const triggerLabel =
    from || to ? formatDateRange(from, to, dateLocale) : emptyLabel
  // Segment mode sits inline among short preset labels (6M, 1Y, …), so it
  // drops the year even across a year boundary — the same compact form the
  // transactions filter bar's applied-range chip uses. The year is still
  // visible while the calendar is open, which is the only place picking it
  // actually matters.
  const compactLabel =
    from || to ? formatDateRange(from, to, dateLocale, { compact: true }) : emptyLabel

  return (
    <Popover open={open} onOpenChange={handleOpenChange}>
      <PopoverTrigger asChild>
        {variant === 'segment' ? (
          <button
            type="button"
            className={cn(
              'shrink-0 px-3 py-1.5 text-xs font-semibold whitespace-nowrap transition-colors',
              active
                ? 'bg-primary text-primary-foreground'
                : 'text-muted-foreground hover:text-foreground hover:bg-muted/50',
              className,
            )}
            aria-label={headerLabel}
          >
            {active ? compactLabel : (label ?? emptyLabel)}
          </button>
        ) : (
          <Button
            type="button"
            variant="outline"
            size={variant === 'icon' ? 'icon' : size}
            className={cn(
              'gap-1.5 whitespace-nowrap font-normal',
              !(from || to) && 'text-muted-foreground',
              variant === 'icon' && active && 'border-primary/40 bg-primary/10 text-primary',
              className,
            )}
            aria-label={headerLabel}
          >
            <CalendarIcon size={14} />
            {variant !== 'icon' && triggerLabel}
          </Button>
        )}
      </PopoverTrigger>
      <PopoverContent
        align="end"
        sideOffset={8}
        // The two stacked calendars are about 700px tall. On a phone that is
        // taller than the space below the trigger, and Radix only moves the
        // popover around, it never shrinks it, so the footer (Reset, Cancel,
        // Apply) ended up past the bottom of the screen. Capping it to the
        // height the popper says is available, and scrolling inside, keeps
        // every day and every button reachable (#287).
        collisionPadding={8}
        className="max-h-[var(--radix-popover-content-available-height)] w-auto overflow-y-auto overscroll-contain p-0"
        onOpenAutoFocus={(e) => e.preventDefault()}
      >
        <div className="border-b border-border/70 px-4 py-3">
          <p className="text-[11px] font-semibold uppercase tracking-[0.08em] text-muted-foreground">
            {headerLabel}
          </p>
          <p className="mt-0.5 text-[11px] text-muted-foreground/70">
            {draftFrom || draftTo
              ? formatDateRange(draftFrom, draftTo, dateLocale)
              : emptyLabel}
          </p>
        </div>
        <div className="flex flex-col gap-4 p-3 sm:flex-row sm:gap-0">
          <div className="sm:border-e sm:border-border/60 sm:pe-2">
            <p className="px-2 pb-1 text-[10.5px] font-semibold uppercase tracking-[0.08em] text-muted-foreground/80">
              {t('transactions.filtersBar.fromLabel')}
            </p>
            <Calendar
              selected={draftFrom ? new Date(draftFrom + 'T00:00:00') : undefined}
              defaultMonth={
                draftFrom ? new Date(draftFrom + 'T00:00:00') : new Date()
              }
              locale={dateFnsLocale}
              onSelect={(d) => setDraftFrom(d ? localDateString(d) : '')}
            />
          </div>
          <div className="sm:ps-2">
            <p className="px-2 pb-1 text-[10.5px] font-semibold uppercase tracking-[0.08em] text-muted-foreground/80">
              {t('transactions.filtersBar.toLabel')}
            </p>
            <Calendar
              selected={draftTo ? new Date(draftTo + 'T00:00:00') : undefined}
              defaultMonth={
                draftTo
                  ? new Date(draftTo + 'T00:00:00')
                  : draftFrom
                    ? new Date(draftFrom + 'T00:00:00')
                    : new Date()
              }
              locale={dateFnsLocale}
              onSelect={(d) => setDraftTo(d ? localDateString(d) : '')}
            />
          </div>
        </div>
        {/* Pinned to the bottom of the scrolling popover, so the reason Apply
            is disabled and the buttons themselves stay on screen while the
            calendars scroll behind them. */}
        <div className="sticky bottom-0 flex flex-col gap-1.5 border-t border-border/70 bg-popover px-3 py-2">
          {draftError && (
            <div className="flex items-center gap-1.5 text-[11px] text-rose-600 dark:text-rose-400">
              <AlertCircle size={12} className="shrink-0" />
              <span>{draftError}</span>
            </div>
          )}
          <div className="flex items-center justify-between gap-2">
            <button
              type="button"
              onClick={() => {
                setDraftFrom('')
                setDraftTo('')
              }}
              className="text-[12px] font-medium text-muted-foreground transition-colors hover:text-foreground"
            >
              {t('transactions.filtersBar.reset')}
            </button>
            <div className="flex items-center gap-2">
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={() => {
                  setDraftFrom(from)
                  setDraftTo(to)
                  setOpen(false)
                }}
              >
                {t('transactions.filtersBar.cancel')}
              </Button>
              <Button
                type="button"
                size="sm"
                disabled={!!draftError}
                onClick={() => {
                  onChange(normalizedDraft.from, normalizedDraft.to)
                  setOpen(false)
                }}
              >
                {t('transactions.filtersBar.apply')}
              </Button>
            </div>
          </div>
        </div>
      </PopoverContent>
    </Popover>
  )
}
