import type { TFunction } from 'i18next'
import type { Account, BillSettlement } from '@/types'

export function daysUntil(dateStr: string): number {
  const target = new Date(dateStr + 'T00:00:00')
  const today = new Date()
  today.setHours(0, 0, 0, 0)
  return Math.round((target.getTime() - today.getTime()) / (1000 * 60 * 60 * 24))
}

/** Nothing left for the person to do: the bill is paid, or a payment that
 * covers it is waiting for the bank to confirm. */
export function isBillCovered(bill: BillSettlement): boolean {
  return bill.status === 'paid' || (bill.pending_amount > 0 && bill.pending_amount >= bill.remaining_amount)
}

export interface BillNotice {
  text: string
  /** Whether nothing is left to pay, see `isBillCovered`. */
  covered: boolean
  /** Days until the due date, negative once it passed. Null when covered. */
  days: number | null
}

/** What a card says about its bill: paid, payment processing, or when it is
 * due. Without a settlement, only the due date is known. */
export function billNotice(
  t: TFunction,
  bill: BillSettlement | null | undefined,
  fallbackDueDate: string | null,
): BillNotice | null {
  if (bill && isBillCovered(bill)) {
    const text = bill.status === 'paid' ? t('accounts.billPaid') : t('accounts.billProcessing')
    return { text, covered: true, days: null }
  }
  const dueDate = bill?.due_date ?? fallbackDueDate
  if (!dueDate) return null
  const days = daysUntil(dueDate)
  const text =
    days < 0 ? t('accounts.overdue')
    : days === 0 ? t('accounts.dueToday')
    : t('accounts.dueIn', { count: days })
  return { text, covered: false, days }
}

/** The date of the next bill the person has to pay, or null when the only one
 * known is already covered. */
export function dueDateToPay(card: Pick<Account, 'current_bill' | 'next_due_date'>): string | null {
  const bill = card.current_bill
  if (!bill) return card.next_due_date
  if (!isBillCovered(bill)) return bill.due_date
  if (!card.next_due_date) return null
  // A bank moves a due date around weekends, so the same bill can differ by
  // some days from the card's due day.
  const apart = daysUntil(card.next_due_date) - daysUntil(bill.due_date)
  return apart > 15 ? card.next_due_date : null
}
