import { Fragment, useRef } from 'react'
import { getAccountName } from '@/lib/account-utils'
import { getAccountTypeConfig } from '@/lib/account-type-config'
import { TransactionCategoryIcon } from '@/components/category-lines-display'
import { MobileTransactionTags, type ReimbursementState } from '@/components/mobile-transaction-tags'
import type { Transaction, Account } from '@/types'
import { AlertTriangle, ArrowLeftRight, ChartNoAxesColumn, Check, Coins, Landmark, Paperclip } from 'lucide-react'
import { useLongPress } from '@/hooks/use-long-press'
import { usePrivacyMode } from '@/hooks/use-privacy-mode'
import { getAssetLabel } from '@/lib/asset-label'
import { useTranslation } from 'react-i18next'
import { formatCurrency, ltrAmount } from '@/lib/format'
import { isTransferTransaction } from '@/lib/transaction-transfer'
import { transactionDescription } from '@/lib/transaction-description'
import { ReportingDateBadge } from '@/components/reporting-date-badge'
import { formatReimbursementNet, isFullyAllocatedReimbursement } from '@/lib/reimbursements'
import { cn } from '@/lib/utils'

/** The description without the "2/5" the installment tag already shows. */
function withoutInstallmentSuffix(description: string, tx: Transaction): string {
  if (tx.installment_number == null || tx.total_installments == null) return description
  const suffix = new RegExp(`(?:\\s+[-–])?\\s+${tx.installment_number}/${tx.total_installments}$`)
  return description.replace(suffix, '') || description
}

// Bank wording, not interface text: banks end card names with these words, whatever language the app is shown in.
// Matched on the decomposed name, so that accents (missing or misplaced) and case do not matter.
const CARD_WORDS_AT_END = new RegExp(
  `[\\s(|·–—-]+${'cartao de credito'.replace(/\S/g, '$&\\p{M}*').replace(/ /g, '\\s+')}\\)?\\s*$`,
  'iu',
)

/**
 * The account as a card names it. The digits are those of the card the purchase
 * was made with, as the transaction dialog shows them, else the credit card
 * account's own. A credit card with known digits, named by the bank or by the
 * person, loses its own digits and the words the icon already says at the end of
 * its name; the digits are shown apart so they are never cut.
 */
function cardAccountName(account: Account, tx: Transaction): { name: string; digits: string | null } {
  const full = getAccountName(account)
  const isCard = account.type === 'credit_card'
  const own = isCard ? account.masked_number : null
  const digits = tx.card_masked_number || own
  if (!isCard || !digits) return { name: full, digits: digits || null }
  const escaped = (own ?? '').replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
  // "Bank 1234", "Bank •••• 1234", "Bank ****-1234", "Bank (final 1234)".
  const trailingDigits = new RegExp(
    `[\\s(–—-]*(?:\\bfinal\\s+)?(?:[•*]+[\\s–—-]*)*(?<![0-9A-Za-z])${escaped}\\)?\\s*$`,
    'i',
  )
  const name = own ? full.replace(trailingDigits, '').trim() : full
  const decomposed = name.normalize('NFD')
  const words = CARD_WORDS_AT_END.exec(decomposed)
  const short = words ? decomposed.slice(0, words.index).normalize('NFC').trim() : ''
  return { name: short || name, digits }
}

// The tint of a selected card leaves these icons under 3:1 in light themes.
const SELECTED_ICON_TONE: Partial<Record<Account['type'], string>> = {
  savings: 'text-emerald-700',
  investment: 'text-amber-700',
}

/** Smaller type for a longer amount, which never wraps nor is cut. */
function amountSize(amount: string): string {
  // The bidi isolates take no width.
  const length = amount.replace(/[\u2066-\u2069]/g, '').length
  if (length <= 13) return 'text-[15px]'
  if (length === 14) return 'text-[13px]'
  return length <= 16 ? 'text-xs' : 'text-[11px]'
}

interface MobileTransactionRowProps {
  tx: Transaction
  account: Account | undefined
  groupName: string | undefined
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
  groupName,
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

  const displayAmount = tx.is_shared && tx.viewer_share != null
    ? Number(tx.viewer_share)
    : Number(tx.amount)

  const virtual = tx.virtual === true
  const canOpen = canWrite && !virtual && !tx.is_shared && tx.source !== 'opening_balance'
  // With Shift the list selects the whole range from the last one.
  const toggle = selectable ? (shiftKey = false) => onSelect(tx.id, shiftKey) : undefined
  const { takeClick, ...longPress } = useLongPress(
    // A selected row arms no hold: the finger lifting is a tap, which takes it out.
    toggle && !selected ? toggle : undefined,
  )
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
  // Money in another currency leads with the figure the server converted it to,
  // unless that is a fallback stamp, which is no conversion and goes under.
  // The converted figure is of the whole row, so a row that shows a share or a
  // net has none.
  const foreign =
    tx.amount_primary != null && tx.currency !== userCurrency &&
    net == null && !(tx.is_shared && tx.viewer_share != null)
  // On an account's own page the account's currency leads, as in its balance.
  const inAccountCurrency = showPayee && tx.currency === account?.currency
  const leadsConverted = foreign && !tx.fx_fallback && !inAccountCurrency
  const lead = leadsConverted
    ? money(Number(tx.amount_primary), userCurrency)
    : money(displayAmount, tx.currency)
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
  const converted = foreign && !leadsConverted && (
    <div className="flex items-center justify-end gap-0.5 whitespace-nowrap">
      {tx.fx_fallback && <AlertTriangle size={10} className="shrink-0 text-amber-500" />}
      <span className={cn('text-muted-foreground tabular-nums', tx.fx_fallback ? 'text-[11px]' : 'text-xs')}>
        {mask(money(Number(tx.amount_primary), userCurrency))}
      </span>
    </div>
  )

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
      {showExcludedIcon && (
        <ChartNoAxesColumn
          className="h-3 w-3 shrink-0"
          role="img"
          aria-label={t('transactions.excludedFromReports')}
        />
      )}
      {showAssetLinkIcon && tx.asset_links && (
        <Coins className={cn('h-3 w-3 shrink-0 dark:text-emerald-400', selected ? 'text-emerald-700' : 'text-emerald-600')} role="img" aria-label={t('assetIncome.chipHint', { assets: tx.asset_links.map((l) => getAssetLabel({ name: l.asset_name, ticker: l.ticker, type: l.asset_type, isin: l.isin }).primary).join(', ') })} />
      )}
    </>
  )

  return (
    <div
      ref={highlighted ? highlightedRowRef : undefined}
      className={cn(
        'relative border-b border-border px-2.5 py-[11px] transition-colors last:border-0 min-[360px]:px-3.5',
        // Room for the fixed header of the page, when it has one.
        'scroll-mt-[var(--row-scroll-margin,0px)]',
        // Grey text is too faint on the tint, so it moves towards the foreground.
        selected
          ? 'bg-[color-mix(in_srgb,var(--primary)_14%,var(--card))] [&_.text-muted-foreground]:text-[color-mix(in_srgb,var(--muted-foreground)_70%,var(--foreground))]'
          : 'bg-card',
        highlighted && 'securo-highlight-flash',
        // A held finger must not select the text under it.
        selectable && 'pointer-coarse:select-none pointer-coarse:[-webkit-touch-callout:none]',
        active ? 'cursor-pointer' : 'cursor-default',
        active && !selected && 'active:bg-muted/60',
      )}
      {...longPress}
      onClickCapture={(event) => {
        if (!event.currentTarget.contains(event.target as Node)) return
        const held = takeClick(event)
        if (!held && !selecting) return
        // During a selection every tap on the card is the same one, whatever it lands on.
        event.preventDefault()
        event.stopPropagation()
        if (!held) toggle?.(event.shiftKey)
      }}
      onClick={canOpen ? () => onClick(tx, descriptionButton.current ?? undefined) : undefined}
    >
      {/* The whole left corner of the card selects; the icon under it only shows. */}
      {toggle && (
        <button
          type="button"
          aria-pressed={selected}
          aria-label={t('transactions.selectTransaction', { description })}
          onClick={(event) => {
            event.stopPropagation()
            toggle(event.shiftKey)
          }}
          className="absolute inset-y-0 start-0 z-10 w-[50px] cursor-pointer focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-ring min-[360px]:w-[54px]"
        />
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
          {selectable && (
            <span
              className={cn(
                'absolute inset-1 flex items-center justify-center rounded-full bg-primary text-primary-foreground transition-[opacity,scale] duration-150 motion-reduce:transition-none',
                selected ? 'opacity-100' : 'invisible scale-[.85] opacity-0',
              )}
              aria-hidden="true"
            >
              <Check size={14} strokeWidth={3.5} />
            </span>
          )}
          {showUnreadDot && !selected && (
            <span
              className="absolute -start-1 -top-1 size-2.5 rounded-full bg-sky-600 ring-2 ring-card dark:bg-sky-400"
              role="img"
              aria-label={t('transactions.newBadge')}
            />
          )}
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
            groupName={groupName}
            dateLocale={dateLocale ?? locale}
            reimbursement={reimbursement}
          />
          <span
            className={cn(
              'whitespace-nowrap font-bold tabular-nums',
              amountSize(amount),
              'leading-5',
              amountColor,
              tx.is_ignored && 'line-through',
            )}
          >
            {amount}
          </span>
          {net != null && (
            <span className="whitespace-nowrap text-xs text-muted-foreground tabular-nums">
              {t('reimbursements.rowOf', { amount: mask(money(displayAmount, tx.currency)) })}
            </span>
          )}
          {leadsConverted && (
            <span className="whitespace-nowrap text-xs text-muted-foreground tabular-nums">
              {mask(ltrAmount(money(displayAmount, tx.currency)))}
            </span>
          )}
          {/* A conversion that does not lead follows the original amount. */}
          {converted}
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
