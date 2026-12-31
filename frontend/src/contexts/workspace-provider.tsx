import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { isAxiosError } from 'axios'
import { useQueryClient } from '@tanstack/react-query'
import { useAuth } from '@/contexts/auth-context'
import { workspaces as workspacesApi, WORKSPACE_STORAGE_KEY } from '@/lib/api'
import type { ModuleId } from '@/lib/modules'
import { refetchFinancialMonthQueries } from '@/lib/invalidate-queries'
import { ruleFor } from '@/lib/financial-month'
import { reconnectDelay } from '@/lib/reconnect-delay'
import { DATA_CHANGED_KEY } from '@/lib/data-changed'
import { useFinancialMonthTable } from '@/hooks/use-financial-month-table'
import type { Workspace } from '@/types'
import { WorkspaceContext } from '@/contexts/workspace-context'

// How stale the cached list may be before an administrator's status change
// (a suspension, or a reactivation that re-enables writes) is picked up the
// next time the tab comes back into view.
const STATUS_REFRESH_MS = 30_000


export function WorkspaceProvider({ children }: { children: ReactNode }) {
  const { user, token, isLoading: authLoading } = useAuth()
  const [list, setList] = useState<Workspace[]>([])
  const [currentId, setCurrentId] = useState<string | null>(() => localStorage.getItem(WORKSPACE_STORAGE_KEY))
  const [loadingList, setLoadingList] = useState(true)
  const [loadFailed, setLoadFailed] = useState(false)
  // The token whose list we last fetched (or failed to). A session that comes
  // back after being unreachable keeps its token but gets a user again; the
  // render before the fetch starts must still count as loading, or module
  // routes read every module as off and send the page home (issue #292).
  const [fetchedFor, setFetchedFor] = useState<string | null>(null)
  const listLoading = loadingList || (!!user && !!token && fetchedFor !== token)
  // Failed loads in a row; paces the automatic retries.
  const [failedLoads, setFailedLoads] = useState(0)
  // Bumped by every load and by sign-out: only the latest load may record a
  // failure or end the loading state, so an older request that fails late
  // cannot flag a list a newer one already brought back, or clear it.
  const loadGeneration = useRef(0)
  // The newest load whose list was applied. A list may still land after a
  // newer request went out (a poll slower than the poll interval would
  // otherwise never be applied), but never after a newer list landed.
  const appliedGeneration = useRef(0)
  // When the list last came back, so a background refresh on focus cannot
  // hammer the server while the person alt-tabs.
  const lastLoadedAt = useRef(0)
  // Whether this session has a list from the server: a background refresh
  // that fails then keeps it instead of blanking the shell.
  const hasList = useRef(false)
  // The token each load is for, read when it lands: whichever load is the
  // latest one ends the initial wait, a refresh that overtook it included.
  const tokenRef = useRef(token)
  // Declared before the effects that load, so they read this render's token.
  useEffect(() => { tokenRef.current = token }, [token])
  const queryClient = useQueryClient()

  const loadWorkspaces = useCallback(async (options?: { background?: boolean }) => {
    const background = options?.background ?? false
    const load = ++loadGeneration.current
    const loadingFor = tokenRef.current
    if (!background) setLoadingList(true)
    try {
      const fetched = await workspacesApi.list()
      if (load <= appliedGeneration.current || loadingFor !== tokenRef.current) return
      appliedGeneration.current = load
      lastLoadedAt.current = Date.now()
      hasList.current = true
      // A list in hand ends the wait, even when a newer request is still out.
      setLoadingList(false)
      setFetchedFor(loadingFor)
      setLoadFailed(false)
      setFailedLoads(0)
      setList(fetched)
      // Reconcile the stored selection against what's actually accessible.
      // If the stored ID is stale (workspace archived, user removed, etc.)
      // fall back to the first one.
      const storedId = localStorage.getItem(WORKSPACE_STORAGE_KEY)
      const found = fetched.find((w) => w.id === storedId)
      const nextId = found ? found.id : fetched.length > 0 ? fetched[0].id : null
      if (nextId) localStorage.setItem(WORKSPACE_STORAGE_KEY, nextId)
      else localStorage.removeItem(WORKSPACE_STORAGE_KEY)
      setCurrentId(nextId)
      // Leaving a workspace that is gone is a switch too: the cache holds its
      // data, so drop it the way `switchWorkspace` does, after the new id is
      // stored for the refetches.
      if (storedId && storedId !== nextId) void queryClient.resetQueries()
    } catch (error) {
      if (load !== loadGeneration.current) return
      if (background && hasList.current) {
        // A refresh nobody asked for failed: the list in hand is still the
        // best answer, and the shell must not turn into "unreachable" over it.
        // The next focus or poll asks again.
        return
      }
      // 401s are handled by the global interceptor. Anything else means the
      // server could not be asked, not that the user has no workspaces: mark
      // it so the shell says so instead of treating every module as off and
      // redirecting the requested page home (issue #292).
      if (!(isAxiosError(error) && error.response?.status === 401)) {
        setLoadFailed(true)
        setFailedLoads((n) => n + 1)
      }
      setList([])
    } finally {
      // Whoever is the latest load clears the flag, background ones included:
      // a refresh that overtook the first load leaves the shell waiting on a
      // response nobody applies unless its own completion ends the wait.
      if (load === loadGeneration.current) {
        setLoadingList(false)
        setFetchedFor(loadingFor)
      }
    }
  }, [queryClient])

  // A stored token asks for the list at once, alongside the session check,
  // instead of a round trip after it. A token the server rejects fails both
  // and signs out; a session that turns out unreachable drops the list.
  const signedOut = !authLoading && (!user || !token)
  // The token whose list was asked for, so a later user update (a theme, a
  // preference) does not ask again.
  const requestedFor = useRef<string | null>(null)
  useEffect(() => {
    // While auth is still restoring a token the list is loading, never
    // "done, no workspaces": that lie lasts one render, long enough for
    // anything gated on `hasModule` to decide the module is off and
    // redirect away.
    if (signedOut) {
      requestedFor.current = null
      loadGeneration.current += 1
      // No list asked for before sign-out may land after it.
      appliedGeneration.current = loadGeneration.current
      hasList.current = false
      setFailedLoads(0)
      setList([])
      setCurrentId(null)
      setLoadFailed(false)
      setLoadingList(false)
      setFetchedFor(null)
      return
    }
    if (!token || requestedFor.current === token) return
    requestedFor.current = token
    // The load records `fetchedFor` itself when it is the latest one.
    void loadWorkspaces()
  }, [signedOut, token, loadWorkspaces])

  // A failed list must heal by itself once the connection is back: the URL the
  // person opened is still there and the page can load without a new sign-in.
  useEffect(() => {
    if (!loadFailed || !user || !token) return
    const retry = () => {
      if (document.visibilityState === 'hidden') return
      void loadWorkspaces()
    }
    window.addEventListener('online', retry)
    document.addEventListener('visibilitychange', retry)
    return () => {
      window.removeEventListener('online', retry)
      document.removeEventListener('visibilitychange', retry)
    }
  }, [loadFailed, user, token, loadWorkspaces])

  // The server can come back with no browser event (a restart while the
  // browser stays online), so also ask again on a timer: 2 s, doubling up to
  // 30 s. Each failed load schedules the next; recovery, sign-out or unmount
  // clears it. A hidden tab waits for visibilitychange instead.
  useEffect(() => {
    if (!loadFailed || !user || !token || failedLoads === 0) return
    const timer = window.setTimeout(() => {
      if (document.visibilityState === 'hidden') return
      void loadWorkspaces()
    }, reconnectDelay(failedLoads))
    return () => window.clearTimeout(timer)
  }, [loadFailed, user, token, failedLoads, loadWorkspaces])

  // The list is fetched once per sign-in, so a status changed elsewhere in the
  // meantime (a suspension, or a reactivation that re-enables writes) would
  // only show after a reload. Ask again when the tab comes back into view,
  // throttled and in the background so the shell never flashes its loading
  // state for a refresh nobody asked for (#1875).
  useEffect(() => {
    // While the list could not be fetched, the retry effects above already
    // reload on the same events: adding a second request would only race them.
    if (!user || !token || loadFailed) return
    const refreshIfStale = () => {
      if (document.visibilityState === 'hidden') return
      if (Date.now() - lastLoadedAt.current < STATUS_REFRESH_MS) return
      void loadWorkspaces({ background: true })
    }
    window.addEventListener('focus', refreshIfStale)
    document.addEventListener('visibilitychange', refreshIfStale)
    return () => {
      window.removeEventListener('focus', refreshIfStale)
      document.removeEventListener('visibilitychange', refreshIfStale)
    }
  }, [user, token, loadFailed, loadWorkspaces])

  // A change saved in another tab can be to the workspace itself, its financial
  // month rule among them. `useCrossTabRefresh` reloads the queries at once, so
  // the list has to come with them, or new totals sit under old dates. Not when
  // that tab has switched to another workspace: the focus refresh handles that.
  useEffect(() => {
    if (!user || !token || loadFailed) return
    const onStorage = (event: StorageEvent) => {
      if (event.key !== DATA_CHANGED_KEY) return
      if (localStorage.getItem(WORKSPACE_STORAGE_KEY) !== currentId) return
      void loadWorkspaces({ background: true })
    }
    window.addEventListener('storage', onStorage)
    return () => window.removeEventListener('storage', onStorage)
  }, [user, token, loadFailed, currentId, loadWorkspaces])

  const switchWorkspace = useCallback(
    async (id: string) => {
      if (id === currentId) return
      // Persist FIRST so the axios interceptor sends the new
      // workspace_id on every refetch fired below.
      localStorage.setItem(WORKSPACE_STORAGE_KEY, id)
      setCurrentId(id)
      // Every cached query was scoped to the previous workspace.
      // `resetQueries` flushes cached data AND refetches active
      // observers in one call — `clear()` alone removed data without
      // triggering refetches (mounted components kept their previous
      // render until a manual reload).
      await queryClient.resetQueries()
    },
    [currentId, queryClient],
  )

  const current = useMemo(
    () => list.find((w) => w.id === currentId) ?? null,
    [list, currentId],
  )

  // The financial month's spans wait on the rule, which arrives with the list.
  const mode = current?.financial_month_mode ?? null
  const day = current?.financial_month_day ?? null
  const shift = current?.financial_month_shift_to_banking_day ?? null
  const holidayCalendar = current?.financial_month_holiday_calendar ?? null
  const rule = useMemo(
    () =>
      ruleFor({
        financial_month_mode: mode,
        financial_month_day: day,
        financial_month_shift_to_banking_day: shift,
        financial_month_holiday_calendar: holidayCalendar,
      }),
    [mode, day, shift, holidayCalendar],
  )
  // A rule changed elsewhere arrives with a refreshed list. The month keys
  // stay, so what is cached under them has to be asked for again.
  // A failed load empties the list for a moment; the last rule seen is kept
  // across it, as the cache is.
  const seenRule = useRef<{ id: string; rule: string } | null>(null)
  useEffect(() => {
    if (!current) return
    const seen = seenRule.current
    const now = { id: current.id, rule: JSON.stringify(rule) }
    seenRule.current = now
    if (!seen || seen.id !== now.id || seen.rule === now.rule) return
    void refetchFinancialMonthQueries(queryClient)
  }, [current, rule, queryClient])
  const {
    table: financialMonthTable,
    pending: spansPending,
    failed: financialMonthFailed,
    retry: retryFinancialMonth,
  } = useFinancialMonthTable(
    rule,
    new Date().toISOString().slice(0, 10),
    !!current,
  )
  // Only a workspace's first spans hold the shell. A rule changed later must not
  // put every route back to a spinner: that would drop whatever is being typed.
  const [spansSettledFor, setSpansSettledFor] = useState<string | null>(null)
  if (!spansPending && current && spansSettledFor !== current.id) setSpansSettledFor(current.id)
  const isLoading = listLoading || (spansPending && spansSettledFor !== current?.id)

  const role = current?.role ?? null
  const canManage = role === 'owner' || role === 'manager'
  // An account the operator is closing writes in no workspace (ADR 0059).
  const canWrite =
    current?.status !== 'suspended' &&
    !user?.closing_on &&
    (role === 'owner' || role === 'manager' || role === 'editor')

  const enabledModules = useMemo(
    () => (current?.enabled_modules ?? []) as ModuleId[],
    [current],
  )
  const hasModule = useCallback(
    (id: ModuleId) => enabledModules.includes(id),
    [enabledModules],
  )

  return (
    <WorkspaceContext.Provider
      value={{
        current,
        requestWorkspaceId: current?.id ?? (isLoading ? currentId : null),
        workspaces: list,
        isLoading,
        loadFailed,
        switchWorkspace,
        refresh: loadWorkspaces,
        role,
        canManage,
        canWrite,
        financialMonthTable,
        financialMonthFailed,
        financialMonthPending: spansPending,
        retryFinancialMonth,
        enabledModules,
        hasModule,
      }}
    >
      {children}
    </WorkspaceContext.Provider>
  )
}
