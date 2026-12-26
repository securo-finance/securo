import { useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'

import { groups as groupsApi, transactions as transactionsApi } from '@/lib/api'
import { extractApiError } from '@/lib/api-errors'
import { formatCurrency } from '@/lib/format'
import { invalidateFinancialQueries } from '@/lib/invalidate-queries'
import { linkableAmount } from '@/lib/group-paybacks'
import { useDisplayLocale } from '@/hooks/use-display-locale'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import type { GroupSettlement, Transaction } from '@/types'

/**
 * The member being paid links the credit that really reached them to a
 * settlement someone else recorded. The server removes the credit the
 * settlement wrote for them, or only unlinks it when it holds their own
 * changes (splits, a transfer).
 */
export function SettlementReceiverLinkDialog({
  groupId,
  settlement,
  onClose,
}: {
  groupId: string
  settlement: GroupSettlement | null
  onClose: () => void
}) {
  const { t } = useTranslation()
  const locale = useDisplayLocale()
  const queryClient = useQueryClient()
  const [search, setSearch] = useState('')
  const [query, setQuery] = useState('')
  const [picked, setPicked] = useState<Transaction | null>(null)

  // Closing clears the search and the pick, so the next settlement starts fresh.
  const close = () => {
    setSearch('')
    setQuery('')
    setPicked(null)
    onClose()
  }

  useEffect(() => {
    const id = setTimeout(() => setQuery(search), 300)
    return () => clearTimeout(id)
  }, [search])

  const { data: options } = useQuery({
    queryKey: ['settle-receiver-link-options', query],
    queryFn: () =>
      transactionsApi.list({
        type: 'credit',
        q: query || undefined,
        limit: 20,
        sort_by: 'date',
        sort_dir: 'desc',
      }),
    enabled: !!settlement,
  })
  // Only a credit in the settlement's currency with room for all of it.
  const choices = settlement
    ? (options?.items ?? []).filter(
        (tx) =>
          tx.id !== settlement.receiver_transaction_id &&
          tx.source !== 'settlement' &&
          tx.currency === settlement.currency &&
          linkableAmount(tx) >= Number(settlement.amount),
      )
    : []

  const linkMutation = useMutation({
    mutationFn: (transactionId: string) =>
      groupsApi.settlements.linkReceiverTransaction(groupId, settlement!.id, transactionId),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['groups', groupId, 'settlements'] })
      queryClient.invalidateQueries({ queryKey: ['groups', groupId, 'balances'] })
      // The written credit may be gone, and the linked one is now taken:
      // every money view and every cached search of this dialog refresh.
      invalidateFinancialQueries(queryClient)
      queryClient.invalidateQueries({ queryKey: ['settle-receiver-link-options'] })
      toast.success(t('splitGroups.receiverLinked'))
      close()
    },
    onError: (err: unknown) => {
      toast.error(extractApiError(err, t('common.error')))
    },
  })

  return (
    <Dialog open={!!settlement} onOpenChange={(open) => !open && close()}>
      <DialogContent className="sm:max-w-md">
        <DialogHeader>
          <DialogTitle>{t('splitGroups.linkReceived')}</DialogTitle>
          <DialogDescription>
            {settlement &&
              t('splitGroups.linkReceivedHint', {
                amount: formatCurrency(Number(settlement.amount), settlement.currency, locale),
              })}
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-1.5">
          <Input
            type="text"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder={t('splitGroups.searchTransaction')}
            aria-label={t('splitGroups.searchTransaction')}
          />
          <div className="max-h-56 overflow-y-auto rounded-md border border-border divide-y divide-border">
            {choices.length === 0 ? (
              <p className="text-xs text-muted-foreground px-3 py-4 text-center">
                {t('splitGroups.noTransactions')}
              </p>
            ) : (
              choices.map((tx) => (
                <button
                  key={tx.id}
                  type="button"
                  aria-pressed={picked?.id === tx.id}
                  onClick={() => setPicked(tx)}
                  className={`w-full text-start px-3 py-2 text-sm flex items-center justify-between gap-3 ${
                    picked?.id === tx.id ? 'bg-primary/10' : 'hover:bg-muted/50'
                  }`}
                >
                  <span className="min-w-0 truncate">
                    <span className="text-muted-foreground">{tx.date}</span> · {tx.description}
                  </span>
                  <span className="shrink-0 tabular-nums text-muted-foreground">
                    {formatCurrency(Number(tx.amount), tx.currency, locale)}
                  </span>
                </button>
              ))
            )}
          </div>
        </div>
        <DialogFooter>
          <Button variant="outline" onClick={close}>
            {t('common.cancel')}
          </Button>
          <Button
            disabled={!picked || linkMutation.isPending}
            onClick={() => picked && linkMutation.mutate(picked.id)}
          >
            {t('splitGroups.linkTransaction')}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
