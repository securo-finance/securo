import { screen } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import AccountDetailPage from '@/pages/account-detail'
import { renderWithProviders, t } from '@/test/utils'

const api = vi.hoisted(() => ({
  accounts: { get: vi.fn(), bills: vi.fn(), summary: vi.fn(), list: vi.fn(), runningBalance: vi.fn() },
  transactions: { list: vi.fn() },
  dashboard: { projectedTransactions: vi.fn() },
  categories: { list: vi.fn() },
  categoryGroups: { list: vi.fn() },
  groups: { list: vi.fn() },
  // The day titles ask for the workspace's day.
  timezones: { list: vi.fn() },
}))

const env = vi.hoisted(() => ({ mobile: true, groupsOn: true }))

vi.mock('@/lib/api', () => api)
vi.mock('@/hooks/use-mobile', () => ({ useIsMobile: () => env.mobile }))
vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => 'en-US',
  useDisplayLocaleSettled: () => true,
  useDateLocale: () => 'en-US',
}))
vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { preferences: { currency_display: 'BRL' } } }),
}))
// The day titles read the context itself, so only the hook is replaced.
vi.mock('@/contexts/workspace-context', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/contexts/workspace-context')>(),
  useWorkspace: () => ({ canWrite: true, hasModule: (key: string) => key !== 'split_groups' || env.groupsOn }),
}))

const row = {
  account_id: 'acc-1', amount: 30, currency: 'BRL', date: '2026-10-05', source: 'manual',
  status: 'posted', splits: [],
}

describe('account detail: group tags on a phone', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    Object.assign(env, { mobile: true, groupsOn: true })
    api.accounts.get.mockResolvedValue({
      id: 'acc-1', name: 'Cash', type: 'checking', currency: 'BRL', balance: 300,
      current_balance: 300, connection_id: null, is_closed: false,
    })
    api.accounts.list.mockResolvedValue([])
    api.accounts.bills.mockResolvedValue([])
    api.accounts.summary.mockResolvedValue({
      opening_balance: 0, current_balance: 300, monthly_income: 0, monthly_expenses: 0,
      projected_income: 0, projected_expenses: 0,
    })
    api.accounts.runningBalance.mockResolvedValue([])
    api.dashboard.projectedTransactions.mockResolvedValue([])
    api.categories.list.mockResolvedValue([])
    api.categoryGroups.list.mockResolvedValue([])
    api.timezones.list.mockResolvedValue({ default: 'UTC', timezones: ['UTC'] })
    api.groups.list.mockResolvedValue([{ id: 'g-1', name: 'Flat' }, { id: 'g-2', name: 'Bed & Board' }])
    api.transactions.list.mockResolvedValue({
      items: [
        { ...row, id: 'tx-1', type: 'debit', description: 'GROCERIES', group_id: 'g-1' },
        {
          ...row, id: 'tx-2', type: 'credit', description: 'PAYBACK',
          settled_by: [{ id: 's-1', group_id: 'g-2', from_member_id: 'm-1', amount: 30 }],
        },
      ],
      total: 2,
    })
  })

  it('names the group of a split and the group that paid back', async () => {
    renderWithProviders(<AccountDetailPage />, { route: '/accounts/acc-1', path: '/accounts/:id' })

    expect(await screen.findByText('Flat')).toBeInTheDocument()
    expect(
      screen.getByLabelText(t('splitGroups.settlementFromGroup', { group: 'Bed & Board' })),
    ).toHaveTextContent('Bed & Board')
  })

  it.each([
    ['in the desktop table', { mobile: false }],
    ['with the module off', { groupsOn: false }],
  ])('does not ask for the groups %s', async (_, change) => {
    Object.assign(env, change)
    renderWithProviders(<AccountDetailPage />, { route: '/accounts/acc-1', path: '/accounts/:id' })

    expect(await screen.findByText('GROCERIES')).toBeInTheDocument()
    expect(api.groups.list).not.toHaveBeenCalled()
  })
})
