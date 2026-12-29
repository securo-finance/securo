// A synced holding whose market quote stopped moving is worth what its broker
// says until the listing trades again (ADR 0107). This says so, with the day
// the quote stopped and the day the broker's value refers to.
import { useTranslation } from 'react-i18next'
import { AlertTriangle } from 'lucide-react'
import { formatCurrency } from '@/lib/format'
import type { Asset } from '@/types'

export function StalledQuoteNotice({ asset, locale, dateLocale, mask }: {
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

  return (
    <div className="border-t border-border bg-muted/5 px-5 py-4">
      <div
        data-testid="stalled-quote"
        className="flex items-start gap-3 rounded-lg border border-amber-300 bg-amber-50 px-3 py-2 text-amber-950 dark:border-amber-800 dark:bg-amber-950/40 dark:text-amber-100"
      >
        <AlertTriangle size={14} className="mt-0.5 shrink-0 text-amber-800 dark:text-amber-300" aria-hidden />
        <div className="min-w-0 flex-1 space-y-1 text-xs">
          <p className="font-semibold">{t('assets.stalledQuote.title', { date: day(stalled.value_date) })}</p>
          <p>
            {t('assets.stalledQuote.body', {
              ticker: asset.ticker,
              price: mask(formatCurrency(stalled.price, asset.currency, locale)),
              since: day(stalled.since),
            })}
          </p>
        </div>
      </div>
    </div>
  )
}
