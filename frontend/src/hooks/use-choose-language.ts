import { useCallback } from 'react'
import { useTranslation } from 'react-i18next'
import { toast } from 'sonner'
import { useAuth } from '@/contexts/auth-context'
import { auth as authApi } from '@/lib/api'
import { extractApiError } from '@/lib/api-errors'
import { markLanguageChosen } from '@/lib/account-language'
import type { UserPreferences } from '@/types'

/**
 * Switch the language and keep it on the account, so the next browser and
 * the emails use it too. `extra` lands in the same save.
 */
export function useChooseLanguage() {
  const { i18n, t } = useTranslation()
  const { user, updateUser } = useAuth()

  return useCallback(
    async (language: string, extra: Partial<UserPreferences> = {}) => {
      markLanguageChosen()
      await i18n.changeLanguage(language)
      if (!user) return
      // A save still in flight when this session ends (sign-out, another
      // account signing in) must not put its account back on the screen.
      const session = localStorage.getItem('token')
      const sameSession = () => session !== null && localStorage.getItem('token') === session
      try {
        const updated = await authApi.updateMe({
          preferences: { ...(user.preferences || {}), ...extra, language },
        })
        if (sameSession()) updateUser(updated)
      } catch (error) {
        // The browser keeps the choice; the account catches up on the next pick.
        if (sameSession()) toast.error(extractApiError(error, t('common.error')))
      }
    },
    [i18n, t, user, updateUser],
  )
}
