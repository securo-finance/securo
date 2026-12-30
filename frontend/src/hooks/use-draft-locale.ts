import { useState } from 'react'

/**
 * The locale an open dialog writes and reads its number drafts in: the
 * display locale when the number format first settles while the dialog is
 * open, then fixed until it closes. Text typed under a format that failed to
 * load is not read again under the one that arrives later ("1.000" typed as
 * one under en-US must not become a thousand under pt-BR). `onFix` runs once
 * per opening, when the locale is fixed, before any field can take input:
 * the place to write prefilled numbers in that locale.
 */
export function useDraftLocale(
  open: boolean,
  locale: string,
  settled: boolean,
  onFix?: (locale: string) => void,
): string {
  const [draftLocale, setDraftLocale] = useState<string | null>(null)
  if (!open && draftLocale != null) setDraftLocale(null)
  if (open && settled && draftLocale == null) {
    setDraftLocale(locale)
    onFix?.(locale)
  }
  return (open && draftLocale) || locale
}
