// A holding the provider reports as withdrawn with no record of a sale. That
// also happens when the bank can't be read, so it stays in the totals at its
// last known value until it comes back or the user confirms the sale.
import { useId, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { useMutation } from '@tanstack/react-query'
import { toast } from 'sonner'
import { AlertTriangle } from 'lucide-react'
import { assets } from '@/lib/api'
import { assetErrorMessage } from '@/lib/asset-error-message'
import { todayInTimezone } from '@/lib/date-utils'
import { formatAmountInput, parseAmountInput, roundHalfUp } from '@/lib/format'
import { useDisplayLocale, useDisplayLocaleSettled } from '@/hooks/use-display-locale'
import { useDraftLocale } from '@/hooks/use-draft-locale'
import { useEffectiveTimezone } from '@/hooks/use-timezone'
import { Button } from '@/components/ui/button'
import { DatePickerInput } from '@/components/ui/date-picker-input'
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import type { Asset } from '@/types'

export function WithdrawalNotice({ asset, canWrite, onChanged }: {
  asset: Asset
  canWrite: boolean
  onChanged: () => void
}) {
  const { t } = useTranslation()
  const displayLocale = useDisplayLocale()
  const localeSettled = useDisplayLocaleSettled()
  const timezone = useEffectiveTimezone()
  const today = timezone ? todayInTimezone(timezone) : null
  const ids = useId()
  const [confirming, setConfirming] = useState(false)
  const locale = useDraftLocale(confirming, displayLocale, localeSettled)
  const [date, setDate] = useState('')
  const [amount, setAmount] = useState('')
  // A second click can land before the button is drawn as disabled.
  const sending = useRef(false)

  const parsed = amount.trim() === '' ? null : parseAmountInput(amount, locale)
  const received = parsed == null ? null : roundHalfUp(parsed, 2)
  const amountInvalid = amount.trim() !== '' && (received == null || received < 0)

  const confirm = useMutation({
    mutationFn: () =>
      assets.update(asset.id, {
        sell_date: date,
        ...(received == null ? {} : { sell_price: received }),
      }),
    onSuccess: () => {
      setConfirming(false)
      onChanged()
      toast.success(t('assets.unconfirmedWithdrawal.confirmed'))
    },
    onError: (e) => {
      sending.current = false
      toast.error(assetErrorMessage(e, t('common.error')))
    },
  })

  if (!asset.unconfirmed_withdrawal) return null

  // Once confirmed it stays busy until the refreshed list takes it away.
  const busy = confirm.isPending || confirm.isSuccess

  function open() {
    setDate(today ?? '')
    setAmount('')
    setConfirming(true)
  }

  return (
    <div className="border-t border-border bg-muted/5 px-5 py-4">
      <div
        data-testid="unconfirmed-withdrawal"
        className="flex flex-wrap items-start gap-x-3 gap-y-2 rounded-lg border border-amber-300 bg-amber-50 px-3 py-2 text-amber-950 dark:border-amber-800 dark:bg-amber-950/40 dark:text-amber-100"
      >
        <div className="flex min-w-0 flex-1 basis-64 items-start gap-3">
          <AlertTriangle size={14} className="mt-0.5 shrink-0 text-amber-800 dark:text-amber-300" aria-hidden />
          <div className="min-w-0 flex-1 space-y-1 text-xs">
            <p className="font-semibold">{t('assets.unconfirmedWithdrawal.title')}</p>
            <p>{t('assets.unconfirmedWithdrawal.body')}</p>
            {canWrite && <p>{t('assets.unconfirmedWithdrawal.countedTwice')}</p>}
          </div>
        </div>
        {canWrite && (
          <Button size="sm" className="h-11 text-xs sm:h-8" disabled={busy || !today} onClick={open}>
            {t('assets.unconfirmedWithdrawal.confirm')}
          </Button>
        )}
      </div>
      <Dialog open={confirming} onOpenChange={(o) => { if (!o && !confirm.isPending) setConfirming(false) }}>
        <DialogContent className="max-w-md">
          <DialogHeader>
            <DialogTitle>{t('assets.unconfirmedWithdrawal.dialogTitle')}</DialogTitle>
          </DialogHeader>
          <div className="space-y-4">
            <div className="space-y-2">
              <Label id={`${ids}-date`}>{t('assets.sellDate')}</Label>
              <DatePickerInput
                value={date}
                onChange={setDate}
                labelledBy={`${ids}-date`}
                minDate={asset.purchase_date ?? undefined}
                maxDate={today ?? undefined}
              />
            </div>
            <div className="space-y-2">
              <Label htmlFor={`${ids}-amount`}>{t('assets.unconfirmedWithdrawal.amountReceived')}</Label>
              <Input
                id={`${ids}-amount`}
                type="text"
                inputMode="decimal"
                value={amount}
                onChange={(e) => setAmount(e.target.value)}
                disabled={!localeSettled}
                placeholder={formatAmountInput(0, locale, 2, 2)}
                aria-invalid={amountInvalid ? true : undefined}
                aria-describedby={amountInvalid ? `${ids}-error` : `${ids}-hint`}
              />
              {amountInvalid ? (
                <p id={`${ids}-error`} role="alert" className="text-xs text-destructive">
                  {t('common.invalidAmount', { example: formatAmountInput(1234.56, locale, 2, 2) })}
                </p>
              ) : (
                <p id={`${ids}-hint`} className="text-xs text-muted-foreground">
                  {t('assets.unconfirmedWithdrawal.amountHint', { currency: asset.currency })}
                </p>
              )}
            </div>
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setConfirming(false)} disabled={confirm.isPending}>
              {t('common.cancel')}
            </Button>
            <Button
              disabled={!date || amountInvalid || !localeSettled || busy}
              onClick={() => {
                if (sending.current) return
                sending.current = true
                confirm.mutate()
              }}
            >
              {t('assets.unconfirmedWithdrawal.confirm')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  )
}
