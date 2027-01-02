import { useEffect } from 'react'
import { CalendarX } from 'lucide-react'
import { useTranslation } from 'react-i18next'

import { useAuth } from '@/contexts/auth-context'
import { useNotificationText } from '@/hooks/use-notifications'
import { auth as authApi } from '@/lib/api'

/** Back on the tab, the account is read again at most this often. */
const REFRESH_AFTER_MS = 60_000

/**
 * The operator of a managed instance scheduled this account's closing (ADR 0059):
 * until that day everything reads and exports, and nothing can be changed.
 * The day comes from `/api/users/me`, so nothing shows anywhere else.
 *
 * The operator can set or undo the day while the person's session stays open,
 * so the account is read again when the tab comes back: the notice and the
 * read-only state follow without a reload.
 */
export function AccountClosingNotice() {
  const { t } = useTranslation()
  const { user, updateUser } = useAuth()
  const { date } = useNotificationText()
  const userId = user?.id

  useEffect(() => {
    if (!userId) return
    // A reply that comes back after a sign-out, or after another account
    // signed in, belongs to the old session and is dropped. So is one that
    // a later read overtook: a request can stay pending past the throttle.
    let active = true
    let latest = 0
    let last = Date.now()
    const refresh = () => {
      if (document.visibilityState !== 'visible' || Date.now() - last < REFRESH_AFTER_MS) return
      last = Date.now()
      const request = ++latest
      authApi
        .me()
        .then((me) => {
          if (active && request === latest) updateUser(me)
        })
        .catch(() => {})
    }
    document.addEventListener('visibilitychange', refresh)
    return () => {
      active = false
      document.removeEventListener('visibilitychange', refresh)
    }
  }, [userId, updateUser])

  if (!user?.closing_on) return null
  return (
    <div
      role="status"
      className="mb-5 flex items-start gap-2 rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-sm text-amber-700 dark:text-amber-300"
    >
      <CalendarX size={15} className="mt-0.5 shrink-0" aria-hidden="true" />
      <span>{t('accountClosing.notice', { date: date(user.closing_on) })}</span>
    </div>
  )
}
