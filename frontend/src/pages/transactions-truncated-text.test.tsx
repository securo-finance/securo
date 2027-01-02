/**
 * Long payee, description and Pocket names truncate inside their columns instead of
 * running over the next one, and a hint shows the full text, also to a viewer
 * who cannot open the row.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { screen } from '@testing-library/react'

import TransactionsPage from '@/pages/transactions'
import { renderWithProviders } from '@/test/utils'
import type { Transaction } from '@/types'

const api = vi.hoisted(() => ({
  transactions: { list: vi.fn(), update: vi.fn(), delete: vi.fn(), create: vi.fn() },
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

const longPayee = 'AMAZON EU S.A R.L., NIEDERLASSUNG DEUTSCHLAND'
const longDescription = '303-1588213-6475504 Amazon.de 2WRYV4HN1ZM7SIXM'

const purchase: Transaction = {
  id: 'tx-amazon', user_id: 'user-1', account_id: 'acc-1',
  description: longDescription,
  category_id: null, category: null,
  external_id: null, original_description: null, amount: 24.99, currency: 'BRL',
  date: '2026-10-08', type: 'debit', source: 'sync', status: 'posted',
  payee: null, payee_id: 'payee-1', payee_name: longPayee, notes: null,
  transfer_pair_id: null,
  transfer_counterpart: null,
  amount_primary: null, fx_rate_used: null, fx_fallback: false,
  installment_number: null, total_installments: null, installment_total_amount: null,
  installment_purchase_date: null, installment_series_id: null,
  bill_id: null, effective_bill_date: null, reporting_date_override: null,
  splits: [], is_ignored: false, exclude_from_pnl: false,
} as Transaction

beforeEach(() => {
  vi.clearAllMocks()
  // The payee column is off by default; turn it on as a user would.
  localStorage.setItem(
    'securo.transactions.columns.order',
    JSON.stringify(['date', 'description', 'category', 'payee', 'amount']),
  )
  vi.setSystemTime(new Date('2026-10-20T12:00:00'))
  api.transactions.list.mockResolvedValue({ items: [purchase], total: 1, page: 1, limit: 50 })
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
})

afterEach(() => {
  localStorage.clear()
})

describe('the Pocket badge', () => {
  const longPocket = 'Emergency fund for the whole family and the house renovation'

  it('truncates a long name inside the description column and shows it in full in a hint', async () => {
    api.transactions.list.mockResolvedValue({
      items: [{
        ...purchase,
        goal_allocations: [{
          id: 'alloc-1', goal_id: 'goal-1', goal_name: longPocket, transaction_id: purchase.id,
          amount: 24.99, source: 'transaction', created_at: '', updated_at: '',
        }],
      }],
      total: 1, page: 1, limit: 50,
    })
    const { user } = renderWithProviders(<TransactionsPage />, { route: '/transactions', path: '/transactions' })

    const badge = await screen.findByRole('link', { name: longPocket })
    expect(badge.className).toContain('max-w-full')
    expect(screen.getByText(longPocket).className).toContain('truncate')

    await user.hover(badge)
    expect(await screen.findByRole('tooltip')).toHaveTextContent(longPocket)
  })
})

describe('the payee cell', () => {
  it('truncates a long name inside its column', async () => {
    renderWithProviders(<TransactionsPage />, { route: '/transactions', path: '/transactions' })

    const payee = await screen.findByTestId('transaction-payee')
    expect(payee).toHaveTextContent(longPayee)
    // jsdom has no layout: the cell is capped at the column width and the
    // name truncates within it, so nothing can widen the row past the column.
    expect(payee.className).toContain('truncate')
    expect(payee.closest('td')!.className).toContain('max-w-0')
  })

  it('shows the full name in a hint, also from the keyboard', async () => {
    const { user } = renderWithProviders(<TransactionsPage />, { route: '/transactions', path: '/transactions' })

    const payee = await screen.findByTestId('transaction-payee')
    await user.tab()
    while (document.activeElement !== payee) await user.tab()

    expect(await screen.findByRole('tooltip')).toHaveTextContent(longPayee)
  })

  it('shows a long description in full in a hint, also from the keyboard', async () => {
    const { user } = renderWithProviders(<TransactionsPage />, { route: '/transactions', path: '/transactions' })

    const description = await screen.findByText(longDescription)
    expect(description.className).toContain('truncate')
    await user.tab()
    while (document.activeElement !== description) await user.tab()

    expect(await screen.findByRole('tooltip')).toHaveTextContent(longDescription)
  })
})
