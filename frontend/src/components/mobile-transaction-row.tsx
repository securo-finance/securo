import { useRef } from 'react'
import { getAccountName } from '@/lib/account-utils'
import { AccountIcon } from '@/components/account-icon'
import { CategorySplitBadge, TransactionCategoryIcon } from '@/components/category-lines-display'
import { isSplitByCategory } from '@/lib/category-lines'
import type { Transaction, Account } from '@/types'
import { AlertTriangle, ArrowLeftRight, CalendarClock, ChartNoAxesColumn, CircleDashed, Clock, Coins, EyeClosed, Paperclip, Repeat, WalletCards } from 'lucide-react'
import { usePrivacyMode } from '@/hooks/use-privacy-mode'
import { useHasModule } from '@/contexts/workspace-context'
import { TransactionFlagMarker } from '@/components/transaction-flag-marker'
import { getAssetLabel } from '@/lib/asset-label'
import { useTranslation } from 'react-i18next'
import { formatCurrency, ltrAmount } from '@/lib/format'
import { shouldShowPendingBadge } from '@/lib/transaction-status'
import { isTransferTransaction } from '@/lib/transaction-transfer'
import { transactionDescription } from '@/lib/transaction-description'
import { ReportingDateBadge } from '@/components/reporting-date-badge'
import { ReimbursementAmountNote, ReimbursementBadge } from '@/components/reimbursement-display'
import { isFullyAllocatedReimbursement } from '@/lib/reimbursements'
import { PaybackBadge } from '@/components/payback-badge'

interface MobileTransactionRowProps {
  tx: Transaction
  account: Account | undefined
  groupName: string | undefined
  selected: boolean
  selectable: boolean
  canWrite: boolean
  highlighted: boolean
  highlightedRowRef?: React.Ref<HTMLDivElement>
  locale: string
  /** Locale for dates (follows the date-format setting); defaults to `locale`. */
  dateLocale?: string
  userCurrency: string
  onSelect: (id: string, shiftKey: boolean) => void
  onClick: (tx: Transaction, returnFocusTo?: HTMLButtonElement) => void
  /** Turns the transaction into a bill; the phone list has no context menu. */
  onMakeRecurring?: (tx: Transaction) => void
  /** Show the payee instead of the account name in an account-scoped view. */
  showPayee?: boolean
  /** Localize synthetic opening-balance descriptions only in account detail. */
  localizeOpeningBalance?: boolean
  /**
   * Show the "new" dot. Opt-in: only a caller whose click clears the marker
   * should show it, or the dot would stay after the row is opened.
   */
  showUnread?: boolean
}

export function MobileTransactionRow({
  tx,
  account,
  groupName,
  selected,
  selectable,
  canWrite,
  highlighted,
  highlightedRowRef,
  locale,
  dateLocale,
  userCurrency,
  onSelect,
  onClick,
  onMakeRecurring,
  showPayee = false,
  localizeOpeningBalance = false,
  showUnread = false,
}: MobileTransactionRowProps) {
  const { mask } = usePrivacyMode()
  const { t } = useTranslation()
  const hasModule = useHasModule()
  const descriptionButton = useRef<HTMLButtonElement>(null)
  const description = localizeOpeningBalance
    ? transactionDescription(tx.description, tx.source, t)
    : tx.description

  const displayAmount = tx.is_shared && tx.viewer_share != null
    ? Number(tx.viewer_share)
    : Number(tx.amount)

  const amountColor = tx.is_ignored
    ? 'text-gray-500'
    : tx.type === 'credit'
      ? 'text-emerald-600'
      : 'text-rose-500'

  const virtual = tx.virtual === true
  const canOpen = canWrite && !virtual && !tx.is_shared && tx.source !== 'opening_balance'
  const descriptionClassName = 'line-clamp-2 w-full break-words rounded-sm text-start text-sm font-semibold leading-tight text-foreground focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring'

  // Badges that ride under the description. They are listed once here so the
  // row only renders the badge line when at least one of them is on.
  const showGroupBadge = !!tx.group_id
  const showPaybackBadge = !!tx.settled_by?.length
  const showUnreadDot = showUnread && tx.is_read === false && !tx.is_shared
  const showSplitBadge = isSplitByCategory(tx)
  const showReimbursementBadge = isFullyAllocatedReimbursement(tx)
  const showTransferIcon = isTransferTransaction(tx)
  const showExcludedIcon = tx.exclude_from_pnl && !tx.is_ignored
  const showUnpaidIcon = tx.is_paid === false
  const showRecurringBadge = tx.recurring_transaction_id != null && !virtual
  const showInstallmentBadge = tx.installment_number != null && tx.total_installments != null
  const showPendingBadge = shouldShowPendingBadge(tx)
  const showAttachmentIcon = (tx.attachment_count ?? 0) > 0
  const pocketCount = hasModule('goals') ? (tx.goal_allocations?.length ?? 0) : 0
  // The API sends the holdings a credit pays out for only with the assets
  // module on, so their presence is the switch.
  const showAssetLinkIcon = (tx.asset_links?.length ?? 0) > 0
  const hasBadges =
    pocketCount > 0 ||
    showGroupBadge ||
    showPaybackBadge ||
    showUnreadDot ||
    showSplitBadge ||
    showReimbursementBadge ||
    showTransferIcon ||
    virtual ||
    tx.is_ignored ||
    showExcludedIcon ||
    tx.is_flagged === true ||
    showUnpaidIcon ||
    showRecurringBadge ||
    showInstallmentBadge ||
    showPendingBadge ||
    showAttachmentIcon ||
    showAssetLinkIcon

  return (
    <div
      ref={highlighted ? highlightedRowRef : undefined}
      className={`flex items-start gap-2 px-2.5 py-2.5 border-b border-border last:border-0 transition-colors ${
        selected ? 'bg-primary/5' : 'bg-card'
      } ${highlighted ? 'securo-highlight-flash' : ''} ${
        virtual ? 'opacity-80' : ''
      } ${
        canOpen ? 'cursor-pointer active:bg-muted/60' : 'cursor-default'
      }`}
      onClick={canOpen ? () => onClick(tx, descriptionButton.current ?? undefined) : undefined}
    >
      {/* Checkbox */}
      {selectable && (
        <label className="-ms-1.5 grid size-8 shrink-0 cursor-pointer place-items-center" onClick={(event) => event.stopPropagation()}>
          <input
            type="checkbox"
            aria-label={description}
            checked={selected}
            onChange={() => {}}
            onClick={(event) => onSelect(tx.id, event.shiftKey)}
            className="size-4 cursor-pointer rounded border-border accent-primary"
          />
        </label>
      )}

      {/* Category Icon */}
      <div className="shrink-0">
        <TransactionCategoryIcon tx={tx} size="md" />
      </div>

      {/* Content */}
      <div className="min-w-0 flex-1">
        {canOpen ? (
          <button ref={descriptionButton} type="button" className={descriptionClassName}>
            {description}
          </button>
        ) : (
          <p className={descriptionClassName}>{description}</p>
        )}
        {hasBadges && (
          <div className="mt-0.5 flex flex-wrap items-center gap-x-1.5 gap-y-0.5" data-testid="transaction-badges">
            {showGroupBadge && (
              <span className="inline-flex items-center text-[9px] font-semibold uppercase tracking-wide text-violet-700 bg-violet-50 border border-violet-200 dark:bg-violet-950/40 dark:text-violet-300 dark:border-violet-900 px-1 py-0.5 rounded-full shrink-0">
                {tx.is_shared && tx.parent_owner_name ? tx.parent_owner_name : t('splitGroups.ownerRowBadge', { group: groupName ?? '' })}
              </span>
            )}
            {showPaybackBadge && <PaybackBadge tx={tx} />}
            {showUnreadDot && (
              <span
                className="h-1.5 w-1.5 shrink-0 rounded-full bg-sky-500"
                title={t('transactions.newBadge')}
                role="img"
                aria-label={t('transactions.newBadge')}
              />
            )}
            {showSplitBadge && <CategorySplitBadge tx={tx} compact className="shrink-0 text-[9px] px-1" />}
            {showReimbursementBadge && <ReimbursementBadge compact className="shrink-0 text-[9px] px-1" />}
            {showTransferIcon && (
              <ArrowLeftRight
                className="h-3 w-3 text-blue-600 shrink-0"
                aria-label={t('transactions.transfer')}
              />
            )}
            {pocketCount > 0 && (
              <span
                className="inline-flex items-center gap-0.5 text-[9px] font-semibold text-violet-700 dark:text-violet-300 shrink-0"
                title={tx.goal_allocations?.map(item => item.goal_name).join(', ')}
              >
                <WalletCards className="h-3 w-3" />
                {pocketCount}
              </span>
            )}
            {virtual && (
              <CalendarClock className="h-3 w-3 text-primary shrink-0" />
            )}
            {tx.is_ignored && (
              <EyeClosed className="h-3 w-3 text-gray-500 shrink-0" />
            )}
            {showExcludedIcon && (
              <ChartNoAxesColumn
                className="h-3 w-3 text-slate-500 shrink-0"
                aria-label={t('transactions.excludedFromReports')}
              />
            )}
            <TransactionFlagMarker tx={tx} locale={dateLocale ?? locale} className="[&>svg]:h-3 [&>svg]:w-3" />
            {/* Unpaid (issue #15). The mark itself is flipped in the dialog the
                row opens; here it only says the money has not moved. */}
            {showUnpaidIcon && (
              <CircleDashed
                className="h-3 w-3 shrink-0 text-amber-500"
                role="img"
                aria-label={t('transactions.unpaid')}
              >
                <title>{t('transactions.unpaid')}</title>
              </CircleDashed>
            )}
            {showRecurringBadge && (
              <span className="text-[9px] font-semibold uppercase tracking-wide text-primary bg-primary/5 border border-primary/10 px-1 py-0.5 rounded-full shrink-0">
                R
              </span>
            )}
            {showAssetLinkIcon && tx.asset_links && (
              <Coins className="h-3 w-3 shrink-0 text-emerald-600 dark:text-emerald-400" role="img" aria-label={t('assetIncome.chipHint', { assets: tx.asset_links.map((l) => getAssetLabel({ name: l.asset_name, ticker: l.ticker, type: l.asset_type, isin: l.isin }).primary).join(', ') })} />
            )}
            {showInstallmentBadge && (
              <span className="text-[9px] font-bold tabular-nums text-amber-700 dark:text-amber-400 bg-amber-100 dark:bg-amber-500/20 border border-amber-200 dark:border-amber-500/30 px-1 py-0.5 rounded-full shrink-0">
                {tx.installment_number}/{tx.total_installments}
              </span>
            )}
            {showPendingBadge && (
              <span
                title={t('transactions.pending')}
                className="shrink-0 inline-flex items-center justify-center rounded-full border border-amber-200 bg-amber-50 p-0.5 dark:border-amber-500/30 dark:bg-amber-500/10"
              >
                <Clock size={12} className="text-amber-500" role="img" aria-label={t('transactions.pending')} />
              </span>
            )}
            {showAttachmentIcon && (
              <Paperclip size={11} className="text-muted-foreground shrink-0" />
            )}
          </div>
        )}

        {/* Account row or payee row */}
        {showPayee ? (
          (tx.payee_name || tx.payee) && (tx.payee_name || tx.payee) !== tx.description ? (
            <p className="text-xs text-muted-foreground mt-0.5 truncate">
              {tx.payee_name || tx.payee}
            </p>
          ) : null
        ) : (
          account && (
            <div className="flex items-center gap-1.5 mt-0.5">
              <AccountIcon account={account} size="xs" />
              <span className="text-xs text-muted-foreground truncate">
                {getAccountName(account)}
              </span>
              {tx.transfer_counterpart && (
                <>
                  <ArrowLeftRight className="h-3 w-3 text-blue-600 shrink-0" aria-hidden="true" />
                  <span className="text-xs text-muted-foreground truncate">
                    {tx.transfer_counterpart.account_name}
                  </span>
                </>
              )}
            </div>
          )
        )}
        <ReportingDateBadge tx={tx} locale={dateLocale ?? locale} />
        <div className="mt-0.5 flex flex-wrap items-center justify-end gap-x-1">
          <div className="min-w-0 text-end">
            <span className={`break-words text-sm font-bold tabular-nums ${amountColor}`}>
              {mask(
                ltrAmount(`${tx.is_ignored ? ' ' : tx.type === 'credit' ? '+' : '\u2212'}${formatCurrency(
                  Math.abs(displayAmount),
                  tx.currency,
                  locale,
                )}`),
              )}
            </span>
            <ReimbursementAmountNote tx={tx} locale={locale} mask={mask} />
            {tx.amount_primary != null && tx.currency !== userCurrency && (
              <div className="mt-0.5 flex items-center justify-end gap-0.5">
                {tx.fx_fallback && (
                  <AlertTriangle size={10} className="shrink-0 text-amber-500" />
                )}
                <span className="text-[10px] text-muted-foreground tabular-nums">
                  {mask(formatCurrency(Math.abs(tx.amount_primary), userCurrency, locale))}
                </span>
              </div>
            )}
          </div>
          {onMakeRecurring && (
            <button
              type="button"
              aria-label={t('transactions.makeRecurring')}
              onClick={(event) => {
                event.stopPropagation()
                onMakeRecurring(tx)
              }}
              className="grid size-9 shrink-0 place-items-center rounded-md text-muted-foreground hover:bg-muted hover:text-primary focus-visible:outline-2 focus-visible:outline-ring"
            >
              <Repeat size={16} />
            </button>
          )}
        </div>
      </div>
    </div>
  )
}
