// A split the server noticed in a holding's price (a close that fell or rose
// by a whole ratio). It is only a suggestion: nothing is recorded until the
// user confirms it, edits its ratio and date, or dismisses it.
import { useId, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'
import { Scissors } from 'lucide-react'
import { assets } from '@/lib/api'
import { assetErrorMessage } from '@/lib/asset-error-message'
import { formatSplitRatio, parseSplitUnits } from '@/lib/asset-split'
import { formatCurrency, formatUnits } from '@/lib/format'
import { Button } from '@/components/ui/button'
import { DatePickerInput } from '@/components/ui/date-picker-input'
import {
  Dialog,
  DialogContent,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { Label } from '@/components/ui/label'
import { SplitFields } from '@/components/split-fields'
import { SPLIT_SUGGESTIONS_KEY, useSplitSuggestions } from '@/hooks/use-split-suggestions'
import type { Asset, AssetSplitSuggestion } from '@/types'

function formatDay(day: string, dateLocale: string) {
  return new Date(day + 'T00:00:00').toLocaleDateString(dateLocale, {
    day: 'numeric',
    month: 'short',
    year: 'numeric',
  })
}

type Edit = { old_units: number; new_units: number; date: string }

function SuggestionBlock({ suggestion, asset, canWrite, locale, dateLocale, mask, onChanged }: {
  suggestion: AssetSplitSuggestion
  asset: Asset
  canWrite: boolean
  locale: string
  dateLocale: string
  mask: (value: string) => string
  onChanged: () => void
}) {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const dateLabelId = useId()
  const [editing, setEditing] = useState(false)
  const [oldUnits, setOldUnits] = useState('')
  const [newUnits, setNewUnits] = useState('')
  const [date, setDate] = useState('')
  // A second click can land before the buttons are drawn as disabled.
  const answering = useRef(false)

  const settled = () => queryClient.refetchQueries({ queryKey: SPLIT_SUGGESTIONS_KEY })

  // What the add-transaction dialog refreshes, and the suggestions list.
  function refreshHolding() {
    queryClient.refetchQueries({ queryKey: ['asset-transactions'] })
    queryClient.refetchQueries({ queryKey: ['asset-values'] })
    settled()
    onChanged()
  }

  // It may have been answered elsewhere, so the holding may have changed too.
  function failed(e: unknown) {
    answering.current = false
    toast.error(assetErrorMessage(e, t('common.error')))
    refreshHolding()
  }

  const accept = useMutation({
    mutationFn: (edit?: Edit) => assets.acceptSplitSuggestion(suggestion.id, edit),
    onSuccess: () => {
      refreshHolding()
      setEditing(false)
      toast.success(t('assets.txSaved'))
    },
    onError: failed,
  })

  const dismiss = useMutation({
    mutationFn: () => assets.dismissSplitSuggestion(suggestion.id),
    onSuccess: () => {
      settled()
      toast.success(t('assets.splitSuggestion.dismissed'))
    },
    onError: failed,
  })

  // Once answered it stays busy until the refreshed list takes it away.
  const busy = accept.isPending || accept.isSuccess || dismiss.isPending || dismiss.isSuccess
  const ratio = parseSplitUnits(oldUnits, newUnits)
  const cur = asset.currency

  function answerOnce(send: () => void) {
    if (answering.current) return
    answering.current = true
    send()
  }

  function openEdit() {
    setOldUnits(String(suggestion.old_units))
    setNewUnits(String(suggestion.new_units))
    setDate(suggestion.date)
    setEditing(true)
  }

  const hasUnits = suggestion.units_before != null && suggestion.units_after != null
  const hasAverage = suggestion.average_price_before != null && suggestion.average_price_after != null

  return (
    <div
      data-testid="split-suggestion"
      className="flex flex-wrap items-start gap-x-3 gap-y-2 rounded-lg border border-amber-300 bg-amber-50 px-3 py-2 text-amber-950 dark:border-amber-800 dark:bg-amber-950/40 dark:text-amber-100"
    >
      <div className="flex min-w-0 flex-1 basis-64 items-start gap-3">
        <Scissors size={14} className="mt-0.5 shrink-0 text-amber-800 dark:text-amber-300" aria-hidden />
        <div className="min-w-0 flex-1 space-y-1 text-xs">
          <p className="font-semibold">
            {t('assets.splitSuggestion.title', {
              ratio: formatSplitRatio(suggestion.old_units, suggestion.new_units, locale),
              date: formatDay(suggestion.date, dateLocale),
            })}
          </p>
          {(hasUnits || hasAverage) && (
            <p className="tabular-nums">
              {[
                hasUnits
                  ? t('assets.splitSuggestion.units', {
                      before: mask(formatUnits(suggestion.units_before!, locale)),
                      after: mask(formatUnits(suggestion.units_after!, locale)),
                    })
                  : null,
                hasAverage
                  ? t('assets.splitSuggestion.average', {
                      before: mask(formatCurrency(suggestion.average_price_before, cur, locale)),
                      after: mask(formatCurrency(suggestion.average_price_after, cur, locale)),
                    })
                  : null,
              ].filter(Boolean).join(' · ')}
            </p>
          )}
          <p className="tabular-nums">
            {t('assets.splitSuggestion.priceChange', {
              before: mask(formatCurrency(suggestion.price_before, cur, locale)),
              after: mask(formatCurrency(suggestion.price_after, cur, locale)),
            })}
          </p>
          <p>
            {suggestion.source === 'listed'
              ? t('assets.splitSuggestion.sourceListed')
              : t('assets.splitSuggestion.sourceEstimated')}
          </p>
          {canWrite && <p>{t('assets.splitSuggestion.alreadyInNewUnits')}</p>}
        </div>
      </div>
      {canWrite && (
        <div className="flex flex-wrap items-center gap-2">
          <Button
            size="sm"
            className="h-11 text-xs sm:h-8"
            disabled={busy}
            onClick={() => answerOnce(() => accept.mutate(undefined))}
          >
            {t('assets.splitSuggestion.confirm')}
          </Button>
          <Button size="sm" variant="outline" className="h-11 text-xs sm:h-8" disabled={busy} onClick={openEdit}>
            {t('assets.splitSuggestion.edit')}
          </Button>
          <Button
            size="sm"
            variant="ghost"
            className="h-11 text-xs sm:h-8"
            disabled={busy}
            onClick={() => answerOnce(() => dismiss.mutate())}
          >
            {t('assets.splitSuggestion.dismiss')}
          </Button>
        </div>
      )}
      <Dialog open={editing} onOpenChange={(o) => { if (!o && !accept.isPending) setEditing(false) }}>
        <DialogContent className="max-w-md">
          <DialogHeader>
            <DialogTitle>{t('assets.splitSuggestion.editTitle')}</DialogTitle>
          </DialogHeader>
          <div className="space-y-4">
            <SplitFields
              oldUnits={oldUnits}
              newUnits={newUnits}
              onOldUnitsChange={setOldUnits}
              onNewUnitsChange={setNewUnits}
            />
            <div className="space-y-2">
              <Label id={dateLabelId}>{t('assets.date')}</Label>
              <DatePickerInput value={date} onChange={setDate} labelledBy={dateLabelId} />
            </div>
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setEditing(false)} disabled={accept.isPending}>
              {t('common.cancel')}
            </Button>
            <Button
              disabled={!ratio || !date || busy}
              onClick={() => {
                if (ratio) {
                  answerOnce(() => accept.mutate({ old_units: ratio.oldUnits, new_units: ratio.newUnits, date }))
                }
              }}
            >
              {t('common.save')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  )
}

/** In a holding's detail: the splits suggested for it, one block each. */
export function SplitSuggestionNotice({ asset, canWrite, locale, dateLocale, mask, onChanged }: {
  asset: Asset
  canWrite: boolean
  locale: string
  dateLocale: string
  mask: (value: string) => string
  onChanged: () => void
}) {
  const suggestions = useSplitSuggestions().filter((s) => s.asset_id === asset.id)
  if (suggestions.length === 0) return null
  return (
    <div className="space-y-2 border-t border-border bg-muted/5 px-5 py-4">
      {suggestions.map((s) => (
        <SuggestionBlock
          key={s.id}
          suggestion={s}
          asset={asset}
          canWrite={canWrite}
          locale={locale}
          dateLocale={dateLocale}
          mask={mask}
          onChanged={onChanged}
        />
      ))}
    </div>
  )
}
