import { Navigate } from 'react-router-dom'
import { useFeatureFlags } from '@/hooks/use-feature-flags'

/** Wraps every /agents/* page so navigating directly to the URL when
 *  AGENTS_ENABLED is false on the server kicks the user back to home
 *  instead of rendering a broken management page that would 404 on
 *  every API call. Mirrors AdminRoute's pattern.
 *
 *  On a managed instance there is no builder: the workspace has one
 *  assistant, so these pages send to home and open the chat (ADR 0064). */
export function AgentsRoute({ children }: { children: React.ReactNode }) {
  const { agentsEnabled, managedInstance, isLoading } = useFeatureFlags()
  if (isLoading) {
    return (
      <div className="flex items-center justify-center min-h-screen">
        <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-primary" />
      </div>
    )
  }
  if (!agentsEnabled) return <Navigate to="/" replace />
  if (managedInstance) return <Navigate to="/" replace state={{ openAssistant: true }} />
  return <>{children}</>
}
