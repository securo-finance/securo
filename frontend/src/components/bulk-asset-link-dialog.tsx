import { useId, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'

import { AssetLinkFields } from '@/components/asset-link-fields'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { assets as assetsApi } from '@/lib/api'
import { extractApiError } from '@/lib/api-errors'
import { isUnlinkedPayout } from '@/lib/asset-payout'
import { invalidateFinancialQueries } from '@/lib/invalidate-queries'
import { isInvalidAssetLink, NEW_ASSET_LINK } from '@/lib/rule-form-utils'
import type { AssetLinkAction, Transaction } from '@/types'

/** Link the selected credits to one holding, each for its whole amount.
 * What cannot be linked is skipped; splitting a credit across holdings is the
 * single-credit dialog's (`AssetIncomeLinkDialog`). */
export function BulkAssetLinkDialog({
  open,
  onClose,
  onLinked,
  transactions,
}: {
  open: boolean
  onClose: () => void
  /** Called once credits were linked, with the rows still to link one at a
   * time for lack of an exchange rate. */
  onLinked: (noRate: string[]) => void
  /** The selected rows. */
  transactions: Transaction[]
}) {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const link = useMutation({
    mutationFn: ({ ids, value }: { ids: string[]; value: AssetLinkAction }) => assetsApi.linkCredits(ids, value),
    onSuccess: ({ updated, skipped, no_rate }) => {
      invalidateFinancialQueries(queryClient)
      const description = no_rate.length > 0 ? t('assetIncome.bulkNoRate', { skipped: no_rate.length }) : undefined
      if (updated === 0) {
        // Stays open: another holding may be in the credits' currency.
        toast.error(t('assetIncome.bulkNoneLinked'), { description })
        return
      }
      toast.success(
        skipped > 0
          ? t('assetIncome.bulkLinkedPartial', { linked: updated, skipped })
          : t('assetIncome.bulkLinked', { count: updated }),
        { description },
      )
      onLinked(no_rate)
      onClose()
    },
    onError: (error) => toast.error(extractApiError(error)),
  })

  return (
    // Kept open while it saves, so the result never lands on a newer selection.
    <Dialog open={open} onOpenChange={(o) => { if (!o && !link.isPending) onClose() }}>
      <DialogContent className="flex max-h-[calc(100dvh-2rem)] flex-col overflow-hidden sm:max-w-xl">
        {/* Mounts on each opening, so every one starts from its own state. */}
        <BulkAssetLinkForm
          transactions={transactions}
          pending={link.isPending}
          onCancel={onClose}
          onSubmit={(ids, value) => link.mutate({ ids, value })}
        />
      </DialogContent>
    </Dialog>
  )
}

function BulkAssetLinkForm({
  transactions,
  pending,
  onCancel,
  onSubmit,
}: {
  transactions: Transaction[]
  pending: boolean
  onCancel: () => void
  onSubmit: (ids: string[], value: AssetLinkAction) => void
}) {
  const { t } = useTranslation()
  const id = useId()
  // The rows as the dialog opened on them: the selection is cleared while it
  // animates closed, and what is sent is what the counts below are about.
  const [rows] = useState(transactions)
  const [value, setValue] = useState<AssetLinkAction>(NEW_ASSET_LINK)
  const count = rows.filter(isUnlinkedPayout).length
  const skipped = rows.length - count

  return (
    <>
      <DialogHeader className="shrink-0">
        <DialogTitle>{t('assetIncome.bulkTitle', { count })}</DialogTitle>
        <DialogDescription>{t('assetIncome.bulkNote')}</DialogDescription>
      </DialogHeader>
      <div className="-mx-1 min-h-0 min-w-0 flex-1 space-y-3 overflow-y-auto px-1 pb-1">
        <AssetLinkFields id={id} value={value} onChange={setValue} basisLabel={t('assetIncome.bulkGrossBasis')} visibleLabels />
        {skipped > 0 && (
          <p className="text-xs text-muted-foreground">{t('assetIncome.bulkWillSkip', { skipped })}</p>
        )}
      </div>
      <DialogFooter className="shrink-0">
        <Button variant="outline" onClick={onCancel} disabled={pending}>{t('common.cancel')}</Button>
        <Button
          onClick={() => onSubmit(rows.map((tx) => tx.id), value)}
          disabled={pending || isInvalidAssetLink(value)}
        >
          {t('assetIncome.linkAction')}
        </Button>
      </DialogFooter>
    </>
  )
}
