import { useCallback } from 'react'
import { useTranslation } from 'react-i18next'
import { useAuth } from '@/contexts/auth-context'
import { auth as authApi } from '@/lib/api'
import { markLanguageChosen } from '@/lib/account-language'
import type { UserPreferences } from '@/types'

/**
 * Switch the language and keep it on the account, so the next browser and
 * the emails use it too. `extra` lands in the same save.
 */
export function useChooseLanguage() {
  const { i18n } = useTranslation()
  const { user, updateUser } = useAuth()

  return useCallback(
    async (language: string, extra: Partial<UserPreferences> = {}) => {
      markLanguageChosen()
      await i18n.changeLanguage(language)
      if (!user) return
      try {
        const updated = await authApi.updateMe({
          preferences: { ...(user.preferences || {}), ...extra, language },
        })
        updateUser(updated)
      } catch {
        // The browser keeps the choice; the account catches up on the next pick.
      }
    },
    [i18n, user, updateUser],
  )
}
