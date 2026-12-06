import { describe, expect, it } from 'vitest'
import {
  accountLanguageToApply,
  LANGUAGE_CHOSEN_KEY,
  LANGUAGE_FROM_ACCOUNT_KEY,
  markLanguageFromAccount,
} from './account-language'

function storage(items: Record<string, string> = {}): Storage {
  const map = new Map(Object.entries(items))
  return {
    get length() {
      return map.size
    },
    clear: () => map.clear(),
    getItem: (key) => map.get(key) ?? null,
    key: (index) => [...map.keys()][index] ?? null,
    removeItem: (key) => void map.delete(key),
    setItem: (key, value) => void map.set(key, value),
  }
}

describe('accountLanguageToApply', () => {
  it('applies the account language over the English fallback', () => {
    expect(accountLanguageToApply('pt-BR', 'en', storage())).toBe('pt-BR')
    // i18next caches its English fallback too: that is not a choice.
    expect(accountLanguageToApply('pt-BR', 'en', storage({ i18nextLng: 'en' }))).toBe('pt-BR')
    expect(accountLanguageToApply('zh', 'en', storage())).toBe('zh-CN')
    expect(accountLanguageToApply('zh-TW', 'en', storage())).toBe('zh-CN')
    expect(accountLanguageToApply('zh-Hant', 'en', storage())).toBe('zh-CN')
    expect(accountLanguageToApply('zh-HK', 'en', storage())).toBe('zh-HK')
    expect(accountLanguageToApply('zh_HK', 'en', storage())).toBe('zh-HK')
  })

  it('keeps a language picked in this browser', () => {
    const picked = storage({ [LANGUAGE_CHOSEN_KEY]: '1', i18nextLng: 'en' })
    expect(accountLanguageToApply('pt-BR', 'en', picked)).toBeNull()
    // Picked before picks were marked, or opened from a `?lng=` link.
    expect(accountLanguageToApply('en', 'es', storage({ i18nextLng: 'es' }))).toBeNull()
  })

  it('follows the account again when this browser only took it from there', () => {
    const fromAccount = storage({ [LANGUAGE_FROM_ACCOUNT_KEY]: 'pt-BR', i18nextLng: 'pt-BR' })
    expect(accountLanguageToApply('es', 'pt-BR', fromAccount)).toBe('es')
  })

  it('keeps a `?lng=` link opened after the account set the language', () => {
    // The account set pt-BR here; a later `?lng=es` link cached es.
    const linked = storage({ [LANGUAGE_FROM_ACCOUNT_KEY]: 'pt-BR', i18nextLng: 'es' })
    expect(accountLanguageToApply('pt-BR', 'es', linked)).toBeNull()
    // English from a link counts too once the account set something else.
    const english = storage({ [LANGUAGE_FROM_ACCOUNT_KEY]: 'pt-BR', i18nextLng: 'en' })
    expect(accountLanguageToApply('pt-BR', 'en', english)).toBeNull()
  })

  it('remembers which language came from the account', () => {
    const store = storage()
    markLanguageFromAccount('pt-BR', store)
    expect(store.getItem(LANGUAGE_FROM_ACCOUNT_KEY)).toBe('pt-BR')
  })

  it('does nothing without a language, or when it is already the current one', () => {
    expect(accountLanguageToApply(undefined, 'en', storage())).toBeNull()
    expect(accountLanguageToApply('', 'en', storage())).toBeNull()
    expect(accountLanguageToApply(5, 'en', storage())).toBeNull()
    expect(accountLanguageToApply('pt-BR', 'pt-BR', storage())).toBeNull()
  })
})
