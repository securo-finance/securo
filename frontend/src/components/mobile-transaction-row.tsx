import { Fragment, useRef } from 'react'
import { getAccountTypeConfig } from '@/lib/account-type-config'
import { TransactionCategoryIcon } from '@/components/category-lines-display'
import { MobileTransactionTags, type ReimbursementState } from '@/components/mobile-transaction-tags'
import type { Transaction, Account } from '@/types'
import { ArrowLeftRight, Coins, Landmark, Paperclip } from 'lucide-react'
import { useCardSelection } from '@/hooks/use-card-selection'
import { usePrivacyMode } from '@/hooks/use-privacy-mode'
import { getAssetLabel } from '@/lib/asset-label'
import { useTranslation } from 'react-i18next'
import { formatCurrency, ltrAmount } from '@/lib/format'
import { isTransferTransaction } from '@/lib/transaction-transfer'
import { transactionDescription } from '@/lib/transaction-description'
import { ReportingDateBadge } from '@/components/reporting-date-badge'
import { formatReimbursementNet, isFullyAllocatedReimbursement } from '@/lib/reimbursements'
import { cn } from '@/lib/utils'
import { cardAccountName, cardSurfaceClassName, leadingAmount, withoutInstallmentSuffix } from '@/lib/mobile-transaction-card'
import { CardAmount, CardSelectButton, OtherCurrencyAmount, SelectedCheck, UnreadDot, ExcludedFromReportsIcon } from '@/components/mobile-card-parts'

// The tint of a selected card leaves these icons under 3:1 in light themes.
const SELECTED_ICON_TONE: Partial<Record<Account['type'], string>> = {
  savings: 'text-emerald-700',
  investment: 'text-amber-700',
}

interface MobileTransactionRowProps {
  tx: Transaction
  account: Account | undefined
  groupNameById: ReadonlyMap<string, string>
  selected: boolean
  selectable: boolean
  /** A selection is under way: tapping the card toggles it instead of opening. */
  selecting?: boolean
  canWrite: boolean
  highlighted: boolean
  highlightedRowRef?: React.Ref<HTMLDivElement>
  locale: string
  /** Locale for dates (follows the date-format setting); defaults to `locale`. */
  dateLocale?: string
  userCurrency: string
  onSelect: (id: string, shiftKey: boolean) => void
  onClick: (tx: Transaction, returnFocusTo?: HTMLButtonElement) => void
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
  groupNameById,
  selected,
  selectable,
  selecting = false,
  canWrite,
  highlighted,
  highlightedRowRef,
  locale,
  dateLocale,
  userCurrency,
  onSelect,
  onClick,
  showPayee = false,
  localizeOpeningBalance = false,
  showUnread = false,
}: MobileTransactionRowProps) {
  const { mask } = usePrivacyMode()
  const { t } = useTranslation()
  const descriptionButton = useRef<HTMLButtonElement>(null)
  const description = localizeOpeningBalance
    ? transactionDescription(tx.description, tx.source, t)
    : tx.description

  const virtual = tx.virtual === true
  const canOpen = canWrite && !virtual && !tx.is_shared && tx.source !== 'opening_balance'
  const { toggle, cardProps } = useCardSelection({
    selectable,
    selected,
    selecting,
    onToggle: (shiftKey) => onSelect(tx.id, shiftKey),
  })
  const active = selecting ? selectable : canOpen
  const descriptionClassName = 'line-clamp-3 w-full break-words rounded-sm text-start text-sm font-semibold leading-[19px] text-foreground focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring'
  // A bank often glues words with "|" or "*"; the line may break after either.
  const name = withoutInstallmentSuffix(description, tx)
    .split(/(?<=[|*])/)
    .map((part, index) => (
      <Fragment key={index}>
        {index > 0 && <wbr />}
        {part}
      </Fragment>
    ))

  const money = (value: number, currency: string) =>
    formatCurrency(Math.abs(value), currency, locale)

  // A reimbursed purchase leads with what is left of it, over its original amount.
  // An ignored row counts for nothing, so it shows its full amount and no net.
  const net = tx.is_ignored ? null : formatReimbursementNet(tx, locale)
  const netValue = Number(tx.reimbursement_net)
  const isCounterpart = tx.reimbursement_role === 'counterpart'
  const reimbursement: ReimbursementState | null =
    net != null ? (netValue > 0 ? 'partial' : 'reimbursed') : isCounterpart ? 'received' : null
  // On an account's own page the account's currency leads, as in its balance.
  const { displayAmount, foreign, leadsConverted, lead } = leadingAmount(tx, {
    userCurrency,
    locale,
    accountCurrency: showPayee ? account?.currency : undefined,
    hasNet: net != null,
  })
  const amount = mask(ltrAmount(net ?? `${tx.type === 'credit' ? '+' : '\u2212'}${lead}`))
  // Grey is money that does not count or has not happened yet.
  const muted =
    tx.is_ignored || virtual || isFullyAllocatedReimbursement(tx) || (net != null && netValue === 0)
  const isIncome = net != null && netValue < 0 ? tx.type !== 'credit' : tx.type === 'credit'
  const amountColor = muted
    ? 'text-muted-foreground'
    : isIncome
      // Emerald-700 is under 4.5:1 on the tint of a selected card.
      ? cn(selected ? 'text-emerald-800' : 'text-emerald-700', 'dark:text-emerald-400')
      : 'text-rose-700 dark:text-rose-400'
  const showUnreadDot = showUnread && tx.is_read === false && !tx.is_shared
  const showTransferIcon = isTransferTransaction(tx)
  const showExcludedIcon = tx.exclude_from_pnl && !tx.is_ignored
  const showAttachmentIcon = (tx.attachment_count ?? 0) > 0
  // The API sends the holdings a credit pays out for only with the assets
  // module on, so their presence is the switch.
  const showAssetLinkIcon = (tx.asset_links?.length ?? 0) > 0

  const payee = tx.payee_name || tx.payee
  const shownPayee = showPayee && payee !== tx.description ? payee : null
  const shownAccount = showPayee ? undefined : account
  const accountName = shownAccount && cardAccountName(shownAccount, tx)
  const accountType = shownAccount && getAccountTypeConfig(shownAccount.type)
  // On the card a checking account is the columned bank.
  const AccountTypeIcon = shownAccount?.type === 'checking' ? Landmark : accountType?.icon
  const counterpart = shownAccount ? tx.transfer_counterpart : null
  const digits = accountName?.digits && (
    <bdi dir="ltr" className="shrink-0 whitespace-nowrap tabular-nums">{`••${accountName.digits}`}</bdi>
  )
  const accountPart = shownAccount && accountName && accountType && AccountTypeIcon && (
    <span className="flex min-w-0 max-w-full items-center gap-[5px]">
      <AccountTypeIcon
        className={cn(
          'size-[13px] shrink-0',
          accountType.color,
          accountType.darkColor,
          selected && SELECTED_ICON_TONE[shownAccount.type],
        )}
        role="img"
        aria-label={t(accountType.label)}
      />
      <span className="flex min-w-0 gap-1">
        {accountName.name && <span className="truncate" dir="auto">{accountName.name}</span>}
        {digits}
      </span>
    </span>
  )
  const showAccountLine =
    !!shownPayee || !!shownAccount || showTransferIcon || showExcludedIcon ||
    showAttachmentIcon || showAssetLinkIcon
  const transferIcon = showTransferIcon && (
    <ArrowLeftRight
      className="h-3 w-3 shrink-0 text-blue-600 dark:text-blue-400"
      role="img"
      aria-label={t('transactions.transfer')}
    />
  )

  const counterpartPart = counterpart && (
    <span className="min-w-0 max-w-full truncate" dir="auto">{counterpart.account_name}</span>
  )
  const trailingIcons = (
    <>
      {showAttachmentIcon && <Paperclip className="size-3 shrink-0" />}
      <ExcludedFromReportsIcon tx={tx} />
      {showAssetLinkIcon && tx.asset_links && (
        <Coins className={cn('h-3 w-3 shrink-0 dark:text-emerald-400', selected ? 'text-emerald-700' : 'text-emerald-600')} role="img" aria-label={t('assetIncome.chipHint', { assets: tx.asset_links.map((l) => getAssetLabel({ name: l.asset_name, ticker: l.ticker, type: l.asset_type, isin: l.isin }).primary).join(', ') })} />
      )}
    </>
  )

  return (
    <div
      ref={highlighted ? highlightedRowRef : undefined}
      className={cn(
        cardSurfaceClassName({ selected, highlighted, selectable }),
        'px-2.5 py-[11px] min-[360px]:px-3.5',
        active ? 'cursor-pointer' : 'cursor-default',
        active && !selected && 'active:bg-muted/60',
      )}
      {...cardProps}
      onClick={canOpen ? () => onClick(tx, descriptionButton.current ?? undefined) : undefined}
    >
      {toggle && (
        <CardSelectButton selected={selected} label={t('transactions.selectTransaction', { description })} onToggle={toggle} />
      )}
      <div className="flex items-center gap-2 min-[360px]:gap-[11px]">
        {/* Category icon, which a selected row swaps for a check in the same space */}
        <div className="relative shrink-0">
          <div
            className={cn(
              'transition-[opacity,visibility] duration-150 motion-reduce:transition-none',
              selected && 'invisible opacity-0',
            )}
          >
            <TransactionCategoryIcon tx={tx} size="md" />
          </div>
          {selectable && <SelectedCheck selected={selected} />}
          {showUnreadDot && !selected && <UnreadDot />}
        </div>

        {/* Name and account */}
        <div className="min-w-0 flex-1">
          {(selecting ? selectable : canOpen) ? (
            <button
              ref={descriptionButton}
              type="button"
              // During a selection the name toggles, like the rest of the card.
              aria-pressed={selecting ? selected : undefined}
              className={descriptionClassName}
            >
              {name}
            </button>
          ) : (
            <p className={descriptionClassName}>{name}</p>
          )}
          {showAccountLine && (counterpart ? (
            // A transfer takes two lines: the account the money leaves, then
            // the one that receives it.
            <div className="mt-0.5 flex flex-col items-start text-xs leading-[19px] text-muted-foreground">
              {tx.type === 'credit' ? counterpartPart : accountPart}
              <div className="flex min-w-0 max-w-full items-center gap-x-[3px]">
                {transferIcon}
                {tx.type === 'credit' ? accountPart : counterpartPart}
                {trailingIcons}
              </div>
            </div>
          ) : (
            <div className="mt-0.5 flex items-center gap-x-1.5 text-xs leading-[19px] text-muted-foreground">
              {shownPayee && <span className="min-w-0 truncate" dir="auto">{shownPayee}</span>}
              {accountPart}
              {transferIcon}
              {trailingIcons}
            </div>
          ))}
        </div>

        {/* Tags and amount. A very long amount widens the column rather than wrap. */}
        <div className="flex shrink-0 flex-col items-end text-end min-[360px]:min-w-[6.75rem]">
          <MobileTransactionTags
            tx={tx}
            groupNameById={groupNameById}
            dateLocale={dateLocale ?? locale}
            reimbursement={reimbursement}
          />
          <CardAmount amount={amount} className={cn(amountColor, tx.is_ignored && 'line-through')} />
          {net != null && (
            <span className="whitespace-nowrap text-xs text-muted-foreground tabular-nums">
              {t('reimbursements.rowOf', { amount: mask(money(displayAmount, tx.currency)) })}
            </span>
          )}
          <OtherCurrencyAmount
            tx={tx}
            foreign={foreign}
            leadsConverted={leadsConverted}
            displayAmount={displayAmount}
            userCurrency={userCurrency}
            locale={locale}
          />
          {isCounterpart && !isFullyAllocatedReimbursement(tx) && (
            <p className="w-0 min-w-full text-[11px] text-muted-foreground tabular-nums">
              {t('reimbursements.rowLeft', {
                amount: ltrAmount(mask(money(Number(tx.reimbursement_unallocated ?? 0), tx.currency))),
              })}
            </p>
          )}
        </div>
      </div>
      {/* Reporting and bank dates, under the name: too long for the text column. */}
      <div
        className="ps-10 empty:hidden min-[360px]:ps-[43px]"
      >
        <ReportingDateBadge tx={tx} locale={dateLocale ?? locale} />
      </div>
    </div>
  )
}
