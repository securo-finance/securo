import { useCallback, useMemo, useState } from 'react'
import { readTypedAmount } from '@/lib/format'
import {
  useDisplayLocale,
  useDisplayLocaleFailed,
  useDisplayLocaleSettled,
} from '@/hooks/use-display-locale'

/** The notation one form writes and reads its amounts in. */
export type AmountNotation = {
  /** The locale stored amounts are seeded in. */
  locale: string
  /** True when that locale is only a guess (the setting failed or had not
   *  loaded when the form opened). */
  guessed: boolean
  /** Reads an amount typed in that notation; null when it can't be read. */
  read: (value: string) => number | null
}

/**
 * Read amounts typed in the workspace number format: "12,50" in pt-BR is
 * twelve and a half, not zero. While the setting is loading or after it
 * failed the locale is only a guess, so "1.234" and "1,234", which the two
 * formats read 1000 times apart, are refused rather than read either way.
 *
 * The notation is taken when the form mounts and kept until it unmounts, so
 * text is always read under the notation it was written in: a stored
 * "0.125" seeded before the setting landed is not read as 125 once it does,
 * and a format changed from another tab doesn't re-read what was typed.
 */
export function useAmountNotation(): AmountNotation {
  const locale = useDisplayLocale()
  const settled = useDisplayLocaleSettled()
  const failed = useDisplayLocaleFailed()
  const [held] = useState(() => ({ locale, guessed: failed || !settled }))
  const read = useCallback((value: string) => readTypedAmount(value, held.locale, held.guessed), [held])
  return useMemo(() => ({ ...held, read }), [held, read])
}
