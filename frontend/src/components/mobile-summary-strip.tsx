import { useCallback, useEffect, useId, useState } from 'react'
import { createPortal } from 'react-dom'
import { ChevronDown } from 'lucide-react'
import { useTranslation } from 'react-i18next'
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover'
import { formatCurrency, formatOutflow, formatSignedAmount } from '@/lib/format'
import { cn } from '@/lib/utils'
import type { TransactionsSummary } from '@/types'

// The currency symbol, with the space after it: everything that is not a digit,
// a separator, a sign, a direction mark or the dots of a hidden value.
const SYMBOL = /([^\d\s.,'’+\-−•\u2066\u2069\u200e\u200f]+\s?)/

/** How wide a value is drawn, in ems: symbols at 3/4 size, separators narrow. */
function widthInEms(value: string): number {
  return value.split(SYMBOL).reduce((total, part, i) => {
    if (i % 2) return total + part.length * 0.55
    return total + [...part].reduce((sum, char) => sum + (/[\s.,'’]/.test(char) ? 0.3 : 0.64), 0)
  }, 0)
}

function Value({ value }: { value: string }) {
  return value.split(SYMBOL).map((part, i) =>
    i % 2 ? <span key={i} className="text-[.75em]">{part}</span> : part,
  )
}

/**
 * The filtered totals in the fixed phone header: income, expenses and net in
 * three columns. Tapping shows how many transactions they cover and what the
 * reports leave out. The values shrink to fit, and the height never changes.
 */
export function MobileSummaryStrip({
  summary,
  count,
  mask,
  locale,
}: {
  summary: TransactionsSummary
  count: number
  mask: (value: string) => string
  locale: string
}) {
  const { t } = useTranslation()
  const [open, setOpen] = useState(false)
  const close = useCallback(() => setOpen(false), [])
  const detailsId = useId()

  useEffect(() => {
    if (!open) return
    window.addEventListener('scroll', close, { passive: true })
    return () => window.removeEventListener('scroll', close)
  }, [open, close])

  if (count === 0) return null

  // Income and net carry the sign of their value; expenses, of money leaving.
  const signed = (value: number) =>
    mask(formatSignedAmount(value, value < 0 ? 'debit' : 'credit', summary.currency, locale))
  const columns = [
    { label: t('transactions.summaryIncome'), value: signed(summary.income), tone: 'text-emerald-700 dark:text-emerald-400' },
    { label: t('transactions.summaryExpenses'), value: mask(formatOutflow(summary.expense, summary.currency, locale)), tone: 'text-rose-700 dark:text-rose-400' },
    {
      label: t('transactions.summaryNet'),
      value: signed(summary.net),
      tone: summary.net >= 0 ? 'text-emerald-700 dark:text-emerald-400' : 'text-rose-700 dark:text-rose-400',
    },
  ]
  // One size for the three, set by the longest value. A column is a third of
  // the strip without its border (2 px), padding (20 px) and gaps (12 px).
  const ems = Math.max(...columns.map((column) => widthInEms(column.value))).toFixed(2)
  const fit = `calc((100cqw - 34px) / 3 / ${ems})`

  return (
    <div className="@container mt-2">
      <Popover open={open} onOpenChange={setOpen}>
        <PopoverTrigger asChild>
          <button
            type="button"
            aria-label={columns.map((column) => `${column.label} ${column.value}`).join(', ')}
            // Focus stays here, so the open box is read as its description.
            aria-describedby={open ? detailsId : undefined}
            className="grid h-11 w-full grid-cols-3 items-center gap-1.5 rounded-[14px] border border-border bg-card px-2.5 shadow-xs"
          >
            {columns.map((column, i) => {
              const net = i === 2
              return (
                <span
                  key={column.label}
                  className={cn('flex min-w-0 flex-col', i === 0 ? 'items-start' : net ? 'items-end' : 'items-center')}
                >
                  <span
                    className={cn(
                      'flex max-w-full items-center gap-0.5 text-[11px] leading-[14px] text-muted-foreground',
                      net && 'font-semibold text-foreground',
                    )}
                  >
                    <span className="truncate">{column.label}</span>
                    {net && <ChevronDown aria-hidden="true" className="size-3 shrink-0" strokeWidth={2.5} />}
                  </span>
                  <span
                    className={cn('leading-5 whitespace-nowrap tabular-nums', net ? 'font-extrabold' : 'font-semibold', column.tone)}
                    style={{ fontSize: net ? `min(15px, 3.9cqw, ${fit})` : `min(14px, 3.7cqw, ${fit})` }}
                  >
                    <Value value={column.value} />
                  </span>
                </span>
              )
            })}
          </button>
        </PopoverTrigger>
        {/* Takes the tap that closes the box, so that it does nothing else:
            a drag over it still scrolls the page. */}
        {open && createPortal(
          <div data-testid="summary-backdrop" aria-hidden="true" className="fixed inset-0 z-50" onClick={close} />,
          document.body,
        )}
        <PopoverContent
          align="end"
          className="min-w-[190px] px-3.5 py-2 text-xs leading-5 text-muted-foreground"
          // Focus stays on the strip: nothing inside takes it.
          onOpenAutoFocus={(event) => event.preventDefault()}
          // Closing on the press would leave the click to what is underneath.
          onPointerDownOutside={(event) => event.preventDefault()}
        >
          <div id={detailsId}>
            <p className="whitespace-nowrap">{t('transactions.summaryCount', { count })}</p>
            {summary.excluded > 0 && (
              <p className="flex justify-between gap-4 whitespace-nowrap">
                <span>{t('transactions.summaryExcluded')}</span>
                <b className="font-semibold text-foreground tabular-nums">{mask(formatCurrency(summary.excluded, summary.currency, locale))}</b>
              </p>
            )}
          </div>
        </PopoverContent>
      </Popover>
    </div>
  )
}
