import { formatAmountInput, parseAmountInput } from '@/lib/format'

/** The bounds a number field used to enforce with `step`, `min` and `max`. */
export type AmountBounds = {
  /** Decimals the value may keep: 2 for money. */
  places?: number
  min?: number
  /** Excluded lower bound, for a value that must stay above it. */
  above?: number
  max?: number
}

/** A saved number as a field's text, in the display locale's separators. */
export function amountText(
  value: number | string | null | undefined,
  locale: string,
  places = 2,
): string {
  return value == null ? '' : formatAmountInput(Number(value), locale, places)
}

/**
 * The number in a field's text, or null when it is empty or does not read
 * within its bounds (see {@link unreadableAmount}).
 */
export function readAmount(value: string, locale: string, bounds: AmountBounds = {}): number | null {
  if (value.trim() === '') return null
  return unreadableAmount(value, locale, bounds) ? null : parseAmountInput(value, locale)
}

/**
 * Text in a number field that doesn't read as a number in the display locale,
 * has more decimals than the field keeps, or falls outside its bounds. Empty
 * text is not unreadable: whether a value is required is the form's call.
 */
export function unreadableAmount(value: string, locale: string, bounds: AmountBounds = {}): boolean {
  if (value.trim() === '') return false
  const amount = parseAmountInput(value, locale)
  if (amount == null) return true
  const { places = 2, min, above, max } = bounds
  // A number with at most `places` decimals survives rounding to them.
  return Number(amount.toFixed(places)) !== amount
    || (min != null && amount < min)
    || (above != null && amount <= above)
    || (max != null && amount > max)
}
