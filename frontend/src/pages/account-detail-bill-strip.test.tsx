/**
 * The bill strip above a credit card's transactions keeps one bar per month,
 * including a month the provider never sent a bill for (issue #2041).
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor } from '@testing-library/react'

import AccountDetailPage from '@/pages/account-detail'
import { renderWithProviders } from '@/test/utils'

const api = vi.hoisted(() => ({
  accounts: {
    get: vi.fn(),
    bills: vi.fn(),
    summary: vi.fn(),
    list: vi.fn(),
    update: vi.fn(),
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

vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => 'en-US',
  useDisplayLocaleSettled: () => true,
  useDateLocale: () => 'en-US',
}))

vi.mock('@/hooks/use-privacy-mode', () => ({
  usePrivacyMode: () => ({ mask: (value: string) => value, privacyMode: false, MASK: '***' }),
}))

vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { preferences: { currency_display: 'BRL' } } }),
}))

vi.mock('@/contexts/workspace-context', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/contexts/workspace-context')>()),
  useWorkspace: () => ({ canWrite: true }),
}))

// Closes on the 30th, bills due on the 10th.
const account = {
  id: 'acc-1',
  name: 'Card',
  type: 'credit_card',
  currency: 'BRL',
  balance: -280,
  is_active: true,
  credit_limit: 5000,
  statement_close_day: 30,
  payment_due_day: 10,
}

const bill = (id: string, due_date: string, total_amount: number) => ({
  id, account_id: 'acc-1', external_id: id, due_date, total_amount, currency: 'BRL', minimum_payment: null,
})

beforeEach(() => {
  vi.clearAllMocks()
  vi.setSystemTime(new Date('2026-07-20T12:00:00'))
  api.accounts.get.mockResolvedValue(account)
  api.accounts.list.mockResolvedValue([account])
  api.accounts.summary.mockResolvedValue({
    monthly_income: 0, monthly_expenses: 0, projected_income: 0, projected_expenses: 0,
  })
  api.transactions.list.mockResolvedValue({ items: [], total: 0 })
  api.dashboard.projectedTransactions.mockResolvedValue([])
  api.categories.list.mockResolvedValue([])
  api.categoryGroups.list.mockResolvedValue([])
})

async function renderPage() {
  renderWithProviders(<AccountDetailPage />, { route: '/accounts/acc-1', path: '/accounts/:id' })
  await waitFor(() => expect(api.transactions.list).toHaveBeenCalled())
}

function summaryWindows() {
  return api.accounts.summary.mock.calls.map(([, from, to]) => `${from}..${to}`)
}

describe('credit card bill strip', () => {
  it('keeps a "no bill" bar for a month the provider sent no bill for', async () => {
    // April's and July's bills are published; May's and June's never came.
    api.accounts.bills.mockResolvedValue([
      bill('bill-apr', '2026-04-10', 125),
      bill('bill-jul', '2026-07-10', 280),
    ])
    await renderPage()

    // Before the fix the strip went straight from Apr 2026 to Jul 2026.
    const missing = await screen.findAllByTestId('bill-strip-missing-month')
    expect(missing.map((bar) => bar.textContent)).toEqual(['May 2026No bill', 'Jun 2026No bill'])
    // A month with no bill has nothing to sum, so the page does not ask.
    expect(summaryWindows()).not.toContain('2026-05-01..2026-05-01')
    expect(summaryWindows()).not.toContain('2026-06-01..2026-06-01')
  })

  it('adds no "no bill" bar when the bills come every month', async () => {
    api.accounts.bills.mockResolvedValue([
      bill('bill-jun', '2026-06-10', 125),
      bill('bill-jul', '2026-07-10', 280),
    ])
    await renderPage()

    await screen.findAllByText(/Jul 2026/)
    expect(screen.queryByTestId('bill-strip-missing-month')).not.toBeInTheDocument()
  })

  it('adds no "no bill" bar when a due date moves into the next month', async () => {
    // Due on the 31st: 31/10/2026 is a Saturday and 02/11 a holiday, so the
    // October bill is due on 03/11, next to November's on 30/11.
    vi.setSystemTime(new Date('2026-12-10T12:00:00'))
    api.accounts.get.mockResolvedValue({ ...account, statement_close_day: 24, payment_due_day: 31 })
    api.accounts.bills.mockResolvedValue([
      bill('bill-sep', '2026-09-30', 100),
      bill('bill-oct', '2026-11-03', 110),
      bill('bill-nov', '2026-11-30', 120),
    ])
    await renderPage()

    await screen.findAllByText(/Nov 2026/)
    expect(screen.queryByTestId('bill-strip-missing-month')).not.toBeInTheDocument()
  })
})
