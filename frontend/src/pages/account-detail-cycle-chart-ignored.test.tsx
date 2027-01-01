/**
 * The credit card "Cycle spending" cumulative chart excludes ignored rows and
 * rows in ignored categories, matching the backend summary, while keeping
 * those rows visible in the ledger so the user can inspect or un-ignore them.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor } from '@testing-library/react'

import AccountDetailPage from '@/pages/account-detail'
import { renderWithProviders } from '@/test/utils'
import type { Category, Transaction } from '@/types'

const api = vi.hoisted(() => ({
  accounts: {
    get: vi.fn(),
    bills: vi.fn(),
    summary: vi.fn(),
    list: vi.fn(),
    update: vi.fn(),
    runningBalance: vi.fn(),
    linkedCards: vi.fn(),
  },
  transactions: { list: vi.fn(), update: vi.fn(), delete: vi.fn(), create: vi.fn() },
  dashboard: { projectedTransactions: vi.fn() },
  categories: { list: vi.fn() },
  categoryGroups: { list: vi.fn() },
}))

vi.mock('@/lib/api', () => ({
  accounts: api.accounts,
  transactions: api.transactions,
  dashboard: api.dashboard,
  categories: api.categories,
  categoryGroups: api.categoryGroups,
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
  useAuth: () => ({ user: { preferences: { currency_display: 'USD' } } }),
}))
vi.mock('@/contexts/workspace-context', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/contexts/workspace-context')>()),
  useWorkspace: () => ({ canWrite: true }),
}))

const card = {
  id: 'acc-1',
  name: 'Example Card',
  type: 'credit_card',
  currency: 'USD',
  balance: -200,
  is_active: true,
  credit_limit: 25000,
  statement_close_day: 25,
  payment_due_day: 5,
}

const ignoredCategory: Category = {
  id: 'cat-ignored',
  user_id: 'user-1',
  group_id: null,
  name: 'Ignored Adjustment',
  icon: 'eye-off',
  color: '#6b7280',
  is_system: false,
  is_hidden: false,
  treat_as_transfer: false,
  is_ignored: true,
}

function tx(overrides: Partial<Transaction> & Pick<Transaction, 'id' | 'description' | 'amount' | 'date'>): Transaction {
  return {
    user_id: 'user-1',
    account_id: 'acc-1',
    category_id: null,
    category: null,
    external_id: null,
    original_description: null,
    currency: 'USD',
    type: 'debit',
    source: 'manual',
    status: 'posted',
    payee: null,
    payee_id: null,
    payee_name: null,
    notes: null,
    transfer_pair_id: null,
    amount_primary: null,
    fx_rate_used: null,
    fx_fallback: false,
    installment_number: null,
    total_installments: null,
    installment_total_amount: null,
    installment_purchase_date: null,
    installment_series_id: null,
    bill_id: null,
    effective_bill_date: null,
    reporting_date_override: null,
    splits: [],
    is_ignored: false,
    running_balance: -200,
    running_balance_primary: null,
    ...overrides,
  }
}

async function renderPage() {
  return renderWithProviders(<AccountDetailPage />, {
    route: '/accounts/acc-1',
    path: '/accounts/:id',
  })
}

beforeEach(() => {
  vi.clearAllMocks()
  vi.setSystemTime(new Date('2026-09-15T12:00:00'))
  api.accounts.get.mockResolvedValue(card)
  api.accounts.bills.mockResolvedValue([])
  api.accounts.list.mockResolvedValue([card])
  api.accounts.linkedCards.mockResolvedValue([])
  api.accounts.summary.mockResolvedValue({
    opening_balance: 0,
    current_balance: -200,
    monthly_income: 0,
    monthly_expenses: 200,
    projected_income: 0,
    projected_expenses: 200,
  })
  api.dashboard.projectedTransactions.mockResolvedValue([])
  api.categories.list.mockResolvedValue([ignoredCategory])
  api.categoryGroups.list.mockResolvedValue([])
  api.accounts.runningBalance.mockResolvedValue([])
})

describe('credit card cycle spending chart with ignored transactions', () => {
  it('excludes ignored rows and ignored categories from the open cycle chart while keeping them in the list', async () => {
    const items = [
      tx({ id: 'tx-normal', description: 'Coffee shop', amount: 200, date: '2026-09-10' }),
      tx({ id: 'tx-ignored', description: 'Statement rollover', amount: 10000, date: '2026-09-08', is_ignored: true }),
      tx({
        id: 'tx-ignored-embedded-cat',
        description: 'Category adjustment',
        amount: 5000,
        date: '2026-09-06',
        category_id: ignoredCategory.id,
        category: ignoredCategory,
      }),
      tx({
        id: 'tx-ignored-cat-id',
        description: 'Deferred adjustment',
        amount: 4000,
        date: '2026-09-04',
        category_id: ignoredCategory.id,
        category: null,
      }),
    ]
    api.transactions.list.mockResolvedValue({ items, total: items.length })

    await renderPage()

    expect(await screen.findByText('Coffee shop')).toBeVisible()
    expect(screen.getByText('Statement rollover')).toBeVisible()
    expect(screen.getByText('Category adjustment')).toBeVisible()
    expect(screen.getByText('Deferred adjustment')).toBeVisible()
    expect(screen.getByText('Ignored')).toBeVisible()

    // The cumulative chart must only reflect the $200 normal debit.
    await waitFor(() => expect(screen.getByText('$200')).toBeInTheDocument())
    expect(screen.queryByText(/\$\d+(\.\d+)?K/)).not.toBeInTheDocument()

    // The cycle query must stay unfiltered so ignored rows remain visible in the ledger.
    expect(api.transactions.list).toHaveBeenCalledWith(expect.not.objectContaining({
      exclude_ignored: true,
    }))
  })

  it('shows the empty cycle state when all open cycle debits are ignored', async () => {
    const items = [
      tx({ id: 'tx-only-ignored', description: 'Statement rollover', amount: 3500, date: '2026-09-08', is_ignored: true }),
    ]
    api.transactions.list.mockResolvedValue({ items, total: items.length })

    await renderPage()

    expect(await screen.findByText('Statement rollover')).toBeVisible()
    expect(await screen.findByText('No charges yet this cycle')).toBeVisible()
    expect(screen.queryByText(/\$\d+(\.\d+)?K/)).not.toBeInTheDocument()
  })

  it('excludes ignored debits on a published bill cycle chart while keeping them in the list', async () => {
    const bill = {
      id: 'bill-oct',
      account_id: 'acc-1',
      external_id: 'oct',
      due_date: '2026-10-05',
      total_amount: 400,
      currency: 'USD',
      minimum_payment: null,
    }
    api.accounts.bills.mockResolvedValue([bill])
    api.accounts.summary.mockResolvedValue({
      opening_balance: 0,
      current_balance: -400,
      monthly_income: 0,
      monthly_expenses: 400,
      projected_income: 0,
      projected_expenses: 400,
    })
    const items = [
      tx({ id: 'tx-normal', description: 'Grocery store', amount: 400, date: '2026-09-12', bill_id: bill.id }),
      tx({ id: 'tx-ignored', description: 'Statement rollover', amount: 8000, date: '2026-09-02', bill_id: bill.id, is_ignored: true }),
    ]
    api.transactions.list.mockResolvedValue({ items, total: items.length })

    await renderPage()

    expect(await screen.findByText('Grocery store')).toBeVisible()
    expect(screen.getByText('Statement rollover')).toBeVisible()
    await waitFor(() => expect(screen.getByText('$400')).toBeInTheDocument())
    expect(screen.queryByText(/\$\d+(\.\d+)?K/)).not.toBeInTheDocument()
  })

  it('shows no data available when all debits on a published bill are ignored', async () => {
    const bill = {
      id: 'bill-oct',
      account_id: 'acc-1',
      external_id: 'oct',
      due_date: '2026-10-05',
      total_amount: 0,
      currency: 'USD',
      minimum_payment: null,
    }
    api.accounts.bills.mockResolvedValue([bill])
    api.accounts.summary.mockResolvedValue({
      opening_balance: 0,
      current_balance: 0,
      monthly_income: 0,
      monthly_expenses: 0,
      projected_income: 0,
      projected_expenses: 0,
    })
    const items = [
      tx({ id: 'tx-only-ignored', description: 'Statement rollover', amount: 8000, date: '2026-09-02', bill_id: bill.id, is_ignored: true }),
    ]
    api.transactions.list.mockResolvedValue({ items, total: items.length })

    await renderPage()

    expect(await screen.findByText('Statement rollover')).toBeVisible()
    expect(await screen.findByText('No data available')).toBeVisible()
    expect(screen.queryByText(/\$\d+(\.\d+)?K/)).not.toBeInTheDocument()
  })
})
