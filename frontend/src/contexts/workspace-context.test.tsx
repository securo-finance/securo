import type { ReactNode } from 'react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { act, renderHook, waitFor } from '@testing-library/react'
import { QueryClientProvider, QueryObserver } from '@tanstack/react-query'

import { WorkspaceProvider } from '@/contexts/workspace-provider'
import { useWorkspace } from '@/contexts/workspace-context'
import type { Workspace, WorkspaceRole } from '@/types'
import { createTestQueryClient } from '@/test/utils'

const workspacesApi = vi.hoisted(() => ({ list: vi.fn() }))
const financialMonthsApi = vi.hoisted(() => ({ window: vi.fn() }))
vi.mock('@/lib/api', () => ({
  workspaces: workspacesApi,
  financialMonths: financialMonthsApi,
  WORKSPACE_STORAGE_KEY: 'workspace_id',
}))

const useAuth = vi.hoisted(() => vi.fn())
vi.mock('@/contexts/auth-context', () => ({ useAuth }))

function makeWorkspace(overrides: Partial<Workspace> = {}): Workspace {
  return {
    id: 'ws-1',
    name: 'Personal',
    kind: 'personal',
    role: 'owner',
    enabled_modules: ['transactions', 'accounts', 'budgets'],
    ...overrides,
  } as Workspace
}

function wrapper({ children }: { children: ReactNode }) {
  return (
    <QueryClientProvider client={createTestQueryClient()}>
      <WorkspaceProvider>{children}</WorkspaceProvider>
    </QueryClientProvider>
  )
}

async function renderWorkspace() {
  const rendered = renderHook(() => useWorkspace(), { wrapper })
  await waitFor(() => expect(rendered.result.current.isLoading).toBe(false))
  return rendered
}

function signedIn() {
  useAuth.mockReturnValue({
    user: { id: 'u1' },
    token: 'jwt',
    isLoading: false,
  })
}

beforeEach(() => {
  vi.clearAllMocks()
  localStorage.clear()
  signedIn()
})

describe('loading', () => {
  it('stays loading while auth is still resolving', async () => {
    // Reporting "done, no workspaces" for one render is long enough for
    // anything gated on hasModule to redirect away from a valid deep link.
    useAuth.mockReturnValue({ user: null, token: null, isLoading: true })

    const { result } = renderHook(() => useWorkspace(), { wrapper })

    expect(result.current.isLoading).toBe(true)
    expect(workspacesApi.list).not.toHaveBeenCalled()
  })

  it('asks for the list with a stored token while the session is still being checked', async () => {
    // One round trip instead of two on every reload: the list does not wait
    // for /users/me, and the answer to it does not ask again.
    useAuth.mockReturnValue({ user: null, token: 'jwt', isLoading: true })
    workspacesApi.list.mockResolvedValue([makeWorkspace()])

    const { result, rerender } = renderHook(() => useWorkspace(), { wrapper })
    expect(workspacesApi.list).toHaveBeenCalledTimes(1)

    signedIn()
    rerender()
    await waitFor(() => expect(result.current.isLoading).toBe(false))
    expect(result.current.current?.id).toBe('ws-1')

    useAuth.mockReturnValue({ user: { id: 'u1', theme: 'other' }, token: 'jwt', isLoading: false })
    rerender()
    expect(workspacesApi.list).toHaveBeenCalledTimes(1)
  })

  it('drops a list asked for early when the session cannot be checked', async () => {
    useAuth.mockReturnValue({ user: null, token: 'jwt', isLoading: true })
    workspacesApi.list.mockResolvedValue([makeWorkspace()])

    const { result, rerender } = renderHook(() => useWorkspace(), { wrapper })
    await waitFor(() => expect(result.current.workspaces).toHaveLength(1))

    useAuth.mockReturnValue({ user: null, token: 'jwt', isLoading: false })
    rerender()
    await waitFor(() => expect(result.current.workspaces).toEqual([]))
    expect(result.current.current).toBeNull()
  })

  it('reports empty once auth settles with no session', async () => {
    useAuth.mockReturnValue({ user: null, token: null, isLoading: false })

    const { result } = await renderWorkspace()

    expect(result.current.workspaces).toEqual([])
    expect(result.current.current).toBeNull()
    expect(workspacesApi.list).not.toHaveBeenCalled()
  })

  it('survives a failed fetch without getting stuck loading', async () => {
    workspacesApi.list.mockRejectedValue(new Error('network'))

    const { result } = await renderWorkspace()

    expect(result.current.workspaces).toEqual([])
  })

  it('flags a failed fetch as unreachable, not as "no workspaces"', async () => {
    // Issue #292: an empty list made hasModule() false and sent module routes
    // home. The flag tells the shell the workspace is unknown, not empty.
    workspacesApi.list.mockRejectedValue(new Error('network'))

    const { result } = await renderWorkspace()

    expect(result.current.loadFailed).toBe(true)
    expect(result.current.current).toBeNull()
  })

  it('does not flag a successful fetch', async () => {
    workspacesApi.list.mockResolvedValue([makeWorkspace()])

    const { result } = await renderWorkspace()

    expect(result.current.loadFailed).toBe(false)
  })

  it('stays loading when the session comes back until its list is fetched', async () => {
    // Issue #292: offline, auth keeps the token with no user, so the provider
    // settles as "no workspaces". When the user returns, the render before
    // the fetch starts must not report "loaded, every module off", or
    // ModuleRoute sends /transactions home.
    useAuth.mockReturnValue({ user: null, token: 'jwt', isLoading: false })
    let resolveList: (ws: Workspace[]) => void = () => {}
    workspacesApi.list.mockReturnValue(
      new Promise<Workspace[]>((resolve) => { resolveList = resolve }),
    )
    const seen: { isLoading: boolean; hasTransactions: boolean }[] = []
    const { result, rerender } = renderHook(() => {
      const ws = useWorkspace()
      seen.push({ isLoading: ws.isLoading, hasTransactions: ws.hasModule('transactions') })
      return ws
    }, { wrapper })
    await waitFor(() => expect(result.current.isLoading).toBe(false))

    seen.length = 0
    signedIn()
    rerender()
    await act(async () => { resolveList([makeWorkspace()]) })

    await waitFor(() => expect(result.current.isLoading).toBe(false))
    expect(result.current.hasModule('transactions')).toBe(true)
    expect(seen.filter((s) => !s.isLoading && !s.hasTransactions)).toEqual([])
  })

  it('loads the workspaces once the connection is back', async () => {
    workspacesApi.list
      .mockRejectedValueOnce(new Error('network'))
      .mockResolvedValue([makeWorkspace({ id: 'ws-a' })])

    const { result } = await renderWorkspace()
    expect(result.current.loadFailed).toBe(true)

    act(() => { window.dispatchEvent(new Event('online')) })

    await waitFor(() => expect(result.current.loadFailed).toBe(false))
    expect(result.current.current?.id).toBe('ws-a')
    expect(workspacesApi.list).toHaveBeenCalledTimes(2)
  })

  it('loads again by itself when the server returns with no browser event', async () => {
    // Issue #292: a server restart while the browser stays online and the tab
    // visible fires no event, so a timer asks again: 2 s, then 4 s.
    vi.useFakeTimers()
    const advance = async (ms: number) => {
      await act(async () => { await vi.advanceTimersByTimeAsync(ms) })
    }
    try {
      workspacesApi.list
        .mockRejectedValueOnce(new Error('503'))
        .mockRejectedValueOnce(new Error('503'))
        .mockResolvedValue([makeWorkspace({ id: 'ws-a' })])

      const { result } = renderHook(() => useWorkspace(), { wrapper })
      await advance(0)
      expect(result.current.loadFailed).toBe(true)
      expect(workspacesApi.list).toHaveBeenCalledTimes(1)

      await advance(1_999)
      expect(workspacesApi.list).toHaveBeenCalledTimes(1)
      await advance(1)
      expect(workspacesApi.list).toHaveBeenCalledTimes(2)
      expect(result.current.loadFailed).toBe(true)

      await advance(3_999)
      expect(workspacesApi.list).toHaveBeenCalledTimes(2)
      await advance(1)
      expect(result.current.loadFailed).toBe(false)
      expect(result.current.current?.id).toBe('ws-a')

      await advance(60_000)
      expect(workspacesApi.list).toHaveBeenCalledTimes(3)
    } finally {
      vi.useRealTimers()
    }
  })

  it('reloads the list when another tab saves a change to this workspace', async () => {
    workspacesApi.list
      .mockResolvedValueOnce([makeWorkspace({ name: 'Before' })])
      .mockResolvedValueOnce([makeWorkspace({ name: 'After' })])
    const { result } = await renderWorkspace()

    act(() => { window.dispatchEvent(new StorageEvent('storage', { key: 'securo.data-changed' })) })

    await waitFor(() => expect(result.current.current?.name).toBe('After'))
  })

  it('leaves the list alone when the other tab is in another workspace', async () => {
    workspacesApi.list.mockResolvedValue([makeWorkspace()])
    await renderWorkspace()
    localStorage.setItem('workspace_id', 'ws-2')

    act(() => { window.dispatchEvent(new StorageEvent('storage', { key: 'securo.data-changed' })) })

    expect(workspacesApi.list).toHaveBeenCalledTimes(1)
  })

  it('picks up a status changed elsewhere when the tab comes back into view', async () => {
    // Another administrator reactivates the workspace while the tab is in the
    // background. The cached list still says suspended, so writes stay
    // disabled until a reload — unless coming back into view refreshes it.
    vi.useFakeTimers()
    try {
      workspacesApi.list
        .mockResolvedValueOnce([makeWorkspace({ role: 'owner', status: 'suspended' })])
        .mockResolvedValueOnce([makeWorkspace({ role: 'owner', status: 'active' })])
      const { result } = renderHook(() => useWorkspace(), { wrapper })
      await act(async () => { await vi.advanceTimersByTimeAsync(0) })
      expect(result.current.canWrite).toBe(false)

      await act(async () => { await vi.advanceTimersByTimeAsync(30_001) })
      await act(async () => {
        window.dispatchEvent(new Event('focus'))
        await vi.advanceTimersByTimeAsync(0)
      })

      expect(result.current.canWrite).toBe(true)
      expect(workspacesApi.list).toHaveBeenCalledTimes(2)
    } finally {
      vi.useRealTimers()
    }
  })

  it('stops loading when a background refresh overtakes the first load', async () => {
    // A focus event while the first load is still in flight starts a refresh.
    // The refresh is now the latest request, so the first response is dropped;
    // if the refresh never clears the loading state, the shell keeps showing
    // it for the rest of the session.
    let resolveFirst: (list: Workspace[]) => void = () => {}
    let resolveRefresh: (list: Workspace[]) => void = () => {}
    workspacesApi.list
      .mockReturnValueOnce(new Promise<Workspace[]>((resolve) => { resolveFirst = resolve }))
      .mockReturnValueOnce(new Promise<Workspace[]>((resolve) => { resolveRefresh = resolve }))

    const { result } = renderHook(() => useWorkspace(), { wrapper })
    expect(result.current.isLoading).toBe(true)

    await act(async () => { window.dispatchEvent(new Event('focus')) })
    expect(workspacesApi.list).toHaveBeenCalledTimes(2)

    await act(async () => { resolveRefresh([makeWorkspace()]) })
    await act(async () => { resolveFirst([makeWorkspace({ name: 'Stale' })]) })

    expect(result.current.isLoading).toBe(false)
    expect(result.current.workspaces).toHaveLength(1)
    expect(result.current.workspaces[0].name).toBe('Personal')
  })

  it('stops loading when a refresh overtakes a first load that never answers', async () => {
    // The first response is dropped once the refresh is the latest request, so
    // the refresh is what has to end the initial wait. Waiting on the first
    // load's own completion leaves the shell loading for good.
    let resolveRefresh: (list: Workspace[]) => void = () => {}
    workspacesApi.list
      .mockReturnValueOnce(new Promise<Workspace[]>(() => {}))
      .mockReturnValueOnce(new Promise<Workspace[]>((resolve) => { resolveRefresh = resolve }))

    const { result } = renderHook(() => useWorkspace(), { wrapper })
    await act(async () => { window.dispatchEvent(new Event('focus')) })
    await act(async () => { resolveRefresh([makeWorkspace()]) })

    expect(result.current.isLoading).toBe(false)
    expect(result.current.hasModule('transactions')).toBe(true)
  })

  it('stops loading as soon as the first list lands, with a refresh still out', async () => {
    // A focus refresh starts while the first load is in flight. The first list
    // is applied when it lands; the shell must not keep loading until the
    // refresh, which may be slow, settles too.
    let resolveFirst: (list: Workspace[]) => void = () => {}
    workspacesApi.list
      .mockReturnValueOnce(new Promise<Workspace[]>((resolve) => { resolveFirst = resolve }))
      .mockReturnValueOnce(new Promise<Workspace[]>(() => {}))

    const { result } = renderHook(() => useWorkspace(), { wrapper })
    await act(async () => { window.dispatchEvent(new Event('focus')) })
    expect(workspacesApi.list).toHaveBeenCalledTimes(2)

    await act(async () => { resolveFirst([makeWorkspace()]) })

    expect(result.current.isLoading).toBe(false)
    expect(result.current.hasModule('transactions')).toBe(true)
  })

  it('applies a slow status check even after the next one went out', async () => {
    // The suspended notice asks every 30 s. A check slower than that is
    // overtaken by the next one; dropping its answer would keep a reactivated
    // workspace read-only for as long as the server stays slow.
    workspacesApi.list.mockResolvedValueOnce([makeWorkspace({ status: 'suspended' })])
    const { result } = await renderWorkspace()
    expect(result.current.canWrite).toBe(false)

    let answerSlow: (list: Workspace[]) => void = () => {}
    let answerNext: (list: Workspace[]) => void = () => {}
    workspacesApi.list
      .mockReturnValueOnce(new Promise<Workspace[]>((resolve) => { answerSlow = resolve }))
      .mockReturnValueOnce(new Promise<Workspace[]>((resolve) => { answerNext = resolve }))
    act(() => { void result.current.refresh({ background: true }) })
    act(() => { void result.current.refresh({ background: true }) })

    await act(async () => { answerSlow([makeWorkspace({ status: 'active' })]) })
    expect(result.current.canWrite).toBe(true)

    // The newer answer still wins when it lands, and an older one after it
    // would be ignored.
    await act(async () => { answerNext([makeWorkspace({ status: 'suspended' })]) })
    expect(result.current.canWrite).toBe(false)
  })

  it('never lets an older list replace a newer one that already landed', async () => {
    workspacesApi.list.mockResolvedValueOnce([makeWorkspace({ name: 'First' })])
    const { result } = await renderWorkspace()

    let answerOlder: (list: Workspace[]) => void = () => {}
    workspacesApi.list
      .mockReturnValueOnce(new Promise<Workspace[]>((resolve) => { answerOlder = resolve }))
      .mockResolvedValueOnce([makeWorkspace({ name: 'Newer' })])
    act(() => { void result.current.refresh({ background: true }) })
    await act(async () => { await result.current.refresh({ background: true }) })
    expect(result.current.workspaces[0].name).toBe('Newer')

    await act(async () => { answerOlder([makeWorkspace({ name: 'Older' })]) })
    expect(result.current.workspaces[0].name).toBe('Newer')
  })

  it('keeps the list when a background refresh fails', async () => {
    // A refresh nobody asked for must not turn the shell into "unreachable".
    workspacesApi.list
      .mockResolvedValueOnce([makeWorkspace({ id: 'ws-a' })])
      .mockRejectedValueOnce(new Error('network'))
    const { result } = await renderWorkspace()

    await act(async () => { await result.current.refresh({ background: true }) })

    expect(workspacesApi.list).toHaveBeenCalledTimes(2)
    expect(result.current.loadFailed).toBe(false)
    expect(result.current.current?.id).toBe('ws-a')
    expect(result.current.canWrite).toBe(true)
  })

  it('still reports a failed refresh someone asked for', async () => {
    workspacesApi.list
      .mockResolvedValueOnce([makeWorkspace({ id: 'ws-a' })])
      .mockRejectedValueOnce(new Error('network'))
    const { result } = await renderWorkspace()

    await act(async () => { await result.current.refresh() })

    expect(result.current.loadFailed).toBe(true)
  })

  it('does not refresh on focus when the list was just loaded', async () => {
    workspacesApi.list.mockResolvedValue([makeWorkspace()])

    const { result } = await renderWorkspace()
    expect(workspacesApi.list).toHaveBeenCalledTimes(1)

    act(() => { window.dispatchEvent(new Event('focus')) })
    await act(async () => {})

    expect(workspacesApi.list).toHaveBeenCalledTimes(1)
    expect(result.current.canWrite).toBe(true)
  })

  it('stops the automatic loads when the provider unmounts', async () => {
    vi.useFakeTimers()
    try {
      workspacesApi.list.mockRejectedValue(new Error('503'))

      const { result, unmount } = renderHook(() => useWorkspace(), { wrapper })
      await act(async () => { await vi.advanceTimersByTimeAsync(0) })
      expect(result.current.loadFailed).toBe(true)

      unmount()
      await act(async () => { await vi.advanceTimersByTimeAsync(120_000) })
      expect(workspacesApi.list).toHaveBeenCalledTimes(1)
    } finally {
      vi.useRealTimers()
    }
  })

  it('does not let an older failed load undo a newer successful one', async () => {
    // The online event starts load A, then Retry starts load B. B brings the
    // list back; A failing afterwards must not flag it or clear it.
    workspacesApi.list.mockRejectedValueOnce(new Error('network'))
    const { result } = await renderWorkspace()
    expect(result.current.loadFailed).toBe(true)

    let rejectOlder: (error: unknown) => void = () => {}
    workspacesApi.list
      .mockReturnValueOnce(new Promise((_, reject) => { rejectOlder = reject }))
      .mockResolvedValueOnce([makeWorkspace({ id: 'ws-a' })])

    act(() => { window.dispatchEvent(new Event('online')) })
    await act(async () => { await result.current.refresh() })
    expect(result.current.loadFailed).toBe(false)

    await act(async () => { rejectOlder(new Error('network')) })

    expect(result.current.loadFailed).toBe(false)
    expect(result.current.current?.id).toBe('ws-a')
    expect(result.current.isLoading).toBe(false)
  })
})

describe('selection', () => {
  it('selects the first workspace when nothing is stored', async () => {
    const first = makeWorkspace({ id: 'ws-a' })
    const second = makeWorkspace({ id: 'ws-b' })
    workspacesApi.list.mockResolvedValue([first, second])

    const { result } = await renderWorkspace()

    expect(result.current.current?.id).toBe('ws-a')
    expect(localStorage.getItem('workspace_id')).toBe('ws-a')
  })

  it('restores the stored workspace when it is still accessible', async () => {
    localStorage.setItem('workspace_id', 'ws-b')
    workspacesApi.list.mockResolvedValue([
      makeWorkspace({ id: 'ws-a' }),
      makeWorkspace({ id: 'ws-b', name: 'Family' }),
    ])

    const { result } = await renderWorkspace()

    expect(result.current.current?.name).toBe('Family')
  })

  it('falls back to the first when the stored workspace is gone', async () => {
    // Archived workspace, or the user was removed from it. Keeping the stale
    // id would send workspace_id headers the server rejects on every call.
    localStorage.setItem('workspace_id', 'ws-deleted')
    workspacesApi.list.mockResolvedValue([makeWorkspace({ id: 'ws-a' })])

    const { result } = await renderWorkspace()

    expect(result.current.current?.id).toBe('ws-a')
    expect(localStorage.getItem('workspace_id')).toBe('ws-a')
  })

  it('clears the stored id when the user has no workspaces at all', async () => {
    localStorage.setItem('workspace_id', 'ws-deleted')
    workspacesApi.list.mockResolvedValue([])

    const { result } = await renderWorkspace()

    expect(result.current.current).toBeNull()
    expect(localStorage.getItem('workspace_id')).toBeNull()
  })
})

describe('switchWorkspace', () => {
  /** Render against a client we hold, so cache effects are observable. */
  async function renderWithClient(queryClient = createTestQueryClient()) {
    function localWrapper({ children }: { children: ReactNode }) {
      return (
        <QueryClientProvider client={queryClient}>
          <WorkspaceProvider>{children}</WorkspaceProvider>
        </QueryClientProvider>
      )
    }
    const rendered = renderHook(() => useWorkspace(), { wrapper: localWrapper })
    await waitFor(() => expect(rendered.result.current.isLoading).toBe(false))
    return { ...rendered, queryClient }
  }

  it('persists the new id before the refetches go out', async () => {
    // The axios interceptor reads workspace_id from localStorage, so writing
    // it after resetQueries would refetch the new workspace's screens with
    // the old workspace's header.
    workspacesApi.list.mockResolvedValue([
      makeWorkspace({ id: 'ws-a' }),
      makeWorkspace({ id: 'ws-b' }),
    ])

    const { result } = await renderWorkspace()

    await act(async () => {
      await result.current.switchWorkspace('ws-b')
    })

    expect(localStorage.getItem('workspace_id')).toBe('ws-b')
    expect(result.current.current?.id).toBe('ws-b')
  })

  it('drops the previous workspace data from the cache', async () => {
    // Every cached query was scoped to the workspace we just left. Leaving it
    // in place shows one workspace's figures under another's name.
    workspacesApi.list.mockResolvedValue([
      makeWorkspace({ id: 'ws-a' }),
      makeWorkspace({ id: 'ws-b' }),
    ])

    const { result, queryClient } = await renderWithClient()
    queryClient.setQueryData(['transactions'], [{ id: 't1', amount: 100 }])

    await act(async () => {
      await result.current.switchWorkspace('ws-b')
    })

    expect(queryClient.getQueryData(['transactions'])).toBeUndefined()
  })

  it('drops the cache when a refresh moves the selection off a workspace that is gone', async () => {
    // The person was removed from ws-b while looking at it. The refresh falls
    // back to ws-a; ws-b's cached figures must not show under ws-a's name.
    localStorage.setItem('workspace_id', 'ws-b')
    workspacesApi.list
      .mockResolvedValueOnce([makeWorkspace({ id: 'ws-a' }), makeWorkspace({ id: 'ws-b' })])
      .mockResolvedValueOnce([makeWorkspace({ id: 'ws-a' })])

    const { result, queryClient } = await renderWithClient()
    expect(result.current.current?.id).toBe('ws-b')
    queryClient.setQueryData(['transactions'], [{ id: 't1', amount: 100 }])

    await act(async () => { await result.current.refresh({ background: true }) })

    expect(result.current.current?.id).toBe('ws-a')
    expect(localStorage.getItem('workspace_id')).toBe('ws-a')
    expect(queryClient.getQueryData(['transactions'])).toBeUndefined()
  })

  it('keeps the cache when a refresh finds the selection still there', async () => {
    localStorage.setItem('workspace_id', 'ws-a')
    workspacesApi.list.mockResolvedValue([makeWorkspace({ id: 'ws-a' })])

    const { result, queryClient } = await renderWithClient()
    queryClient.setQueryData(['transactions'], [{ id: 't1', amount: 100 }])

    await act(async () => { await result.current.refresh({ background: true }) })

    expect(queryClient.getQueryData(['transactions'])).toBeDefined()
  })

  it('leaves the cache alone when switching to the workspace already active', async () => {
    // A no-op switch must not throw away data the user is looking at.
    workspacesApi.list.mockResolvedValue([makeWorkspace({ id: 'ws-a' })])

    const { result, queryClient } = await renderWithClient()
    queryClient.setQueryData(['transactions'], [{ id: 't1', amount: 100 }])

    await act(async () => {
      await result.current.switchWorkspace('ws-a')
    })

    expect(result.current.current?.id).toBe('ws-a')
    expect(queryClient.getQueryData(['transactions'])).toBeDefined()
  })
})

describe('roles', () => {
  const cases: Array<{
    role: WorkspaceRole
    canManage: boolean
    canWrite: boolean
  }> = [
    { role: 'owner', canManage: true, canWrite: true },
    { role: 'manager', canManage: true, canWrite: true },
    { role: 'editor', canManage: false, canWrite: true },
    { role: 'viewer', canManage: false, canWrite: false },
  ]

  for (const { role, canManage, canWrite } of cases) {
    it(`grants ${role} canManage=${canManage} canWrite=${canWrite}`, async () => {
      workspacesApi.list.mockResolvedValue([makeWorkspace({ role })])

      const { result } = await renderWorkspace()

      expect(result.current.role).toBe(role)
      expect(result.current.canManage).toBe(canManage)
      expect(result.current.canWrite).toBe(canWrite)
    })
  }

  it('lets nobody write into a suspended workspace', async () => {
    workspacesApi.list.mockResolvedValue([makeWorkspace({ role: 'owner', status: 'suspended' })])

    const { result } = await renderWorkspace()

    expect(result.current.canManage).toBe(true)
    expect(result.current.canWrite).toBe(false)
  })

  it('grants nothing when there is no active workspace', async () => {
    workspacesApi.list.mockResolvedValue([])

    const { result } = await renderWorkspace()

    expect(result.current.role).toBeNull()
    expect(result.current.canManage).toBe(false)
    expect(result.current.canWrite).toBe(false)
  })
})

describe('hasModule', () => {
  it('is true only for modules the server enabled', async () => {
    workspacesApi.list.mockResolvedValue([
      makeWorkspace({ enabled_modules: ['transactions', 'budgets'] }),
    ])

    const { result } = await renderWorkspace()

    expect(result.current.hasModule('transactions')).toBe(true)
    expect(result.current.hasModule('budgets')).toBe(true)
    expect(result.current.hasModule('invoices')).toBe(false)
  })

  it('is false for everything when the workspace enables nothing', async () => {
    workspacesApi.list.mockResolvedValue([
      makeWorkspace({ enabled_modules: [] }),
    ])

    const { result } = await renderWorkspace()

    expect(result.current.enabledModules).toEqual([])
    expect(result.current.hasModule('transactions')).toBe(false)
  })

  it('is false when there is no active workspace', async () => {
    workspacesApi.list.mockResolvedValue([])

    const { result } = await renderWorkspace()

    expect(result.current.hasModule('transactions')).toBe(false)
  })
})

describe('useWorkspace', () => {
  it('refuses to be used outside the provider', () => {
    expect(() => renderHook(() => useWorkspace())).toThrow(
      'useWorkspace must be used within a WorkspaceProvider',
    )
  })
})

describe('financial month spans', () => {
  const shifted = {
    financial_month_mode: 'fixed_day',
    financial_month_day: 25,
    financial_month_shift_to_banking_day: true,
    financial_month_holiday_calendar: 'FI',
  } as Partial<Workspace>

  it('keeps the shell loading until a rule that needs the holiday calendars has its spans', async () => {
    let answer!: (w: { first_key: string; starts: string[] }) => void
    financialMonthsApi.window.mockReturnValue(new Promise((resolve) => { answer = resolve }))
    workspacesApi.list.mockResolvedValue([makeWorkspace(shifted)])
    const rendered = renderHook(() => useWorkspace(), { wrapper })
    await waitFor(() => expect(financialMonthsApi.window).toHaveBeenCalled())
    expect(rendered.result.current.isLoading).toBe(true)
    await act(async () => {
      answer({ first_key: '2026-12', starts: ['2026-11-25', '2026-12-23', '2027-01-25'] })
    })
    await waitFor(() => expect(rendered.result.current.isLoading).toBe(false))
    expect(rendered.result.current.financialMonthTable?.spans[1]).toEqual({
      key: '2027-01',
      start: '2026-12-23',
      end: '2027-01-24',
    })
  })

  it('does not put the shell back to loading while a changed rule fetches its spans', async () => {
    financialMonthsApi.window.mockReturnValue(new Promise(() => {}))
    workspacesApi.list.mockResolvedValue([makeWorkspace()])
    const rendered = await renderWorkspace()
    workspacesApi.list.mockResolvedValue([makeWorkspace(shifted)])
    await act(async () => { await rendered.result.current.refresh() })
    await waitFor(() => expect(financialMonthsApi.window).toHaveBeenCalled())
    expect(rendered.result.current.isLoading).toBe(false)
    expect(rendered.result.current.financialMonthPending).toBe(true)
  })

  it('does not wait for the server when a fixed day needs no holiday calendar', async () => {
    workspacesApi.list.mockResolvedValue([
      makeWorkspace({ financial_month_mode: 'fixed_day', financial_month_day: 21 } as Partial<Workspace>),
    ])
    const rendered = await renderWorkspace()
    expect(financialMonthsApi.window).not.toHaveBeenCalled()
    expect(rendered.result.current.financialMonthTable?.spans.length).toBeGreaterThan(100)
  })

  it('opens on the calendar month when the server cannot be asked', async () => {
    financialMonthsApi.window.mockRejectedValue(new Error('offline'))
    workspacesApi.list.mockResolvedValue([makeWorkspace(shifted)])
    const rendered = await renderWorkspace()
    expect(rendered.result.current.financialMonthTable?.spans).toEqual([])
    // Views of the financial month must not present those calendar months as its dates.
    expect(rendered.result.current.financialMonthFailed).toBe(true)
  })

  it('asks again for what a refresh with another rule finds still loading', async () => {
    const fixed = (day: number) =>
      makeWorkspace({ financial_month_mode: 'fixed_day', financial_month_day: day } as Partial<Workspace>)
    const client = createTestQueryClient()
    workspacesApi.list.mockResolvedValue([fixed(21)])
    const rendered = renderHook(() => useWorkspace(), {
      wrapper: ({ children }: { children: ReactNode }) => (
        <QueryClientProvider client={client}>
          <WorkspaceProvider>{children}</WorkspaceProvider>
        </QueryClientProvider>
      ),
    })
    await waitFor(() => expect(rendered.result.current.isLoading).toBe(false))

    // A summary asked for under the old rule, and not answered yet.
    let answerOld!: (total: string) => void
    const summary = vi.fn()
      .mockReturnValueOnce(new Promise<string>((resolve) => { answerOld = resolve }))
      .mockResolvedValue('new rule')
    const observer = new QueryObserver(client, { queryKey: ['dashboard', 'summary'], queryFn: summary })
    const unsubscribe = observer.subscribe(() => {})

    await act(async () => { await rendered.result.current.refresh() })
    expect(summary).toHaveBeenCalledTimes(1)

    // Something unrelated that a click is waiting for.
    let answerUsage!: (count: number) => void
    const usage = client.fetchQuery({
      queryKey: ['category-usage', 'c1'],
      queryFn: () => new Promise<number>((resolve) => { answerUsage = resolve }),
    })

    workspacesApi.list.mockResolvedValue([fixed(25)])
    await act(async () => { await rendered.result.current.refresh() })
    await act(async () => { answerOld('old rule'); answerUsage(3) })
    await expect(usage).resolves.toBe(3)
    await waitFor(() => expect(observer.getCurrentResult().data).toBe('new rule'))
    unsubscribe()
  })

  it('still sees another rule after a load that failed in between', async () => {
    const fixed = (day: number) =>
      makeWorkspace({ financial_month_mode: 'fixed_day', financial_month_day: day } as Partial<Workspace>)
    const client = createTestQueryClient()
    workspacesApi.list.mockResolvedValue([fixed(21)])
    const rendered = renderHook(() => useWorkspace(), {
      wrapper: ({ children }: { children: ReactNode }) => (
        <QueryClientProvider client={client}>
          <WorkspaceProvider>{children}</WorkspaceProvider>
        </QueryClientProvider>
      ),
    })
    await waitFor(() => expect(rendered.result.current.isLoading).toBe(false))
    const summary = vi.fn().mockResolvedValueOnce('old rule').mockResolvedValue('new rule')
    const observer = new QueryObserver(client, { queryKey: ['dashboard', 'summary'], queryFn: summary })
    const unsubscribe = observer.subscribe(() => {})

    workspacesApi.list.mockRejectedValueOnce(new Error('offline'))
    await act(async () => { await rendered.result.current.refresh() })
    expect(rendered.result.current.current).toBeNull()

    workspacesApi.list.mockResolvedValue([fixed(25)])
    await act(async () => { await rendered.result.current.refresh() })
    await waitFor(() => expect(observer.getCurrentResult().data).toBe('new rule'))
    unsubscribe()
  })
})
