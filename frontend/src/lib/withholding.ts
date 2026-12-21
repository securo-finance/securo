import { readAmount } from '@/lib/amount-bounds'
import { MAX_STORED_AMOUNT } from '@/lib/amount-field'
import type { AssetIncomeCashBasis } from '@/types'

/** Decimals and range of a withholding rate, in percent like a loan's rate
 * but below 100: the tax never takes the whole payout. */
export const TAX_RATE_BOUNDS = { places: 6, min: 0, max: 99.999999 }

/** The percent a tax field holds ("15%", "17,5 %"), read in the display
 * locale like any other number; `undefined` when the text is not a percent
 * (an amount), `null` when it does not read or is out of bounds. */
export function parsePercent(value: string, locale: string): number | null | undefined {
  const text = value.trim()
  return text.endsWith('%') ? readAmount(text.slice(0, -1), locale, TAX_RATE_BOUNDS) : undefined
}

/** Units of a whole rate: six decimals of its percent (`TAX_RATE_BOUNDS`). */
const WHOLE_RATE = 100_000_000n

/** The tax a rate of `percent` takes from `amount`, the payout's net
 * (gross = net ÷ (1 − rate)) or its gross. Exact, in whole cents and rate
 * units, rounded half up like the backend's `tax_for_rate`: the dialog saves
 * this figure, and a rule must record the same one for the same credit. Null
 * past what a payout can hold. */
export function taxForRate(amount: number, percent: number, basis: AssetIncomeCashBasis): number | null {
  if (amount > MAX_STORED_AMOUNT) return null
  const cents = BigInt(Math.round(amount * 100))
  const rate = BigInt(Math.round(percent * 1_000_000))
  const base = basis === 'net' ? WHOLE_RATE - rate : WHOLE_RATE
  return Number((2n * cents * rate + base) / (2n * base)) / 100
}
