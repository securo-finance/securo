import { readAmount } from '@/lib/amount-bounds'

/**
 * A flat withholding rate typed as a percent, and the tax it takes from a
 * payout. The backend's `tax_for_rate` (`asset_income_service.py`, used by
 * the rule action's `withholding_rate`) works it out the same way, with the
 * same cases in its tests: on a net amount the gross is net ÷ (1 − rate),
 * rounded to the cent, and the tax is the difference; on a gross amount the
 * tax is gross × rate, rounded to the cent. Halves round up.
 *
 * Worked in whole numbers (cents, and the rate in units of its last decimal) so no float
 * rounding moves a cent.
 */

/** Decimals and range of a withholding rate in percent, as a loan's rate
 * (`LOAN_RATE_BOUNDS`) but below 100: the tax never takes the whole payout. */
export const TAX_RATE_BOUNDS = { places: 6, min: 0, max: 99.999999 }

/** A whole rate (100%) in the units it is worked in: six decimals of the
 * percent. */
const ONE = 100_000_000n

const rateUnits = (percent: number): bigint => BigInt(Math.round(percent * 1_000_000))

/** The percent a tax field holds ("15%", "17,5 %"), read in the display
 * locale like any other number; `undefined` when the text is not a percent
 * (an amount), `null` when it does not read or is out of bounds. */
export function parsePercent(value: string, locale: string): number | null | undefined {
  const text = value.trim()
  return text.endsWith('%') ? readAmount(text.slice(0, -1), locale, TAX_RATE_BOUNDS) : undefined
}

/** A percent (15) as the rate the API stores ("0.15"). */
export function percentToRate(percent: number): string {
  return `0.${rateUnits(percent).toString().padStart(8, '0')}`.replace(/\.?0+$/, '')
}

/** The rate the API stores ("0.15") as a percent (15), or null. */
export function rateToPercent(rate: string | null | undefined): number | null {
  return rate && Number.isFinite(Number(rate)) ? Math.round(Number(rate) * 100_000_000) / 1_000_000 : null
}

function divideHalfUp(numerator: bigint, denominator: bigint): bigint {
  return (2n * numerator + denominator) / (2n * denominator)
}

/** The tax a rate of `percent` takes from `amount` (in money units, two decimals), whose
 * `basis` is the net (what arrived after the tax) or the gross. */
export function taxForRate(amount: number, percent: number, basis: 'net' | 'gross'): number {
  const rate = rateUnits(percent)
  const cents = BigInt(Math.round(amount * 100))
  const taxCents =
    basis === 'gross'
      ? divideHalfUp(cents * rate, ONE)
      : divideHalfUp(cents * ONE, ONE - rate) - cents
  return Number(taxCents) / 100
}
