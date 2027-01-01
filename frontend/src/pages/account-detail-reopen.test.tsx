import { describe, expect, it, vi } from 'vitest'
import { screen, waitFor } from '@testing-library/react'

import AccountDetailPage from '@/pages/account-detail'
import { renderWithProviders, t } from '@/test/utils'

const api = vi.hoisted(() => ({
  accounts: { get: vi.fn(), bills: vi.fn(), summary: vi.fn(), list: vi.fn(), reopen: vi.fn() },
  transactions: { list: vi.fn() },
  dashboard: { projectedTransactions: vi.fn() },
  categories: { list: vi.fn() },
  categoryGroups: { list: vi.fn() },
  connections: { list: vi.fn() },
}))
const toast = vi.hoisted(() => ({ success: vi.fn(), warning: vi.fn(), error: vi.fn() }))

vi.mock('@/lib/api', () => api)
vi.mock('sonner', () => ({ toast }))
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

describe('AccountDetailPage reopen closed account', () => {
  it('keeps the closed banner and shows the connection busy message', async () => {
    const account = {
      id: 'acc-1', name: 'Checking', type: 'checking', currency: 'BRL', balance: 10,
      current_balance: 10, is_closed: true, connection_id: 'conn-1',
    }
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
    api.connections.list.mockResolvedValue([])
    api.accounts.reopen.mockRejectedValue(Object.assign(new Error('Request failed'), {
      isAxiosError: true,
      response: { status: 409, data: { detail: { code: 'connection_busy' } } },
    }))

    const { user } = renderWithProviders(<AccountDetailPage />, {
      route: '/accounts/acc-1', path: '/accounts/:id',
    })
    await user.click(await screen.findByRole('button', { name: t('accounts.reopen') }))

    await waitFor(() => expect(toast.warning).toHaveBeenCalledWith(t('accounts.connectionBusy')))
    expect(api.accounts.reopen).toHaveBeenCalledWith(account.id)
    expect(toast.error).not.toHaveBeenCalled()
    expect(toast.success).not.toHaveBeenCalled()
    expect(screen.getByText(t('accounts.closedBanner'))).toBeInTheDocument()
    expect(screen.getByRole('button', { name: t('accounts.reopen') })).toBeEnabled()
  })
})
