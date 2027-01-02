import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor, within } from '@testing-library/react'

import AccountDetailPage from '@/pages/account-detail'
import type { ModuleId } from '@/lib/modules'
import { renderWithProviders, t } from '@/test/utils'

const api = vi.hoisted(() => ({
  accounts: { get: vi.fn(), bills: vi.fn(), summary: vi.fn(), list: vi.fn(), update: vi.fn() },
  transactions: { list: vi.fn(), update: vi.fn(), delete: vi.fn(), create: vi.fn() },
  dashboard: { projectedTransactions: vi.fn() },
  categories: { list: vi.fn() },
  categoryGroups: { list: vi.fn() },
  goals: { list: vi.fn() },
}))

const workspace = vi.hoisted(() => ({
  goalsEnabled: true,
}))

vi.mock('@/lib/api', () => ({
  accounts: api.accounts,
  transactions: api.transactions,
  dashboard: api.dashboard,
  categories: api.categories,
  categoryGroups: api.categoryGroups,
  goals: api.goals,
}))
vi.mock('@/hooks/use-mobile', () => ({ useIsMobile: () => false }))
vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => 'en-US',
  useDisplayLocaleSettled: () => true,
  useDateLocale: () => 'en-US',
}))
vi.mock('@/hooks/use-privacy-mode', () => ({
  usePrivacyMode: () => ({ mask: (value: string) => value, privacyMode: false, MASK: '•••••' }),
}))
vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { preferences: { currency_display: 'USD' } } }),
}))
vi.mock('@/contexts/workspace-context', () => ({
  useWorkspace: () => ({
    canWrite: true,
    hasModule: (id: ModuleId) => id !== 'goals' || workspace.goalsEnabled,
  }),
  useHasModule: () => (id: ModuleId) => id !== 'goals' || workspace.goalsEnabled,
}))

const account = {
  id: 'acc-1',
  name: 'Checking',
  type: 'checking',
  currency: 'USD',
  balance: 1000,
  current_balance: 1000,
  is_active: true,
}

const pocketGoal = {
  id: 'goal-1',
  name: 'Emergency',
  tracking_type: 'pocket',
  account_id: 'acc-1',
  currency: 'USD',
  current_amount: 300,
  target_amount: 1000,
  status: 'active',
}

beforeEach(() => {
  vi.clearAllMocks()
  workspace.goalsEnabled = true
  api.accounts.get.mockResolvedValue(account)
  api.accounts.list.mockResolvedValue([account])
  api.accounts.summary.mockResolvedValue({
    opening_balance: 1000,
    current_balance: 1000,
    monthly_income: 0,
    monthly_expenses: 0,
    projected_income: 0,
    projected_expenses: 0,
  })
  api.accounts.bills.mockResolvedValue([])
  api.transactions.list.mockResolvedValue({ items: [], total: 0 })
  api.dashboard.projectedTransactions.mockResolvedValue([])
  api.categories.list.mockResolvedValue([])
  api.categoryGroups.list.mockResolvedValue([])
  api.goals.list.mockResolvedValue([pocketGoal])
})

describe('AccountDetailPage goals module gating', () => {
  it('skips fetching /goals and hides pocket balances when the goals module is off', async () => {
    workspace.goalsEnabled = false
    renderWithProviders(<AccountDetailPage />, {
      route: '/accounts/acc-1',
      path: '/accounts/:id',
    })

    await screen.findByRole('heading', { name: 'Checking' })
    expect(api.goals.list).not.toHaveBeenCalled()
    expect(screen.queryByText(new RegExp(t('goals.reserved')))).not.toBeInTheDocument()
  })

  it('fetches /goals and shows pocket balances when the goals module is on', async () => {
    workspace.goalsEnabled = true
    renderWithProviders(<AccountDetailPage />, {
      route: '/accounts/acc-1',
      path: '/accounts/:id',
    })

    await screen.findByRole('heading', { name: 'Checking' })
    await waitFor(() => expect(api.goals.list).toHaveBeenCalled())
    expect(await screen.findByText(new RegExp(t('goals.reserved')))).toBeInTheDocument()
  })

  it('wraps the reserved and free lines instead of cutting their amounts', async () => {
    renderWithProviders(<AccountDetailPage />, {
      route: '/accounts/acc-1',
      path: '/accounts/:id',
    })

    for (const [label, amount] of [[t('goals.reserved'), '$300.00'], [t('goals.accountAvailable'), '$700.00']]) {
      const line = await screen.findByText(new RegExp(label))
      expect(line).toHaveTextContent(`${label}: ${amount}`)
      // jsdom has no layout: the line may wrap, and the amount moves as one piece.
      expect(line.className).not.toContain('truncate')
      expect(within(line).getByText(amount).className).toContain('whitespace-nowrap')
    }
  })
})
