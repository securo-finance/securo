import { formatAmountInput, parseAmountInput, toCents } from '@/lib/format'
import type { DeductionKind, InstallmentInput, Invoice } from '@/types'

/** Reads an amount typed in a form's notation; null when it can't be read. */
type Read = (value: string) => number | null

/** Plain decimals, as the API writes them. */
const readPlain: Read = (value) => parseAmountInput(value, 'en-US')

/**
 * Pure helpers for installments and deductions. The server owns every
 * rule (the schedule adds up, money covers it first-to-last); these
 * only shape what the forms send and how the screen reads it.
 */

/** `YYYY-MM-DD` plus N calendar months, day clamped to the target month. */
export function addMonths(iso: string, months: number): string {
  const [y, m, d] = iso.split('-').map(Number)
  if (!y || !m || !d) return iso
  const index = m - 1 + months
  const year = y + Math.floor(index / 12)
  const month = (((index % 12) + 12) % 12) + 1
  const lastDay = new Date(year, month, 0).getDate()
  const day = Math.min(d, lastDay)
  return `${year}-${String(month).padStart(2, '0')}-${String(day).padStart(2, '0')}`
}

/** A schedule of `count` equal installments a month apart from `first`.
 *  Cents that do not divide land on the last one, so the sum is exact.
 *  The amounts are written in `locale`, the notation the form reads them
 *  back in: "1500,00" in pt-BR, where "1500.00" reads as 150000. */
export function splitEvenly(total: number, count: number, first: string, locale = 'en-US'): InstallmentInput[] {
  const n = Math.max(2, Math.floor(count))
  const cents = Math.round(total * 100)
  const base = Math.floor(cents / n)
  const rows: InstallmentInput[] = []
  for (let i = 0; i < n; i += 1) {
    const amount = i === n - 1 ? cents - base * (n - 1) : base
    rows.push({ due_date: addMonths(first, i), amount: formatAmountInput(amount / 100, locale, 2, 2), label: null })
  }
  return rows
}

/** One installment's amount to the cent, as the server stores it; null
 *  while it can't be read. */
function installmentCents(row: InstallmentInput, read: Read): number | null {
  const typed = read(row.amount)
  return typed === null ? null : toCents(typed)
}

/** What the schedule adds up to, an amount still half-typed counting for
 *  nothing. Rounded per row like the payload, so the check and what is
 *  sent agree. */
export function installmentsTotal(rows: InstallmentInput[], read: Read = readPlain): number {
  const cents = rows.reduce((sum, row) => sum + Math.round((installmentCents(row, read) ?? 0) * 100), 0)
  return cents / 100
}

/** What keeps an installment's amount from being sent: text that can't be
 *  read, or nothing left of it to the cent. Null when it is fine. */
export function installmentAmountProblem(row: InstallmentInput, read: Read): 'unreadable' | 'not_positive' | null {
  const cents = installmentCents(row, read)
  if (cents === null) return 'unreadable'
  return cents > 0 ? null : 'not_positive'
}

/** The schedule as the API reads it: each amount ("12,50" in pt-BR) as a
 *  plain decimal. Null while any row has no date or an amount the API would
 *  refuse with a 422, so the form waits for it to be fixed: the editor says
 *  what is wrong in the row itself. */
export function installmentsPayload(rows: InstallmentInput[], read: Read): InstallmentInput[] | null {
  const out: InstallmentInput[] = []
  for (const row of rows) {
    const cents = installmentCents(row, read)
    if (cents === null || cents <= 0 || !row.due_date) return null
    out.push({ ...row, amount: cents.toFixed(2) })
  }
  return out
}

export const DEDUCTION_KINDS: DeductionKind[] = ['withholding_tax', 'gateway_fee', 'fx_difference', 'other']

/** What the "Due" figure should say: the next unpaid date while money is
 *  owed, the last one otherwise. */
export function displayDue(invoice: Pick<Invoice, 'due_date' | 'next_due_date'>): string {
  return invoice.next_due_date ?? invoice.due_date
}
