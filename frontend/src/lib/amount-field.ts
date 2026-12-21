import { localeSeparators, parseAmountInput } from '@/lib/format'

/** The largest amount a `Numeric(15, 2)` column stores (ADR 0008). */
export const MAX_STORED_AMOUNT = 9999999999999.99

export type AmountFieldError = 'invalid' | 'negative' | 'tooLarge'

/** What an amount field's text reads as: a value, an error, or neither when
 *  the field is empty. */
export type AmountFieldReading = { value: number | null; error: AmountFieldError | null }

/**
 * How many digits the text writes after the locale's decimal mark, counted on
 * the text itself: once read as a number, "10,2500" is 10.25 and
 * "9999999999999.991" is the largest stored amount, so the value alone cannot
 * tell. A lone group mark the parser takes as the decimal point is only ever
 * followed by one or two digits, so it never needs counting.
 */
function fractionDigits(text: string, locale: string): number {
  const { decimal } = localeSeparators(locale)
  const index = text.lastIndexOf(decimal)
  // Only digits count: the parser drops spaces and direction marks a paste
  // can carry, and refuses any other character before this is asked.
  return index < 0 ? 0 : (text.slice(index + 1).match(/\d/g) ?? []).length
}

/**
 * An amount field's text read under the display `locale`: refused when it
 * does not read as an amount, has more than two decimals, is past what the
 * database stores, or (with `allowNegative: false`) is below zero. Never NaN,
 * so a form can keep Save off on `error` instead of sending one.
 */
export function readAmountField(
  text: string,
  locale: string,
  { allowNegative = true }: { allowNegative?: boolean } = {},
): AmountFieldReading {
  if (text.trim() === '') return { value: null, error: null }
  const value = parseAmountInput(text, locale)
  if (value === null || fractionDigits(text, locale) > 2) return { value: null, error: 'invalid' }
  if (Math.abs(value) > MAX_STORED_AMOUNT) return { value: null, error: 'tooLarge' }
  if (!allowNegative && value < 0) return { value: null, error: 'negative' }
  return { value, error: null }
}
