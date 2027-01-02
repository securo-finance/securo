import { AlertTriangle, ChartNoAxesColumn, Check } from 'lucide-react'
import { useTranslation } from 'react-i18next'
import { usePrivacyMode } from '@/hooks/use-privacy-mode'
import { formatCurrency, ltrAmount } from '@/lib/format'
import { amountSize } from '@/lib/mobile-transaction-card'
import { cn } from '@/lib/utils'
import type { Transaction } from '@/types'

/** The whole left corner of the card selects; the icon under it only shows. */
export function CardSelectButton({ selected, label, onToggle }: {
  selected: boolean
  label: string
  onToggle: (shiftKey: boolean) => void
}) {
  return (
    <button
      type="button"
      aria-pressed={selected}
      aria-label={label}
      onClick={(event) => {
        event.stopPropagation()
        onToggle(event.shiftKey)
      }}
      className="absolute inset-y-0 start-0 z-10 w-[50px] cursor-pointer focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-ring min-[360px]:w-[54px]"
    />
  )
}

/** The round check a selected card shows in the place of an icon. */
export function SelectedCheck({ selected }: { selected: boolean }) {
  return (
    <span
      className={cn(
        'absolute inset-1 flex items-center justify-center rounded-full bg-primary text-primary-foreground transition-[opacity,scale] duration-150 motion-reduce:transition-none',
        selected ? 'opacity-100' : 'invisible scale-[.85] opacity-0',
      )}
      aria-hidden="true"
    >
      <Check size={14} strokeWidth={3.5} />
    </span>
  )
}

export function UnreadDot() {
  const { t } = useTranslation()
  return (
    <span
      className="absolute -start-1 -top-1 size-2.5 rounded-full bg-sky-600 ring-2 ring-card dark:bg-sky-400"
      role="img"
      aria-label={t('transactions.newBadge')}
    />
  )
}

export function ExcludedFromReportsIcon({ tx }: { tx: Transaction }) {
  const { t } = useTranslation()
  if (!tx.exclude_from_pnl || tx.is_ignored) return null
  return (
    <ChartNoAxesColumn
      className="h-3 w-3 shrink-0"
      role="img"
      aria-label={t('transactions.excludedFromReports')}
    />
  )
}

export function CardAmount({ amount, className }: { amount: string; className: string }) {
  return (
    <span className={cn('whitespace-nowrap font-bold tabular-nums', amountSize(amount), 'leading-5', className)}>
      {amount}
    </span>
  )
}

/** Under the amount of money in another currency, the figure it does not lead with. */
export function OtherCurrencyAmount({ tx, foreign, leadsConverted, displayAmount, userCurrency, locale }: {
  tx: Transaction
  foreign: boolean
  leadsConverted: boolean
  displayAmount: number
  userCurrency: string
  locale: string
}) {
  const { mask } = usePrivacyMode()
  if (!foreign) return null
  if (leadsConverted) {
    return (
      <span className="whitespace-nowrap text-xs text-muted-foreground tabular-nums">
        {mask(ltrAmount(formatCurrency(Math.abs(displayAmount), tx.currency, locale)))}
      </span>
    )
  }
  // A conversion that does not lead follows the original amount.
  return (
    <div className="flex items-center justify-end gap-0.5 whitespace-nowrap">
      {tx.fx_fallback && <AlertTriangle size={10} className="shrink-0 text-amber-500" />}
      <span className={cn('text-muted-foreground tabular-nums', tx.fx_fallback ? 'text-[11px]' : 'text-xs')}>
        {mask(formatCurrency(Math.abs(Number(tx.amount_primary)), userCurrency, locale))}
      </span>
    </div>
  )
}
