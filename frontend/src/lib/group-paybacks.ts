import type { Transaction } from '@/types'

/** What group paybacks leave of a transaction to link. A credit they already
 * cover up to its amount cannot take another one: the API refuses past it. */
export function linkableAmount(tx: Transaction): number {
  const settled = (tx.settled_by ?? []).reduce((sum, s) => sum + Number(s.amount), 0)
  // In cents: the subtraction must not leave float noise in what is shown or saved.
  return Math.max(0, Math.round((Number(tx.amount) - settled) * 100) / 100)
}
