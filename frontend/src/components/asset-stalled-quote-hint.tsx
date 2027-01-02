// A synced holding whose market quote stopped moving is worth what its broker
// says until the listing trades again (ADR 0107). A quiet icon on its row says
// so to whoever asks: nothing is wrong, and there is nothing to do about it.
import { useTranslation } from 'react-i18next'
import { Info } from 'lucide-react'
import { InfoTip, INFO_TIP_TAP_AREA } from '@/components/ui/info-tip'
import { formatCurrency } from '@/lib/format'
import { cn } from '@/lib/utils'
import type { Asset } from '@/types'

export function StalledQuoteHint({ asset, locale, dateLocale, mask }: {
  asset: Asset
  locale: string
  dateLocale: string
  mask: (value: string) => string
}) {
  const { t } = useTranslation()
  const stalled = asset.stalled_quote
  if (!stalled) return null

  const day = (value: string) =>
    new Date(value + 'T00:00:00').toLocaleDateString(dateLocale, {
      day: 'numeric',
      month: 'short',
      year: 'numeric',
    })
  const title = t('assets.stalledQuote.title', { date: day(stalled.value_date) })

  return (
    // The row opens the holding on a click. The pinned text is a portal, but
    // its clicks reach the row through React all the same, so both are marked as
    // handled and the row skips them. They are not stopped: on touch, an open
    // explanation closes on the click that reaches the document.
    <span className="inline-flex shrink-0" onClick={(e) => e.preventDefault()}>
      <InfoTip
        label={
          <span className="block space-y-1">
            <span className="block font-semibold">{title}</span>
            <span className="block">
              {t('assets.stalledQuote.body', {
                ticker: asset.ticker,
                price: mask(formatCurrency(stalled.price, asset.currency, locale)),
                since: day(stalled.since),
              })}
            </span>
          </span>
        }
      >
        <button
          type="button"
          aria-label={title}
          className={cn(
            'inline-flex rounded-sm text-muted-foreground transition-colors hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
            INFO_TIP_TAP_AREA,
          )}
        >
          <Info size={12} aria-hidden="true" />
        </button>
      </InfoTip>
    </span>
  )
}
