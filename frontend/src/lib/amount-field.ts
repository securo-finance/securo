import { parseAmountInput, toCents } from '@/lib/format'

/** The largest amount a `Numeric(15, 2)` column stores (ADR 0008). */
export const MAX_STORED_AMOUNT = 9999999999999.99

export type AmountFieldError = 'invalid' | 'negative' | 'tooLarge'

/** What an amount field's text reads as: a value, an error, or neither when
 *  the field is empty. */
export type AmountFieldReading = { value: number | null; error: AmountFieldError | null }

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
  if (value === null) return { value: null, error: 'invalid' }
  if (Math.abs(value) > MAX_STORED_AMOUNT) return { value: null, error: 'tooLarge' }
  if (toCents(value) !== value) return { value: null, error: 'invalid' }
  if (!allowNegative && value < 0) return { value: null, error: 'negative' }
  return { value, error: null }
}
