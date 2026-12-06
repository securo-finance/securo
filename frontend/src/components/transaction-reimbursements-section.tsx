import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { Undo2 } from 'lucide-react'
import { Button } from '@/components/ui/button'
import {
  ReimbursementDialog,
  type ReimbursementAccount,
  type ReimbursementDialogMode,
} from '@/components/reimbursement-dialog'
import { transactions as transactionsApi } from '@/lib/api'
import { formatCurrency, ltrAmount } from '@/lib/format'
import { formatReimbursementNet, type ReimbursementSource } from '@/lib/reimbursements'
import { useDisplayLocale } from '@/hooks/use-display-locale'
import type { Transaction, TransactionReimbursements } from '@/types'

/** What the transaction form shows in place of a hidden amount. */
const HIDDEN_AMOUNT = '•••••'

/**
 * The row's place in its links, read the way the list reads it: a row that
 * pays something back counts as a counterpart.
 */
function fromLinks(transaction: Transaction, links: TransactionReimbursements): ReimbursementSource {
  const base = { type: transaction.type, currency: transaction.currency }
  if (links.anchors.length > 0) {
    return { ...base, reimbursement_role: 'counterpart', reimbursement_unallocated: Number(links.unallocated) }
  }
  if (links.counterparts.length > 0) {
    return {
      ...base,
      reimbursement_role: 'anchor',
      reimbursement_net: links.net_amount == null ? null : Number(links.net_amount),
    }
  }
  return { ...base, reimbursement_role: null }
}

/**
 * A saved row's reimbursement links in the transaction dialog: what the row
 * nets to, or what is left of it, and the picker to change them.
 */
export function TransactionReimbursementsSection({
  transaction,
  accounts,
  hideAmounts = false,
}: {
  transaction: Transaction
  accounts: ReimbursementAccount[]
  /** The parent form hides its amounts (privacy mode) until the user reveals them. */
  hideAmounts?: boolean
}) {
  const { t } = useTranslation()
  const locale = useDisplayLocale()
  const [mode, setMode] = useState<ReimbursementDialogMode | null>(null)

  // `transaction` is the row as it was when the form opened. The links come
  // from the query the picker refreshes on save, so the section follows a link
  // or unlink made from here; until they load, the row's own fields stand.
  const { data: links } = useQuery({
    queryKey: ['reimbursements', transaction.id],
    queryFn: () => transactionsApi.reimbursements(transaction.id),
    enabled: !transaction.transfer_pair_id,
  })
  const source = links ? fromLinks(transaction, links) : transaction

  // A transfer cannot be linked. Saying so beats dropping the section, above
  // all for a row linked before it was paired.
  if (transaction.transfer_pair_id) {
    return (
      <div className="space-y-2 rounded-lg border border-border bg-muted/30 p-3">
        <span className="inline-flex items-center gap-2 text-sm font-medium text-muted-foreground">
          <Undo2 size={14} />
          {t('reimbursements.title')}
        </span>
        <p className="text-xs text-muted-foreground">
          {transaction.reimbursement_role
            ? t('reimbursements.disabledTransferLinked')
            : t('reimbursements.disabledTransfer')}
        </p>
      </div>
    )
  }

  const role = source.reimbursement_role
  const net = formatReimbursementNet(source, locale)
  // The net and what is left are amounts like the one the form hides.
  const amount = (text: string) => (hideAmounts ? HIDDEN_AMOUNT : ltrAmount(text))
  const summary =
    role === 'anchor'
      ? net != null ? t('reimbursements.sectionNet', { amount: amount(net) }) : t('reimbursements.sectionLinked')
      : role === 'counterpart'
        ? t('reimbursements.sectionLeft', {
            amount: amount(
              formatCurrency(Math.abs(Number(source.reimbursement_unallocated ?? 0)), transaction.currency, locale),
            ),
          })
        : t('reimbursements.sectionEmpty')

  return (
    <div className="space-y-2 rounded-lg border border-teal-200 dark:border-teal-900 p-3">
      <span className="inline-flex items-center gap-2 text-sm font-medium">
        <Undo2 size={14} className="text-teal-600 dark:text-teal-400" />
        {t('reimbursements.title')}
      </span>
      <p className="text-xs text-muted-foreground tabular-nums">{summary}</p>
      <div className="flex flex-wrap gap-2">
        {role !== 'counterpart' && (
          <Button type="button" variant="outline" size="sm" onClick={() => setMode('counterparts')}>
            {role === 'anchor' ? t('reimbursements.manage') : t('reimbursements.addReimbursements')}
          </Button>
        )}
        {role !== 'anchor' && (
          <Button type="button" variant="outline" size="sm" onClick={() => setMode('anchors')}>
            {role === 'counterpart' ? t('reimbursements.manage') : t('reimbursements.linkAsReimbursement')}
          </Button>
        )}
      </div>
      <ReimbursementDialog
        open={mode != null}
        onClose={() => setMode(null)}
        transaction={transaction}
        mode={mode ?? 'counterparts'}
        accounts={accounts}
      />
    </div>
  )
}
