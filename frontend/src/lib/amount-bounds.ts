import { formatAmountInput, localeSeparators, parseAmountInput } from '@/lib/format'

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
 * A field's text written again when the display locale changes under it, so
 * it keeps the number it meant: "1,000" typed under en-US becomes "1000" for
 * de-DE instead of reading as 1. Text that does not read with `places`
 * decimals in the old locale gets the new locale's separators in place of the
 * old ones, so it stays as wrong as it was: "1.234" under en-US becomes
 * "1,234" for de-DE, still three decimals, instead of reading as 1234.
 * Swapping marks does not carry a misplaced group across locales that group
 * differently ("123,456" under en-IN would read as 123456 under de-DE once
 * written "123.456"), so then the text stays as typed when that is still
 * unreadable in the new locale.
 */
export function relocaleAmount(value: string, from: string, to: string, places = 2): string {
  if (from === to || value.trim() === '') return value
  if (!unreadableAmount(value, from, { places })) {
    return formatAmountInput(parseAmountInput(value, from) as number, to, places)
  }
  const old = localeSeparators(from)
  const next = localeSeparators(to)
  const swapped = [...value]
    .map((ch) => (ch === old.decimal ? next.decimal : ch === old.group ? next.group : ch))
    .join('')
  return unreadableAmount(swapped, to, { places }) || !unreadableAmount(value, to, { places })
    ? swapped
    : value
}

/**
 * {@link relocaleAmount}, also saying whether the text lost its meaning: it
 * did not read in the old locale, yet it reads once the new one takes it.
 * fr-FR groups with U+202F, so "1 2" typed with a plain space is misplaced
 * there, while en-US and de-DE drop the space and read 12. No rewrite keeps
 * that text unreadable, so the form must hold it as refused (`stale`) until
 * the user edits it.
 */
export function relocaleDraft(
  value: string,
  from: string,
  to: string,
  places = 2,
): { text: string; stale: boolean } {
  const text = relocaleAmount(value, from, to, places)
  const stale = value.trim() !== ''
    && unreadableAmount(value, from, { places })
    && !unreadableAmount(text, to, { places })
  return { text, stale }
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
