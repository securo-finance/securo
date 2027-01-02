import { getAccountName } from '@/lib/account-utils'
import { formatCurrency } from '@/lib/format'
import { cn } from '@/lib/utils'
import type { Account, Transaction } from '@/types'

// What the two phone transaction cards, the common one and the transfer's, share.

/** The description without the "2/5" the installment tag already shows. */
export function withoutInstallmentSuffix(description: string, tx: Transaction): string {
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
export function cardAccountName(account: Account, tx: Transaction): { name: string; digits: string | null } {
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

/** Smaller type for a longer amount, which never wraps nor is cut. */
export function amountSize(amount: string): string {
  // The bidi isolates take no width.
  const length = amount.replace(/[\u2066-\u2069]/g, '').length
  if (length <= 13) return 'text-[15px]'
  if (length === 14) return 'text-[13px]'
  return length <= 16 ? 'text-xs' : 'text-[11px]'
}

/**
 * The figure a card leads with. Money in another currency leads with the one
 * the server converted it to, unless that is a fallback stamp, which is no
 * conversion and goes under. The converted figure is of the whole row, so a row
 * that shows a share or a net has none.
 */
export function leadingAmount(
  tx: Transaction,
  { userCurrency, locale, accountCurrency, hasNet = false }: {
    userCurrency: string
    locale: string
    /** Set on an account's own page, where the account's currency leads, as in its balance. */
    accountCurrency?: string
    hasNet?: boolean
  },
) {
  const displayAmount = tx.is_shared && tx.viewer_share != null
    ? Number(tx.viewer_share)
    : Number(tx.amount)
  const foreign =
    tx.amount_primary != null && tx.currency !== userCurrency &&
    !hasNet && !(tx.is_shared && tx.viewer_share != null)
  const leadsConverted = foreign && !tx.fx_fallback && tx.currency !== accountCurrency
  const lead = leadsConverted
    ? formatCurrency(Math.abs(Number(tx.amount_primary)), userCurrency, locale)
    : formatCurrency(Math.abs(displayAmount), tx.currency, locale)
  return { displayAmount, foreign, leadsConverted, lead }
}

/** The surface of a card in a day's block: its line, tint and touch manners. */
export function cardSurfaceClassName({ selected, highlighted, selectable }: {
  selected: boolean
  highlighted: boolean
  selectable: boolean
}): string {
  return cn(
    'relative border-b border-border transition-colors last:border-0',
    // Room for the fixed header of the page, when it has one.
    'scroll-mt-[var(--row-scroll-margin,0px)]',
    // Grey text is too faint on the tint, so it moves towards the foreground.
    selected
      ? 'bg-[color-mix(in_srgb,var(--primary)_14%,var(--card))] [&_.text-muted-foreground]:text-[color-mix(in_srgb,var(--muted-foreground)_70%,var(--foreground))]'
      : 'bg-card',
    highlighted && 'securo-highlight-flash',
    // A held finger must not select the text under it.
    selectable && 'pointer-coarse:select-none pointer-coarse:[-webkit-touch-callout:none]',
  )
}
