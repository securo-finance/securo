import { resolveSupportedLang, type SupportedLang } from '@/lib/i18n'

/** Set when the person picks a language in this browser. */
export const LANGUAGE_CHOSEN_KEY = 'language_chosen'
/** Set when this browser took its language from the account. */
export const LANGUAGE_FROM_ACCOUNT_KEY = 'language_from_account'
/** Where i18next keeps the language it last used (its detector's cache). */
const I18N_CACHE_KEY = 'i18nextLng'

export function markLanguageChosen(storage: Storage = localStorage) {
  storage.setItem(LANGUAGE_CHOSEN_KEY, '1')
}

export function markLanguageFromAccount(storage: Storage = localStorage) {
  storage.setItem(LANGUAGE_FROM_ACCOUNT_KEY, '1')
}

/**
 * The account's language to switch to after sign-in, or null to keep the
 * current one.
 *
 * A language picked in this browser wins. i18next caches whatever it ends up
 * on, the English fallback included, so a cached English says nothing; any
 * other cached language not taken from the account was picked here before
 * picks were marked, or came from a `?lng=` link, and wins too.
 */
export function accountLanguageToApply(
  accountLanguage: unknown,
  currentLanguage: string | undefined,
  storage: Storage = localStorage,
): SupportedLang | null {
  if (typeof accountLanguage !== 'string' || !accountLanguage) return null
  if (storage.getItem(LANGUAGE_CHOSEN_KEY)) return null
  const cached = storage.getItem(I18N_CACHE_KEY)
  const fromAccount = storage.getItem(LANGUAGE_FROM_ACCOUNT_KEY)
  if (!fromAccount && cached && resolveSupportedLang(cached) !== 'en') return null
  const target = resolveSupportedLang(accountLanguage)
  return target === resolveSupportedLang(currentLanguage) ? null : target
}
