/**
 * On a managed instance a module can be off, and its routes then answer 404.
 * The transactions list reads payees, groups and recurring items for its
 * filters and badges, so each is asked for only when its module is on, and
 * the selection's add-to-group and create-rule actions need theirs.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, screen, waitFor } from '@testing-library/react'

import TransactionsPage from '@/pages/transactions'
import type { ModuleId } from '@/lib/modules'
import { renderWithProviders, t } from '@/test/utils'
import type { Transaction } from '@/types'

const api = vi.hoisted(() => ({
  transactions: { list: vi.fn(), update: vi.fn(), delete: vi.fn(), create: vi.fn(), bulkFlag: vi.fn() },
  categories: { list: vi.fn(), listIncludingHidden: vi.fn() },
  categoryGroups: { list: vi.fn() },
  accounts: {
    get: vi.fn(), list: vi.fn(), bills: vi.fn(), summary: vi.fn(),
    update: vi.fn(), runningBalance: vi.fn(), linkedCards: vi.fn(),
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

const modules = vi.hoisted(() => ({ off: [] as string[] }))

vi.mock('@/lib/api', () => api)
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
  return {
    ...actual,
    useWorkspace: () => ({ canWrite: true, hasModule: (id: ModuleId) => !modules.off.includes(id) }),
  }
})
vi.mock('@/contexts/collection-filter-context', () => ({
  useCollectionFilter: () => ({
    collections: [], activeCollectionId: null, activeCollection: null,
    setActiveCollectionId: () => {}, activeAccountIds: null, activeWalletIds: null,
  }),
}))

const ROW = {
  id: 'tx-1', user_id: 'user-1', account_id: 'acc-1', description: 'Bakery',
  category_id: null, category: null, external_id: null, original_description: null,
  amount: 42, currency: 'BRL', date: '2026-10-08', type: 'debit', source: 'manual',
  status: 'posted', payee: null, payee_id: null, payee_name: null, notes: null,
  transfer_pair_id: null, transfer_counterpart: null, amount_primary: null,
  fx_rate_used: null, fx_fallback: false, installment_number: null,
  total_installments: null, installment_total_amount: null,
  installment_purchase_date: null, installment_series_id: null, bill_id: null,
  effective_bill_date: null, reporting_date_override: null, splits: [],
  is_ignored: false, exclude_from_pnl: false, is_flagged: false, is_paid: true,
} as unknown as Transaction

beforeEach(() => {
  vi.clearAllMocks()
  modules.off = []
  api.transactions.list.mockResolvedValue({ items: [ROW], total: 1, page: 1, limit: 50 })
  api.categories.list.mockResolvedValue([])
  api.categories.listIncludingHidden.mockResolvedValue([])
  api.categoryGroups.list.mockResolvedValue([])
  api.accounts.list.mockResolvedValue([])
  api.accounts.linkedCards.mockResolvedValue([])
  api.recurring.list.mockResolvedValue([])
  api.payees.list.mockResolvedValue([])
  api.admin.accountingMode.mockResolvedValue(false)
  api.groups.list.mockResolvedValue([])
  api.groups.get.mockResolvedValue({ id: 'group-1', name: 'Trip' })
  api.reconciliation.suggestions.mockResolvedValue([])
  api.currencies.list.mockResolvedValue([])
  api.settings.attachments.mockResolvedValue(false)
})

describe('transactions with modules off', () => {
  it('reads payees, groups and recurring items when their modules are on', async () => {
    renderWithProviders(<TransactionsPage />, { route: '/transactions?group_id=group-1', path: '/transactions' })

    await screen.findByText('Bakery')
    await waitFor(() => expect(api.payees.list).toHaveBeenCalled())
    expect(api.groups.list).toHaveBeenCalled()
    expect(api.groups.get).toHaveBeenCalledWith('group-1')
    expect(api.recurring.list).toHaveBeenCalled()
  })

  it('asks nothing of a module that is off', async () => {
    modules.off = ['payees', 'split_groups', 'recurring']
    renderWithProviders(<TransactionsPage />, { route: '/transactions?group_id=group-1', path: '/transactions' })

    await screen.findByText('Bakery')
    expect(api.payees.list).not.toHaveBeenCalled()
    expect(api.groups.list).not.toHaveBeenCalled()
    expect(api.groups.get).not.toHaveBeenCalled()
    expect(api.recurring.list).not.toHaveBeenCalled()
  })

  // Adding to a group and creating a rule go through those modules' routes.
  it('offers add to group and create rule on a selection when the modules are on', async () => {
    renderWithProviders(<TransactionsPage />, { route: '/transactions', path: '/transactions' })

    await screen.findByText('Bakery')
    fireEvent.click(screen.getAllByRole('checkbox')[1])
    await screen.findByText('selected')
    expect(screen.getByRole('button', { name: t('transactions.addToGroup') })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: t('transactions.createRule') })).toBeInTheDocument()
  })

  it('leaves them out when groups and rules are off', async () => {
    modules.off = ['split_groups', 'rules']
    renderWithProviders(<TransactionsPage />, { route: '/transactions', path: '/transactions' })

    await screen.findByText('Bakery')
    fireEvent.click(screen.getAllByRole('checkbox')[1])
    await screen.findByText('selected')
    expect(screen.queryByRole('button', { name: t('transactions.addToGroup') })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: t('transactions.createRule') })).not.toBeInTheDocument()
  })

  // "Make recurring" saves through the recurring routes.
  it('offers make recurring on a row when the recurring module is on', async () => {
    renderWithProviders(<TransactionsPage />, { route: '/transactions', path: '/transactions' })

    fireEvent.contextMenu(await screen.findByText('Bakery'))
    expect(await screen.findByText(t('transactions.makeRecurring'))).toBeInTheDocument()
  })

  it('leaves make recurring out when the recurring module is off', async () => {
    modules.off = ['recurring']
    renderWithProviders(<TransactionsPage />, { route: '/transactions', path: '/transactions' })

    fireEvent.contextMenu(await screen.findByText('Bakery'))
    // The menu is open: its delete item is drawn.
    expect(await screen.findByRole('menuitem', { name: t('common.delete') })).toBeInTheDocument()
    expect(screen.queryByText(t('transactions.makeRecurring'))).not.toBeInTheDocument()
  })
})
