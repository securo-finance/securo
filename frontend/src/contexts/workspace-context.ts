import { createContext, useContext } from 'react'
import type { ModuleId } from '@/lib/modules'
import type { FinancialMonthTable } from '@/lib/financial-month'
import type { Workspace, WorkspaceRole } from '@/types'

interface WorkspaceContextType {
  current: Workspace | null
  /**
   * The workspace requests go to: the active one, or while the list is still
   * loading, the one this browser used last. Lets a read start before the
   * list arrives, under the key the list then confirms.
   */
  requestWorkspaceId?: string | null
  workspaces: Workspace[]
  isLoading: boolean
  /**
   * True when the workspace list could not be fetched because the server was
   * unreachable, not because the user has none. The modules are unknown, so
   * nothing may be treated as "off" (issue #292).
   */
  loadFailed: boolean
  /** Switch the active workspace. Persists to localStorage and invalidates queries. */
  switchWorkspace: (id: string) => Promise<void>
  /**
   * Re-fetch the list of workspaces the user can access. `background` keeps
   * the shell out of its loading state, and a failure keeps the list it has.
   */
  refresh: (options?: { background?: boolean }) => Promise<void>
  /** Role of the current user inside the active workspace, or null if no active workspace. */
  role: WorkspaceRole | null
  /** True for owner OR manager (the manager has effective owner rights). */
  canManage: boolean
  /** True for owner, manager, OR editor — anyone allowed to mutate financial data. */
  canWrite: boolean
  /**
   * The spans the active workspace's financial month rule produces (ADR 0094).
   * `isLoading` stays true until a workspace's first rule that needs the server
   * has its answer.
   */
  financialMonthTable?: FinancialMonthTable
  /** A rule's spans are on their way, so the table holds no dates to present. */
  financialMonthPending?: boolean
  /** The server rule's spans could not be loaded; `financialMonthTable` holds calendar months. */
  financialMonthFailed?: boolean
  retryFinancialMonth?: () => void
  /** Modules the active workspace shows, as resolved by the server. */
  enabledModules: ModuleId[]
  /**
   * The single question the UI asks about modules. False while the
   * workspace list is still loading, so nothing renders on a guess.
   */
  hasModule: (id: ModuleId) => boolean
}

export const WorkspaceContext = createContext<WorkspaceContextType | null>(null)

const everyModule = () => true

/**
 * `hasModule` for components that also render outside a WorkspaceProvider
 * (the dashboard, the transaction dialog). With no provider there is no
 * module list to go by, so every module counts as on.
 */
export function useHasModule(): (id: ModuleId) => boolean {
  return useContext(WorkspaceContext)?.hasModule ?? everyModule
}

export function useWorkspace() {
  const ctx = useContext(WorkspaceContext)
  if (!ctx) {
    throw new Error('useWorkspace must be used within a WorkspaceProvider')
  }
  return ctx
}
