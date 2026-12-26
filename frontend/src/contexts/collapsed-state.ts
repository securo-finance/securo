import { useCallback, useState, type Dispatch, type SetStateAction } from 'react'

import { useAuth } from '@/contexts/auth-context'
import { useWorkspace } from '@/contexts/workspace-context'

const MAX_AGE_MS = 60 * 60 * 1000

type CollapsibleSection = 'wallets' | 'categoryGroups'
type CollapsedState = [
  collapsedIds: Set<string>,
  setCollapsedIds: Dispatch<SetStateAction<Set<string>>>,
]

interface SavedCollapsedState {
  ids: string[]
  updatedAt: number
}

function readCollapsed(key: string | null): Set<string> {
  if (!key) return new Set()
  try {
    const saved: SavedCollapsedState | null = JSON.parse(localStorage.getItem(key) ?? 'null')
    const now = Date.now()
    if (
      saved &&
      typeof saved.updatedAt === 'number' &&
      Array.isArray(saved.ids) &&
      saved.ids.every((id) => typeof id === 'string') &&
      saved.updatedAt <= now &&
      now - saved.updatedAt < MAX_AGE_MS
    ) {
      return new Set(saved.ids)
    }
  } catch {
    // Invalid or unavailable browser storage: start expanded.
  }
  return new Set()
}

/**
 * Restore collapsed sections for one hour after the last change.
 * Expiry is checked on mount/scope changes so an open page never jumps unexpectedly.
 */
export function useCollapsedState(section: CollapsibleSection): CollapsedState {
  const { user } = useAuth()
  const { current } = useWorkspace()
  const key =
    user?.id && current?.id ? `securo.collapsed.${section}.${user.id}.${current.id}` : null
  const [state, setState] = useState(() => ({ key, ids: readCollapsed(key) }))
  // Reload on every scope transition, including returning to a previous workspace.
  if (state.key !== key) {
    setState({ key, ids: readCollapsed(key) })
  }

  const setCollapsed = useCallback<CollapsedState[1]>(
    (update) => {
      setState((previous) => {
        const ids = previous.key === key ? previous.ids : readCollapsed(key)
        const next = typeof update === 'function' ? update(ids) : update
        if (key) {
          try {
            const saved: SavedCollapsedState = { ids: [...next], updatedAt: Date.now() }
            localStorage.setItem(key, JSON.stringify(saved))
          } catch {
            // Keep the controls usable when storage is disabled or full.
          }
        }
        return { key, ids: next }
      })
    },
    [key],
  )

  return [state.ids, setCollapsed]
}
