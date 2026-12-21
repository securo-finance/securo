import { readAmount } from '@/lib/amount-bounds'
import { toCents } from '@/lib/format'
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

/** The tax a rate of `percent` takes from `amount`, the payout's net
 * (gross = net ÷ (1 − rate)) or its gross, as the backend's `tax_for_rate`. */
export function taxForRate(amount: number, percent: number, basis: AssetIncomeCashBasis): number | null {
  // From whole cents, so float noise never moves a half cent.
  const cents = Math.round(amount * 100)
  return toCents((cents * percent) / (basis === 'net' ? 100 - percent : 100) / 100)
}
