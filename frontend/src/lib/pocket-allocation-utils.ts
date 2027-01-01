import { readTypedAmountParts } from '@/lib/format'
import type { GoalAllocationInput } from '@/types'

/** True when a number has at most two decimal places (the API's cent precision). */
export function isWholeCents(amount: number): boolean {
  return Number.isFinite(amount) && Math.round(amount * 100) / 100 === amount
}

export type PocketAllocationReading =
  | { kind: 'empty' }
  | { kind: 'valid'; amount: number }
  | { kind: 'invalid_precision' }
  | { kind: 'invalid_number' }

/** Parse a typed pocket allocation in the display locale and enforce cent precision.
 *  When `guessed` is true (number-format setting failed or has not settled),
 *  ambiguous values such as "1.000" or "1,000" are rejected. */
export function readPocketAllocationInput(
  raw: string,
  locale: string,
  guessed = false,
): PocketAllocationReading {
  if (raw.trim() === '') return { kind: 'empty' }
  const parts = readTypedAmountParts(raw, locale, guessed)
  if (!parts) {
    return { kind: 'invalid_number' }
  }
  const parsed = Number(`${parts.integerPart || '0'}.${parts.fractionPart || '0'}`)
  if (!Number.isFinite(parsed) || (parts.sign < 0 && parsed !== 0)) {
    return { kind: 'invalid_number' }
  }
  const significantFraction = parts.fractionPart.replace(/0+$/, '')
  if (significantFraction.length > 2 || !isWholeCents(parsed)) {
    return { kind: 'invalid_precision' }
  }
  if (parsed === 0) return { kind: 'empty' }
  return { kind: 'valid', amount: parsed }
}

const toCents = (amount: number) => Math.round(amount * 100)
// `+ 0` turns -0 into 0, so an exactly reserved account never shows "-0.00".
const fromCents = (cents: number) => cents / 100 + 0

export function pocketAllocationsAreValid(
  allocations: GoalAllocationInput[],
  transactionAmount: number,
): boolean {
  if (allocations.length === 0) return true
  if (!Number.isFinite(transactionAmount) || transactionAmount <= 0) return false
  if (!allocations.every(item => item.amount > 0 && isWholeCents(item.amount))) return false
  const totalCents = allocations.reduce((sum, item) => sum + toCents(item.amount), 0)
  return totalCents <= toCents(Math.abs(transactionAmount))
}

/** Pocket amounts added up in whole cents, free of float drift. */
export function sumPocketAmounts(amounts: number[]): number {
  return fromCents(amounts.reduce((sum, amount) => sum + toCents(amount), 0))
}

/** What an account has left once its pockets are reserved, in whole cents. */
export function pocketAvailable(balance: number, reserved: number): number {
  return fromCents(toCents(balance) - toCents(reserved))
}

/** An amount rounded to the cents the API accepts. */
export function roundToCents(amount: number): number {
  return fromCents(toCents(amount))
}

/**
 * The most a withdrawal may take from a pocket: what the pocket holds plus
 * what this transaction already takes from it, never more than the
 * transaction itself. `persisted` is the saved, signed assignment (negative
 * for a withdrawal), which the pocket's current amount already includes.
 */
export function withdrawalCap(current: number, persisted: number, transactionAmount: number): number {
  const available = toCents(current) - toCents(persisted)
  return fromCents(Math.max(0, Math.min(available, toCents(Math.abs(transactionAmount)))))
}
