import { useAuth } from '@/contexts/auth-context'
import { useFeatureFlags } from '@/hooks/use-feature-flags'

/**
 * The link to the operator's page where the holder of an account on a hosted
 * instance manages their subscription (#2093), with their email as `?email=`
 * so the page can skip asking for it. Null on a self-hosted instance, when the
 * operator set no page, and for people only invited to a workspace.
 */
export function useAccountManagementHref(): string | null {
  const { managedInstance, accountManagementUrl } = useFeatureFlags()
  const { user } = useAuth()
  if (!managedInstance || !accountManagementUrl || !user?.is_account_holder) return null
  let url: URL
  try {
    url = new URL(accountManagementUrl, window.location.origin)
  } catch {
    // A mistyped setting costs the link, not the rest of the menu.
    return null
  }
  url.searchParams.set('email', user.email)
  return url.toString()
}
