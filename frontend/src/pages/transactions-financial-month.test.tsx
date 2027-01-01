import { useNavigate } from 'react-router-dom'
/** The month navigator follows the workspace's financial month (ADR 0105). */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { act, screen, waitFor } from '@testing-library/react'
import { useState } from 'react'

import TransactionsPage from '@/pages/transactions'
import { WorkspaceContext } from '@/contexts/workspace-context'
import { renderWithProviders, t } from '@/test/utils'

const api = vi.hoisted(() => ({
  transactions: { list: vi.fn(), update: vi.fn(), delete: vi.fn(), create: vi.fn(), calendar: vi.fn() },
  categories: { list: vi.fn(), listIncludingHidden: vi.fn() },
  categoryGroups: { list: vi.fn() },
  accounts: {
    get: vi.fn(), list: vi.fn(), bills: vi.fn(), summary: vi.fn(),
    update: vi.fn(), runningBalance: vi.fn(),
  },
  recurring: { list: vi.fn() },
  payees: { list: vi.fn() },
  admin: { accountingMode: vi.fn() },
  groups: { get: vi.fn(), list: vi.fn() },
  rules: { create: vi.fn() },
  reconciliation: { suggestions: vi.fn() },
  currencies: { list: vi.fn() },
  settings: { attachments: vi.fn() },
}))

vi.mock('@/lib/api', () => ({
  transactions: api.transactions,
  categories: api.categories,
  categoryGroups: api.categoryGroups,
  accounts: api.accounts,
  recurring: api.recurring,
  payees: api.payees,
  admin: api.admin,
  groups: api.groups,
  rules: api.rules,
  reconciliation: api.reconciliation,
  currencies: api.currencies,
  settings: api.settings,
}))
// The date picker's answer, handed to the page without driving its calendars.
const filterBar = vi.hoisted(() => ({ pickDates: (() => {}) as (from: string, to: string) => void }))
vi.mock('@/components/transactions-filter-bar', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/components/transactions-filter-bar')>()
  return {
    ...actual,
    TransactionsFilterBar: (props: Parameters<typeof actual.TransactionsFilterBar>[0]) => {
      filterBar.pickDates = props.onDateRangeChange
      return <actual.TransactionsFilterBar {...props} />
    },
  }
})
vi.mock('@/hooks/use-mobile', () => ({ useIsMobile: () => false }))
vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => 'en-US',
  useDisplayLocaleSettled: () => true,
  useDateLocale: () => 'en-US',
}))
vi.mock('@/hooks/use-privacy-mode', () => ({
  usePrivacyMode: () => ({ mask: (value: string) => value, privacyMode: false, MASK: '***' }),
}))
vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { id: 'user-1', preferences: { currency_display: 'BRL' } } }),
}))
vi.mock('@/contexts/workspace-context', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/contexts/workspace-context')>()
  return { ...actual, useWorkspace: () => ({ canWrite: true, hasModule: () => true }) }
})
vi.mock('@/contexts/collection-filter-context', () => ({
  useCollectionFilter: () => ({
    collections: [], activeCollectionId: null, activeCollection: null,
    setActiveCollectionId: () => {}, activeAccountIds: null, activeWalletIds: null,
  }),
}))

beforeEach(() => {
  vi.clearAllMocks()
  localStorage.clear()
  vi.setSystemTime(new Date('2026-10-25T12:00:00'))
  api.transactions.list.mockResolvedValue({ items: [], total: 0, page: 1, limit: 50 })
  api.categories.list.mockResolvedValue([])
  api.categories.listIncludingHidden.mockResolvedValue([])
  api.categoryGroups.list.mockResolvedValue([])
  api.accounts.list.mockResolvedValue([])
  api.recurring.list.mockResolvedValue([])
  api.payees.list.mockResolvedValue([])
  api.admin.accountingMode.mockResolvedValue(false)
  api.groups.list.mockResolvedValue([])
  api.reconciliation.suggestions.mockResolvedValue([])
  api.currencies.list.mockResolvedValue([])
  api.settings.attachments.mockResolvedValue(false)
  // Never answered: these tests read what is asked for.
  api.transactions.calendar.mockReturnValue(new Promise(() => {}))
})

type ContextValue = React.ContextType<typeof WorkspaceContext>
const day21 = {
  current: { id: 'ws-1', financial_month_mode: 'fixed_day', financial_month_day: 21 },
  isLoading: false,
} as unknown as ContextValue
const loading = { current: null, isLoading: true } as unknown as ContextValue

/** The page opened before the workspace has loaded, as on a hard reload. */
function LateWorkspace() {
  const [value, setValue] = useState(loading)
  return (
    <WorkspaceContext.Provider value={value}>
      <button onClick={() => setValue(day21)}>load workspace</button>
      <TransactionsPage />
    </WorkspaceContext.Provider>
  )
}

const lastRange = () => {
  const { from, to } = api.transactions.list.mock.lastCall![0]
  return { from, to }
}

describe('the transactions month under a financial month', () => {
  it('moves the default range to the current financial month and steps by it', async () => {
    const { user } = renderWithProviders(<LateWorkspace />, { route: '/transactions', path: '/transactions' })
    await waitFor(() => expect(lastRange()).toEqual({ from: '2026-10-01', to: '2026-10-31' }))

    await user.click(screen.getByRole('button', { name: 'load workspace' }))
    await waitFor(() => expect(lastRange()).toEqual({ from: '2026-10-21', to: '2026-11-20' }))
    expect(screen.getAllByText(/Oct 21 – Nov 20/).length).toBeGreaterThan(0)

    await user.click(screen.getByRole('button', { name: t('transactions.monthPrevious') }))
    await waitFor(() => expect(lastRange()).toEqual({ from: '2026-09-21', to: '2026-10-20' }))
    expect(screen.getAllByText(/Sep 21 – Oct 20/).length).toBeGreaterThan(0)
  })

  it('keeps a range the address asks for', async () => {
    const { user } = renderWithProviders(<LateWorkspace />, {
      route: '/transactions?from=2026-10-01&to=2026-10-31',
      path: '/transactions',
    })
    await user.click(screen.getByRole('button', { name: 'load workspace' }))

    await waitFor(() => expect(screen.getByRole('button', { name: t('transactions.monthPrevious') })).toBeInTheDocument())
    expect(lastRange()).toEqual({ from: '2026-10-01', to: '2026-10-31' })
  })

  it('asks the calendar view for the calendar month a link names, and steps by calendar month', async () => {
    const { user } = renderWithProviders(<LateWorkspace />, {
      route: '/transactions?view=calendar&from=2026-03-01&to=2026-03-31',
      path: '/transactions',
    })
    await user.click(screen.getByRole('button', { name: 'load workspace' }))
    const asked = () => api.transactions.calendar.mock.lastCall![0].month
    await waitFor(() => expect(asked()).toBe('2026-03-01'))
    expect(screen.getByText('March 2026')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: t('transactions.monthPrevious') }))
    await waitFor(() => expect(asked()).toBe('2026-02-01'))
  })

  it('reopens a saved calendar link on the month it named, keeping its range for the list', async () => {
    vi.setSystemTime(new Date('2026-11-25T12:00:00'))
    const { user } = renderWithProviders(<LateWorkspace />, {
      route: '/transactions?view=calendar&from=2026-10-21&to=2026-11-20&month=2026-10',
      path: '/transactions',
    })
    await user.click(screen.getByRole('button', { name: 'load workspace' }))

    await waitFor(() => expect(api.transactions.calendar.mock.lastCall![0].month).toBe('2026-10-01'))
    await waitFor(() => expect(lastRange()).toEqual({ from: '2026-10-21', to: '2026-11-20' }))
  })

  it('keeps the named month in the link when its range is no longer a financial month', async () => {
    // Saved under another start day.
    const saved = '/transactions?view=calendar&from=2026-10-22&to=2026-11-21&month=2026-10'
    window.history.replaceState(null, '', saved)
    const { user } = renderWithProviders(<LateWorkspace />, { route: saved, path: '/transactions' })
    await user.click(screen.getByRole('button', { name: 'load workspace' }))

    await waitFor(() => expect(api.transactions.calendar.mock.lastCall![0].month).toBe('2026-10-01'))
    expect(window.location.search).toContain('month=2026-10')
  })

  it('keeps the named month in the link while the list is shown', async () => {
    const saved = '/transactions?view=calendar&from=2026-10-21&to=2026-11-20&month=2026-11'
    window.history.replaceState(null, '', saved)
    const { user } = renderWithProviders(<LateWorkspace />, { route: saved, path: '/transactions' })
    await user.click(screen.getByRole('button', { name: 'load workspace' }))
    await waitFor(() => expect(api.transactions.calendar.mock.lastCall![0].month).toBe('2026-11-01'))

    await user.click(screen.getByRole('button', { name: t('transactions.listView') }))

    await waitFor(() => expect(window.location.search).not.toContain('view=calendar'))
    expect(window.location.search).toContain('month=2026-11')
  })

  it("opens the calendar view on today's calendar month, not the current financial key", async () => {
    const { user } = renderWithProviders(<LateWorkspace />, {
      route: '/transactions?view=calendar',
      path: '/transactions',
    })
    await user.click(screen.getByRole('button', { name: 'load workspace' }))

    await waitFor(() => expect(api.transactions.calendar.mock.lastCall![0].month).toBe('2026-10-01'))
    // The link names the month shown, beside the filter it was opened with.
    await waitFor(() => expect(window.location.search).toContain('from=2026-10-21&to=2026-11-20&month=2026-10'))
  })

  it('leaves the dates a later link asks for in place when the rule changes', async () => {
    const day25 = { ...day21, current: { id: 'ws-1', financial_month_mode: 'fixed_day', financial_month_day: 25 } } as unknown as ContextValue
    function LinkThenRuleChange() {
      const [value, setValue] = useState(day21)
      const navigate = useNavigate()
      return (
        <WorkspaceContext.Provider value={value}>
          <button onClick={() => navigate('/transactions?from=2026-10-21&to=2026-11-20')}>follow a link</button>
          <button onClick={() => setValue(day25)}>change the rule</button>
          <TransactionsPage />
        </WorkspaceContext.Provider>
      )
    }
    const { user } = renderWithProviders(<LinkThenRuleChange />, { route: '/transactions', path: '/transactions' })
    await waitFor(() => expect(lastRange()).toEqual({ from: '2026-10-21', to: '2026-11-20' }))

    // The link asks for the very dates of the month under way.
    await user.click(screen.getByRole('button', { name: 'follow a link' }))
    await user.click(screen.getByRole('button', { name: 'change the rule' }))

    await waitFor(() => expect(screen.getByRole('button', { name: t('transactions.monthPrevious') })).toBeEnabled())
    expect(lastRange()).toEqual({ from: '2026-10-21', to: '2026-11-20' })
  })

  it('leaves dates picked by hand in place through later rule changes', async () => {
    const rule = { mode: 'first_working_day', day: null }
    const ruled = (start: string, end: string) => ({
      current: { id: 'ws-1', financial_month_mode: 'first_working_day' },
      isLoading: false,
      financialMonthTable: { rule, spans: [{ key: '2026-10', start, end }] },
    }) as unknown as ContextValue
    function RuleChanges() {
      const [value, setValue] = useState(day21)
      return (
        <WorkspaceContext.Provider value={value}>
          <button onClick={() => setValue(ruled('2026-10-01', '2026-11-01'))}>first change</button>
          <button onClick={() => setValue(ruled('2026-10-05', '2026-11-04'))}>second change</button>
          <TransactionsPage />
        </WorkspaceContext.Provider>
      )
    }
    const { user } = renderWithProviders(<RuleChanges />, { route: '/transactions', path: '/transactions' })
    await waitFor(() => expect(lastRange()).toEqual({ from: '2026-10-21', to: '2026-11-20' }))
    // Dates that happen to be the month a later rule puts today in.
    act(() => filterBar.pickDates('2026-10-01', '2026-11-01'))
    await waitFor(() => expect(lastRange()).toEqual({ from: '2026-10-01', to: '2026-11-01' }))

    await user.click(screen.getByRole('button', { name: 'first change' }))
    await user.click(screen.getByRole('button', { name: 'second change' }))

    expect(lastRange()).toEqual({ from: '2026-10-01', to: '2026-11-01' })
  })

  it('keeps a chosen range through a rule change that loads its spans', async () => {
    const rule = { mode: 'first_working_day', day: null }
    const workspace = { id: 'ws-1', financial_month_mode: 'first_working_day' }
    const pending = {
      current: workspace, isLoading: false, financialMonthPending: true, financialMonthTable: { rule, spans: [] },
    } as unknown as ContextValue
    // November starts on the 2nd, the 1st being a Sunday, so October runs a day long.
    const arrived = {
      current: workspace,
      isLoading: false,
      financialMonthTable: { rule, spans: [{ key: '2026-10', start: '2026-10-01', end: '2026-11-01' }] },
    } as unknown as ContextValue
    function RuleChange() {
      const [value, setValue] = useState(day21)
      return (
        <WorkspaceContext.Provider value={value}>
          <button onClick={() => setValue(pending)}>change the rule</button>
          <button onClick={() => setValue(arrived)}>spans arrive</button>
          <TransactionsPage />
        </WorkspaceContext.Provider>
      )
    }
    const route = '/transactions?view=calendar'
    window.history.replaceState(null, '', route)
    const { user } = renderWithProviders(<RuleChange />, { route, path: '/transactions' })
    // October, picked on the calendar: the same dates the loading rule falls back to.
    await user.click(await screen.findByRole('button', { name: t('transactions.monthPrevious') }))
    await user.click(screen.getByRole('button', { name: t('transactions.monthNext') }))
    await waitFor(() => expect(window.location.search).toContain('from=2026-10-01&to=2026-10-31'))

    const saved = () => JSON.stringify(Object.entries(localStorage))
    const chosen = saved()
    await user.click(screen.getByRole('button', { name: 'change the rule' }))
    // Still the dates that were picked, not "the current month".
    expect(saved()).toBe(chosen)
    await user.click(screen.getByRole('button', { name: 'spans arrive' }))

    expect(window.location.search).toContain('from=2026-10-01&to=2026-10-31')
  })
})
