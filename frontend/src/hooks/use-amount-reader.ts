import { useCallback } from 'react'
import { readTypedAmount } from '@/lib/format'
import {
  useDisplayLocale,
  useDisplayLocaleFailed,
  useDisplayLocaleSettled,
} from '@/hooks/use-display-locale'

/**
 * Read an amount typed in the workspace number format: "12,50" in pt-BR is
 * twelve and a half, not zero. While the setting is loading or after it
 * failed the locale is only a guess, so "1.234" and "1,234", which the two
 * formats read 1000 times apart, are refused rather than read either way.
 */
export function useAmountReader(): (value: string) => number | null {
  const locale = useDisplayLocale()
  const settled = useDisplayLocaleSettled()
  const failed = useDisplayLocaleFailed()
  const guessed = failed || !settled
  return useCallback((value: string) => readTypedAmount(value, locale, guessed), [locale, guessed])
}
