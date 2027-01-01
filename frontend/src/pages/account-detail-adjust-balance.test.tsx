import { fireEvent, screen } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import AccountDetailPage from '@/pages/account-detail'
import { renderWithProviders, t } from '@/test/utils'

const api = vi.hoisted(() => ({
  accounts: { get: vi.fn(), bills: vi.fn(), summary: vi.fn(), list: vi.fn(), runningBalance: vi.fn() },
  transactions: { list: vi.fn() },
  dashboard: { projectedTransactions: vi.fn() },
  categories: { list: vi.fn() },
  categoryGroups: { list: vi.fn() },
}))
const workspace = vi.hoisted(() => ({ canWrite: true }))

vi.mock('@/lib/api', () => api)
vi.mock('@/hooks/use-mobile', () => ({ useIsMobile: () => false }))
vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => 'en-US',
  useDisplayLocaleSettled: () => true,
  useDateLocale: () => 'en-US',
}))
vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { preferences: { currency_display: 'BRL' } } }),
}))
vi.mock('@/contexts/workspace-context', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/contexts/workspace-context')>()),
  useWorkspace: () => workspace,
}))

const account = {
  id: 'acc-1', name: 'Cash', type: 'checking', currency: 'BRL', balance: 300,
  current_balance: 300, connection_id: null, is_closed: false,
}

function renderPage(overrides: Record<string, unknown> = {}) {
  api.accounts.get.mockResolvedValue({ ...account, ...overrides })
  renderWithProviders(<AccountDetailPage />, { route: '/accounts/acc-1', path: '/accounts/:id' })
  return screen.findByRole('heading', { name: 'Cash' })
}

const button = () => screen.queryByRole('button', { name: t('accounts.adjustBalance') })

beforeEach(() => {
  vi.clearAllMocks()
  workspace.canWrite = true
  api.accounts.list.mockResolvedValue([])
  api.accounts.bills.mockResolvedValue([])
  api.accounts.summary.mockResolvedValue({
    opening_balance: 0, current_balance: 300, monthly_income: 0, monthly_expenses: 0,
    projected_income: 0, projected_expenses: 0,
  })
  api.accounts.runningBalance.mockResolvedValue([])
  api.transactions.list.mockResolvedValue({ items: [], total: 0 })
  api.dashboard.projectedTransactions.mockResolvedValue([])
  api.categories.list.mockResolvedValue([])
  api.categoryGroups.list.mockResolvedValue([])
})

describe('account detail: adjust balance', () => {
  it.each(['checking', 'credit_card'])('opens the dialog on a manual %s account', async (type) => {
    await renderPage({ type })

    fireEvent.click(button()!)

    expect(screen.getByRole('dialog', { name: t('accounts.adjustBalance') })).toBeInTheDocument()
  })

  it.each([
    ['a connected account', { connection_id: 'conn-1' }],
    ['a loan', { type: 'loan' }],
    ['a closed account', { is_closed: true }],
  ])('is not offered on %s', async (_, overrides) => {
    await renderPage(overrides)

    expect(button()).not.toBeInTheDocument()
  })

  it('is not offered to a viewer', async () => {
    workspace.canWrite = false
    await renderPage()

    expect(button()).not.toBeInTheDocument()
  })
})
