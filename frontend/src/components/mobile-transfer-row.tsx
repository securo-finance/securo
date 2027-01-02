import { useRef } from 'react'
import { ArrowDown, ArrowLeftRight, Landmark, Paperclip } from 'lucide-react'
import { useTranslation } from 'react-i18next'
import { CardAmount, CardSelectButton, ExcludedFromReportsIcon, OtherCurrencyAmount, SelectedCheck, UnreadDot } from '@/components/mobile-card-parts'
import { MobileTransactionTags } from '@/components/mobile-transaction-tags'
import { ReportingDateBadge } from '@/components/reporting-date-badge'
import { useCardSelection } from '@/hooks/use-card-selection'
import { usePrivacyMode } from '@/hooks/use-privacy-mode'
import { useEffectiveTimezone } from '@/hooks/use-timezone'
import { getAccountTypeConfig } from '@/lib/account-type-config'
import { shortDay, todayInTimezone } from '@/lib/date-utils'
import { ltrAmount } from '@/lib/format'
import { resolveSupportedLang } from '@/lib/i18n'
import { cardAccountName, cardSurfaceClassName, leadingAmount, withoutInstallmentSuffix } from '@/lib/mobile-transaction-card'
import { listDate } from '@/lib/list-date'
import { cn } from '@/lib/utils'
import type { Account, Transaction } from '@/types'

interface SideProps {
  tx: Transaction
  /** The other leg, which names this one's account while the list of accounts is not in. */
  other: Transaction
  account: Account | undefined
  groupName: string | undefined
  /** Set on the incoming side: the day the money arrived, when not the day the card sits on. */
  arrivedOn: string | null
  incoming: boolean
  selected: boolean
  selectable: boolean
  selecting: boolean
  canWrite: boolean
  locale: string
  dateLocale: string
  userCurrency: string
  showUnread: boolean
  onClick: (tx: Transaction, returnFocusTo?: HTMLButtonElement) => void
}

function TransferSide({
  tx,
  other,
  account,
  groupName,
  arrivedOn,
  incoming,
  selected,
  selectable,
  selecting,
  canWrite,
  locale,
  dateLocale,
  userCurrency,
  showUnread,
  onClick,
}: SideProps) {
  const { mask } = usePrivacyMode()
  const { t } = useTranslation()
  const textButton = useRef<HTMLButtonElement>(null)

  const canOpen = canWrite && !tx.virtual && !tx.is_shared && tx.source !== 'opening_balance'
  const pressable = selecting ? selectable : canOpen

  const { displayAmount, foreign, leadsConverted, lead } = leadingAmount(tx, { userCurrency, locale })
  const amount = mask(ltrAmount(`${tx.type === 'credit' ? '+' : '\u2212'}${lead}`))

  const accountName = account
    ? cardAccountName(account, tx)
    : { name: other.transfer_counterpart?.account_name ?? '', digits: tx.card_masked_number || null }
  const accountType = account && getAccountTypeConfig(account.type)
  const AccountTypeIcon = !accountType
    ? ArrowLeftRight
    // As on the common card, a checking account is the columned bank.
    : account.type === 'checking' ? Landmark : accountType.icon

  const text = (
    <>
      {/* The arrow says which side sends to those who see it; this, to the others. */}
      <span className="sr-only">
        {t(incoming ? 'transactions.transferToAccount' : 'transactions.transferFromAccount')}{': '}
      </span>
      {(accountName.name || accountName.digits) && (
        // Unlike on the common card, the account is the title here, so a long
        // one wraps instead of being cut.
        <span className="break-words text-sm font-semibold leading-[19px] text-foreground">
          {accountName.name && <span dir="auto">{accountName.name}</span>}
          {accountName.digits && (
            <>
              {' '}
              <bdi dir="ltr" className="whitespace-nowrap font-medium tabular-nums text-muted-foreground">{`••${accountName.digits}`}</bdi>
            </>
          )}
        </span>
      )}
      <span className="flex min-w-0 items-center gap-1 text-xs leading-[17px] text-muted-foreground">
        <span className="truncate" dir="auto">{withoutInstallmentSuffix(tx.description, tx)}</span>
        {(tx.attachment_count ?? 0) > 0 && <Paperclip className="size-3 shrink-0" />}
        <ExcludedFromReportsIcon tx={tx} />
      </span>
      {arrivedOn && (
        <span className="text-xs leading-[17px] text-muted-foreground">
          {t('transactions.arrivedOn', { date: arrivedOn })}
        </span>
      )}
      <ReportingDateBadge tx={tx} locale={dateLocale} />
    </>
  )
  const textClassName = 'flex w-full min-w-0 flex-col gap-px text-start'

  return (
    <div
      className={cn(
        'flex gap-2 px-2.5 min-[360px]:gap-[11px] min-[360px]:px-3.5',
        // Each icon stays by the arrow, whatever the height of its side. The
        // padding towards the other side also holds half of the arrow's strip.
        incoming ? 'items-start pt-4 pb-3' : 'items-end pt-3 pb-4',
        pressable ? 'cursor-pointer' : 'cursor-default',
        pressable && !selected && 'active:bg-muted/60',
      )}
      onClick={canOpen ? () => onClick(tx, textButton.current ?? undefined) : undefined}
    >
      <div className="relative shrink-0">
        <div
          className={cn(
            'flex size-8 items-center justify-center rounded-[10px] transition-[opacity,visibility] duration-150 motion-reduce:transition-none',
            accountType ? accountType.bg : 'bg-muted',
            selected && 'invisible opacity-0',
          )}
        >
          <AccountTypeIcon
            className={cn('size-[17px]', accountType ? accountType.color : 'text-muted-foreground')}
            role={accountType ? 'img' : undefined}
            aria-label={accountType ? t(accountType.label) : undefined}
          />
        </div>
        {selectable && <SelectedCheck selected={selected} />}
        {showUnread && tx.is_read === false && !tx.is_shared && !selected && <UnreadDot />}
      </div>
      <div className="min-w-0 flex-1 self-center">
        {pressable ? (
          <button
            ref={textButton}
            type="button"
            // During a selection the text toggles, like the rest of the card.
            aria-pressed={selecting ? selected : undefined}
            className={cn(textClassName, 'rounded-sm focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ring')}
          >
            {text}
          </button>
        ) : (
          <div className={textClassName}>{text}</div>
        )}
      </div>
      <div className="flex shrink-0 flex-col items-end self-center text-end min-[360px]:min-w-[6.75rem]">
        <MobileTransactionTags tx={tx} groupName={groupName} dateLocale={dateLocale} reimbursement={null} />
        <CardAmount
          amount={amount}
          // Money moved between one's own accounts is neither income nor expense.
          className={cn(
            tx.is_ignored || tx.virtual ? 'text-muted-foreground' : 'text-foreground/80',
            tx.is_ignored && 'line-through',
          )}
        />
        <OtherCurrencyAmount
          tx={tx}
          foreign={foreign}
          leadsConverted={leadsConverted}
          displayAmount={displayAmount}
          userCurrency={userCurrency}
          locale={locale}
        />
      </div>
    </div>
  )
}

interface MobileTransferRowProps {
  /** The outgoing leg, as the collapsed list sends it. */
  tx: Transaction
  /** The incoming leg. */
  leg: Transaction
  account: Account | undefined
  legAccount: Account | undefined
  /** Names the group each leg is split with. */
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
  /** Selects the pair, by the outgoing leg's id. */
  onSelect: (id: string, shiftKey: boolean) => void
  /** Opens one of the legs. */
  onClick: (tx: Transaction, returnFocusTo?: HTMLButtonElement) => void
  /** As on the common card: only where opening a row clears the marker. */
  showUnread?: boolean
}

/** A linked transfer on a phone: one card, the account the money left over the one that got it. */
export function MobileTransferRow({
  tx,
  leg,
  account,
  legAccount,
  groupNameById,
  selected,
  selectable,
  selecting = false,
  canWrite,
  highlighted,
  highlightedRowRef,
  locale,
  dateLocale = locale,
  userCurrency,
  onSelect,
  onClick,
  showUnread = false,
}: MobileTransferRowProps) {
  const { t, i18n } = useTranslation()
  const today = todayInTimezone(useEffectiveTimezone())
  const { toggle, cardProps } = useCardSelection({
    selectable,
    selected,
    selecting,
    onToggle: (shiftKey) => onSelect(tx.id, shiftKey),
  })
  const arrivedOn = leg.date === listDate(tx)
    ? null
    : shortDay(leg.date, today, dateLocale, resolveSupportedLang(i18n.resolvedLanguage ?? i18n.language))
  const groupNameOf = (side: Transaction) => side.group_id ? groupNameById.get(side.group_id) : undefined
  const shared = { selected, selectable, selecting, canWrite, locale, dateLocale, userCurrency, showUnread, onClick }

  return (
    <div
      ref={highlighted ? highlightedRowRef : undefined}
      role="group"
      aria-label={t('transactions.transferTitle')}
      className={cardSurfaceClassName({ selected, highlighted, selectable })}
      {...cardProps}
    >
      {toggle && (
        <CardSelectButton
          selected={selected}
          label={t('transactions.selectTransaction', { description: tx.description })}
          onToggle={toggle}
        />
      )}
      <TransferSide {...shared} tx={tx} other={leg} account={account} groupName={groupNameOf(tx)} arrivedOn={null} incoming={false} />
      {/* Laid over the two sides, which meet under it and take its taps. */}
      <div className="pointer-events-none relative -my-[9px] flex h-[18px] items-center gap-2 px-2.5 min-[360px]:gap-[11px] min-[360px]:px-3.5" aria-hidden="true">
        <span className="flex w-8 shrink-0 justify-center">
          <ArrowDown className="size-[18px] text-blue-600 dark:text-blue-400" />
        </span>
        {/* The border's tone is lost on the tint of a selected card. */}
        <span className={cn('h-px flex-1', selected ? 'bg-primary/35' : 'bg-border')} />
      </div>
      <TransferSide {...shared} tx={leg} other={tx} account={legAccount} groupName={groupNameOf(leg)} arrivedOn={arrivedOn} incoming />
    </div>
  )
}
