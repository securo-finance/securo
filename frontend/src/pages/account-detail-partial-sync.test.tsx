/** An account whose bank sent only part of the data says so where the
 * transactions would be, instead of an empty list with no reason. */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen } from '@testing-library/react'

import AccountDetailPage from '@/pages/account-detail'
import { renderWithProviders, t } from '@/test/utils'

const api = vi.hoisted(() => ({
  accounts: { get: vi.fn(), bills: vi.fn(), summary: vi.fn(), list: vi.fn(), update: vi.fn() },
  transactions: { list: vi.fn(), update: vi.fn(), delete: vi.fn(), create: vi.fn() },
  dashboard: { projectedTransactions: vi.fn() },
  categories: { list: vi.fn() },
  categoryGroups: { list: vi.fn() },
  connections: { list: vi.fn() },
}))
vi.mock('@/lib/api', () => api)
vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => 'en-US',
  useDisplayLocaleSettled: () => true,
  useDateLocale: () => 'en-US',
}))
vi.mock('@/hooks/use-privacy-mode', () => ({
  usePrivacyMode: () => ({ mask: (value: string) => value, privacyMode: false, MASK: '***' }),
}))
vi.mock('@/contexts/auth-context', () => ({ useAuth: () => ({ user: { preferences: { currency_display: 'BRL' } } }) }))
vi.mock('@/contexts/workspace-context', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/contexts/workspace-context')>()),
  useWorkspace: () => ({ canWrite: true }),
}))

const account = {
  id: 'acc-1', name: 'Conta', type: 'checking', currency: 'BRL', balance: 10, current_balance: 10,
  is_active: true, connection_id: 'conn-1',
}

function connection(failure: { code: string; at: string; detail: string | null } | null) {
  return {
    id: 'conn-1', provider: 'pluggy', institution_name: 'Nubank', status: 'active',
    last_sync_at: '2026-11-20T12:00:00Z', last_sync_failure: failure, accounts: [],
  }
}

beforeEach(() => {
  vi.clearAllMocks()
  api.accounts.get.mockResolvedValue(account)
  api.accounts.list.mockResolvedValue([account])
  api.accounts.bills.mockResolvedValue([])
  api.accounts.summary.mockResolvedValue({
    monthly_income: 0, monthly_expenses: 0, projected_income: 0, projected_expenses: 0,
  })
  api.transactions.list.mockResolvedValue({ items: [], total: 0 })
  api.dashboard.projectedTransactions.mockResolvedValue([])
  api.categories.list.mockResolvedValue([])
  api.categoryGroups.list.mockResolvedValue([])
})

describe('empty account after a partial sync', () => {
  it('says the bank sent only part of the data', async () => {
    api.connections.list.mockResolvedValue([
      connection({ code: 'partial_sync', at: '2026-12-14T09:30:00Z', detail: '004,CC_007' }),
    ])
    renderWithProviders(<AccountDetailPage />, { route: '/accounts/acc-1', path: '/accounts/:id' })

    expect(await screen.findByTestId('partial-sync-note')).toHaveTextContent(t('accounts.syncFailure.partial_sync'))
    expect(screen.getByText(t('accounts.noTransactions'))).toBeInTheDocument()
  })

  it('still says so when only the opening balance row is there', async () => {
    api.transactions.list.mockResolvedValue({
      items: [{
        id: 'tx-open', account_id: 'acc-1', description: 'Opening balance', amount: 10, currency: 'BRL',
        date: '2026-12-14', type: 'credit', source: 'opening_balance', status: 'posted',
      }],
      total: 1,
    })
    api.connections.list.mockResolvedValue([
      connection({ code: 'partial_sync', at: '2026-12-14T09:30:00Z', detail: '004' }),
    ])
    renderWithProviders(<AccountDetailPage />, { route: '/accounts/acc-1', path: '/accounts/:id' })

    expect(await screen.findByTestId('partial-sync-note')).toHaveTextContent(t('accounts.syncFailure.partial_sync'))
    await vi.waitFor(() => expect(screen.queryByText(t('accounts.noTransactions'))).not.toBeInTheDocument())
  })

  it('stays quiet when the last sync brought everything', async () => {
    api.connections.list.mockResolvedValue([connection(null)])
    renderWithProviders(<AccountDetailPage />, { route: '/accounts/acc-1', path: '/accounts/:id' })

    expect(await screen.findByText(t('accounts.noTransactions'))).toBeInTheDocument()
    await vi.waitFor(() => expect(api.connections.list).toHaveBeenCalled())
    expect(screen.queryByTestId('partial-sync-note')).not.toBeInTheDocument()
  })
})
