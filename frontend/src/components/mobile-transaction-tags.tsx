import { useTranslation } from 'react-i18next'
import {
  Calendars,
  CalendarClock,
  CircleDashed,
  Clock,
  EyeClosed,
  Flag,
  HandCoins,
  Repeat,
  Undo2,
  Users,
  WalletCards,
  type LucideIcon,
} from 'lucide-react'
import { CategorySplitBadge } from '@/components/category-lines-display'
import { useHasModule } from '@/contexts/workspace-context'
import { isSplitByCategory } from '@/lib/category-lines'
import { flagDescription, flagState } from '@/lib/transaction-flag'
import { shouldShowPendingBadge } from '@/lib/transaction-status'
import { cn } from '@/lib/utils'
import type { Transaction } from '@/types'

const TONES = {
  installment: 'border-amber-200 bg-amber-100 text-amber-800 dark:border-amber-500/30 dark:bg-amber-500/10 dark:text-amber-400',
  amber: 'border-amber-200 bg-amber-50 text-amber-700 dark:border-amber-500/30 dark:bg-amber-500/10 dark:text-amber-300',
  rose: 'border-rose-200 bg-rose-50 text-rose-700 dark:border-rose-500/30 dark:bg-rose-500/10 dark:text-rose-300',
  // Fixed, so that the instance's accent colour does not restyle a tag.
  indigo: 'border-indigo-100 bg-indigo-50 text-indigo-600 dark:border-indigo-500/30 dark:bg-indigo-500/10 dark:text-indigo-300',
  violet: 'border-violet-200 bg-violet-50 text-violet-700 dark:border-violet-900 dark:bg-violet-950/40 dark:text-violet-300',
  gray: 'border-gray-200 bg-gray-100 text-gray-600 dark:border-gray-500/30 dark:bg-gray-500/15 dark:text-gray-300',
  teal: 'border-teal-200 bg-teal-50 text-teal-700 dark:border-teal-900 dark:bg-teal-950/40 dark:text-teal-300',
}

// A longer tag is cut at 109 px, a hair over the amount column's 108.
const TAG =
  'inline-flex max-w-[6.8125rem] items-center gap-1 rounded-full border px-1.5 text-[10px] font-semibold uppercase tabular-nums leading-[15px] tracking-wide'

interface TagProps {
  icon: LucideIcon
  tone: keyof typeof TONES
  children: string
  /** Read in place of the text, when the text alone does not say enough. */
  label?: string
  iconClassName?: string
  flag?: string
  /** Never cut: the column widens to fit the text. */
  whole?: boolean
}

function Tag({ icon: Icon, tone, children, label, iconClassName, flag, whole }: TagProps) {
  return (
    <span
      className={cn(TAG, TONES[tone], tone === 'installment' && 'gap-[3px]', whole && 'max-w-none')}
      role={label ? 'img' : undefined}
      aria-label={label}
      data-flag-state={flag}
    >
      <Icon className={cn('shrink-0', tone === 'installment' ? 'size-[11px]' : 'size-3', iconClassName)} aria-hidden="true" />
      <span className="truncate">{children}</span>
    </span>
  )
}

/** How a reimbursement link changes what the card's amount says. */
export type ReimbursementState = 'partial' | 'reimbursed' | 'received'

/**
 * The tags of a phone transaction card, one per line, above the amount. What
 * asks for action comes first, then what the row is, then what changes the
 * amount, so the tag nearest the figure is the one that explains it.
 */
export function MobileTransactionTags({
  tx,
  groupNameById,
  dateLocale,
  reimbursement,
}: {
  tx: Transaction
  groupNameById: ReadonlyMap<string, string>
  /** Locale for the reminder date (follows the date-format setting). */
  dateLocale: string
  reimbursement: ReimbursementState | null
}) {
  const { t, i18n } = useTranslation()
  const hasModule = useHasModule()
  const flag = flagState(tx)
  const unpaid = tx.is_paid === false
  const pending = shouldShowPendingBadge(tx)
  const projected = tx.virtual === true
  const recurring = tx.recurring_transaction_id != null && !projected
  const installment = tx.installment_number != null && tx.total_installments != null
  const split = isSplitByCategory(tx)
  const pockets = hasModule('goals') ? (tx.goal_allocations ?? []).map((item) => item.goal_name) : []
  const group = !!tx.group_id
  const groupName = tx.group_id ? groupNameById.get(tx.group_id) : undefined
  const payback = !!tx.settled_by?.length

  const any =
    flag !== 'none' || unpaid || pending || recurring || installment || split || pockets.length > 0 ||
    group || payback || projected || tx.is_ignored || reimbursement !== null
  if (!any) return null

  // The visible word is short; the date and the note are in the name.
  const flagLabel = flagDescription(
    flag === 'overdue' ? t('transactions.flagOverdue') : t('transactions.flaggedBadge'),
    tx,
    dateLocale,
    t,
  )

  // Who paid back, by name. One unknown name and the tag keeps the plain word:
  // a count or a list that leaves a group out would not say which paid.
  const paidBy = [...new Set(tx.settled_by?.map((s) => s.group_id))].map((id) => groupNameById.get(id))
  const paidByNames = paidBy.filter((name) => name !== undefined)
  let paybackText = t('splitGroups.settlementBadge')
  // "Payback (settlement)" is too long to show and reads like a reimbursement.
  let paybackLabel = t('splitGroups.shareSettlement')
  if (payback && paidByNames.length === paidBy.length) {
    if (paidByNames.length === 1) {
      paybackText = paidByNames[0]
      paybackLabel = t('splitGroups.settlementFromGroup', { group: paidByNames[0] })
    } else {
      paybackText = t('splitGroups.settlementGroupCount', { count: paidByNames.length })
      paybackLabel = t('splitGroups.settlementFromGroups', {
        count: paidByNames.length,
        groups: new Intl.ListFormat(i18n.language).format(paidByNames),
      })
    }
  }

  return (
    <div className="mb-0.5 flex flex-col items-end gap-[3px]" data-testid="transaction-badges">
      {flag !== 'none' && (
        <Tag
          icon={Flag}
          iconClassName="fill-current"
          tone={flag === 'overdue' ? 'rose' : 'amber'}
          label={flagLabel}
          flag={flag}
        >
          {flag === 'overdue' ? t('transactions.flagReminder') : t('transactions.flaggedBadge')}
        </Tag>
      )}
      {unpaid && <Tag icon={CircleDashed} tone="amber">{t('transactions.unpaid')}</Tag>}
      {pending && <Tag icon={Clock} tone="amber">{t('transactions.pending')}</Tag>}
      {recurring && <Tag icon={Repeat} tone="indigo">{t('transactions.recurringBadge')}</Tag>}
      {installment && (
        <Tag
          icon={Calendars}
          tone="installment"
          label={t('transactions.installmentLabel', {
            number: tx.installment_number,
            total: tx.total_installments,
          })}
        >
          {`${tx.installment_number}/${tx.total_installments}`}
        </Tag>
      )}
      {split && (
        // The pseudo-element is the tap area, 44 px. It grows upwards, over tags
        // that take no tap; as the first tag it stops at the card's edge and
        // grows the rest downwards.
        <CategorySplitBadge
          tx={tx}
          className={cn(
            'relative max-w-[6.8125rem] py-0 leading-[15px] [&_svg]:size-3 [&_svg]:shrink-0 [&>span]:truncate after:absolute after:inset-x-0',
            flag !== 'none' || unpaid || pending || recurring || installment
              ? 'after:-top-[27px] after:-bottom-0.5'
              : 'after:-top-[11px] after:-bottom-[18px]',
          )}
        />
      )}
      {pockets.length > 0 && (
        // One Pocket shows its name, several their number; the label names them all.
        <Tag
          icon={WalletCards}
          tone="violet"
          label={`${t('goals.selectedPockets', { count: pockets.length })}: ${pockets.join(', ')}`}
        >
          {pockets.length === 1 ? pockets[0] : t('goals.selectedPockets', { count: pockets.length })}
        </Tag>
      )}
      {group && (
        <Tag icon={Users} tone="violet">
          {tx.is_shared && tx.parent_owner_name
            ? tx.parent_owner_name
            : t('splitGroups.ownerRowBadge', { group: groupName ?? '' })}
        </Tag>
      )}
      {payback && (
        <Tag icon={HandCoins} tone="violet" label={paybackLabel}>
          {paybackText}
        </Tag>
      )}
      {projected && <Tag icon={CalendarClock} tone="indigo">{t('transactions.projected')}</Tag>}
      {tx.is_ignored && <Tag icon={EyeClosed} tone="gray">{t('transactions.ignored')}</Tag>}
      {reimbursement && (
        // The word tells what the amount is, so it shows whole in every language.
        <Tag icon={Undo2} tone="teal" whole>
          {reimbursement === 'partial'
            ? t('reimbursements.partial')
            : reimbursement === 'reimbursed'
              ? t('reimbursements.reimbursed')
              : t('reimbursements.badge')}
        </Tag>
      )}
    </div>
  )
}
