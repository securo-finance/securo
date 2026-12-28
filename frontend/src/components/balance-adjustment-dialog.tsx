import { useId, useState } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { toast } from 'sonner'

import { AmountField } from '@/components/amount-field'
import { Button } from '@/components/ui/button'
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { Label } from '@/components/ui/label'
import { Switch } from '@/components/ui/switch'
import { useDisplayLocale, useDisplayLocaleSettled } from '@/hooks/use-display-locale'
import { usePrivacyMode } from '@/hooks/use-privacy-mode'
import { readAmount, relocaleDraft } from '@/lib/amount-bounds'
import { MAX_STORED_AMOUNT } from '@/lib/amount-field'
import { accounts } from '@/lib/api'
import { extractApiError } from '@/lib/api-errors'
import { formatCurrency } from '@/lib/format'
import { invalidateFinancialQueries } from '@/lib/invalidate-queries'
import type { Account } from '@/types'

/**
 * Brings a manual account in line with its real balance today. The backend
 * records the difference as one transaction; on a card the amount typed is
 * what is owed.
 */
export function BalanceAdjustmentDialog({
  open,
  onClose,
  account,
}: {
  open: boolean
  onClose: () => void
  account: Account
}) {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const { mask } = usePrivacyMode()
  const locale = useDisplayLocale()
  const localeSettled = useDisplayLocaleSettled()
  const excludeId = useId()
  const [draft, setDraft] = useState({ text: '', locale, stale: false })
  const [excludeFromReports, setExcludeFromReports] = useState(true)

  const isCard = account.type === 'credit_card'
  const current = Number(account.current_balance)
  const bounds = { places: 2, min: isCard ? 0 : -MAX_STORED_AMOUNT, max: MAX_STORED_AMOUNT }
  // The number format can change with the dialog open: "1,000" must not become 1.
  if (draft.locale !== locale) {
    // Text that lost its meaning stays as typed, refused, until it is edited.
    setDraft(draft.stale
      ? { ...draft, locale }
      : { locale, ...relocaleDraft(draft.text, draft.locale, locale, bounds.places) })
  }
  const typed = draft.stale ? null : readAmount(draft.text, locale, bounds)
  // `0 - x` rather than `-x`: nothing owed must not read as "-0".
  const target = typed === null ? null : isCard ? 0 - typed : typed
  // In cents, so that float noise is not shown as a difference.
  const difference = target === null ? null : (Math.round(target * 100) - Math.round(current * 100)) / 100

  const money = (value: number) => formatCurrency(value, account.currency, locale)
  const signedMoney = (value: number) => `${value > 0 ? '+' : '-'}${money(Math.abs(value))}`

  const mutation = useMutation({
    mutationFn: (balance: number) =>
      accounts.adjustBalance(account.id, {
        balance,
        description: t('accounts.balanceAdjustmentDescription'),
        exclude_from_pnl: excludeFromReports,
      }),
    onSuccess: (result) => {
      invalidateFinancialQueries(queryClient)
      toast.success(
        result.adjustment === 0
          ? t('accounts.balanceAdjustmentMatched')
          : t('accounts.balanceAdjustmentRecorded', { amount: mask(signedMoney(result.adjustment)) }),
      )
      onClose()
    },
    onError: (error) => toast.error(extractApiError(error, t('common.error'))),
  })

  return (
    <Dialog open={open} onOpenChange={(value) => !value && onClose()}>
      <DialogContent className="sm:max-w-md">
        <DialogHeader>
          <DialogTitle>{t('accounts.adjustBalance')}</DialogTitle>
          <DialogDescription>
            {t(isCard ? 'accounts.adjustCardBalanceHint' : 'accounts.adjustBalanceHint')}
          </DialogDescription>
        </DialogHeader>
        <form
          className="space-y-4"
          onSubmit={(event) => {
            event.preventDefault()
            // The typed amount goes as it is; the backend knows a card's sign.
            if (localeSettled && typed !== null) mutation.mutate(typed)
          }}
        >
          <p className="flex flex-wrap justify-between gap-x-3 text-sm">
            <span className="text-muted-foreground">
              {t(isCard ? 'accounts.recordedAmountOwed' : 'accounts.recordedBalance')}
            </span>
            <span dir="ltr" className="font-medium tabular-nums">
              {mask(money(isCard ? 0 - current : current))}
            </span>
          </p>
          <div className="space-y-1">
            <AmountField
              label={t(isCard ? 'accounts.amountOwedToday' : 'accounts.balanceToday')}
              value={draft.text}
              onChange={(text) => setDraft({ text, locale, stale: false })}
              locale={locale}
              bounds={bounds}
              stale={draft.stale}
              disabled={!localeSettled}
            />
          </div>
          {/* Keeps its line while empty, so typing does not move the dialog. */}
          <div role="status" className="min-h-5 text-sm">
            {difference === 0 ? (
              <p className="text-muted-foreground">{t('accounts.balanceAdjustmentMatches')}</p>
            ) : difference !== null ? (
              <p className="flex flex-wrap justify-between gap-x-3">
                <span className="text-muted-foreground">{t('accounts.balanceAdjustmentLabel')}</span>
                <span
                  dir="ltr"
                  className={`font-semibold tabular-nums ${
                    difference > 0 ? 'text-emerald-700 dark:text-emerald-400' : 'text-rose-700 dark:text-rose-400'
                  }`}
                >
                  {mask(signedMoney(difference))}
                </span>
              </p>
            ) : null}
          </div>
          <div className="flex items-start justify-between gap-3">
            <div className="space-y-1">
              <Label htmlFor={excludeId}>{t('transactions.excludeFromReports')}</Label>
              <p className="text-xs text-muted-foreground">{t('transactions.excludeFromReportsHint')}</p>
            </div>
            <Switch id={excludeId} checked={excludeFromReports} onCheckedChange={setExcludeFromReports} />
          </div>
          <DialogFooter>
            <Button type="button" variant="outline" onClick={onClose}>
              {t('common.cancel')}
            </Button>
            <Button type="submit" disabled={!localeSettled || typed === null || mutation.isPending}>
              {mutation.isPending ? t('common.loading') : t('common.save')}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  )
}
