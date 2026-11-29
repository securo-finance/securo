import { CalendarX } from 'lucide-react'
import { useTranslation } from 'react-i18next'

import { useAuth } from '@/contexts/auth-context'
import { useNotificationText } from '@/hooks/use-notifications'

/**
 * The operator of a managed instance scheduled this account's closing (ADR 0059):
 * until that day everything reads and exports, and nothing can be changed.
 * The day comes from `/api/users/me`, so nothing shows anywhere else.
 */
export function AccountClosingNotice() {
  const { t } = useTranslation()
  const { user } = useAuth()
  const { date } = useNotificationText()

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
