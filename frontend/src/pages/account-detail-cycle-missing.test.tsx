/**
 * A card with no close day and no bill has no cycle to show: the page used to
 * fall back to "last month until today" and present it as the bill.
 */
import { describe, expect, it, vi } from 'vitest'
import { screen } from '@testing-library/react'

import AccountDetailPage from '@/pages/account-detail'
import { renderWithProviders, t } from '@/test/utils'

const api = vi.hoisted(() => ({
  accounts: {
    get: vi.fn(),
    bills: vi.fn(),
    summary: vi.fn(),
    list: vi.fn(),
    update: vi.fn(),
    runningBalance: vi.fn(),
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
const privacy = vi.hoisted(() => ({ on: false }))
vi.mock('@/hooks/use-privacy-mode', () => ({
  usePrivacyMode: () => ({ mask: (value: string) => (privacy.on ? '***' : value), privacyMode: privacy.on, MASK: '***' }),
}))
vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { preferences: { currency_display: 'BRL' } } }),
}))
vi.mock('@/contexts/workspace-context', () => ({
  useWorkspace: () => ({ canWrite: true }),
}))

const base = {
  id: 'acc-1', name: 'Card', type: 'credit_card', currency: 'BRL',
  balance: -60, is_active: true, credit_limit: 100, available_credit: 40,
  payment_due_day: 10,
}

function setup(card: typeof base & { statement_close_day: number | null }, bills: unknown[] = []) {
  vi.clearAllMocks()
  vi.setSystemTime(new Date('2026-12-15T12:00:00'))
  api.accounts.get.mockResolvedValue(card)
  api.accounts.bills.mockResolvedValue(bills)
  api.accounts.list.mockResolvedValue([card])
  api.accounts.summary.mockResolvedValue({
    opening_balance: 0, current_balance: -60, monthly_income: 0, monthly_expenses: 20,
    projected_income: 0, projected_expenses: 20,
  })
  api.transactions.list.mockResolvedValue({ items: [], total: 0 })
  api.dashboard.projectedTransactions.mockResolvedValue([])
  api.categories.list.mockResolvedValue([])
  api.categoryGroups.list.mockResolvedValue([])
  api.accounts.runningBalance.mockResolvedValue([])
  renderWithProviders(<AccountDetailPage />, { route: '/accounts/acc-1', path: '/accounts/:id' })
}

describe('a credit card without a close day', () => {
  it('asks for the close day instead of showing a made-up cycle', async () => {
    setup({ ...base, statement_close_day: null })

    expect(await screen.findByText(t('accounts.cycleMissingHint'))).toBeInTheDocument()
    expect(screen.queryByText(t('accounts.cycleSpending'))).not.toBeInTheDocument()
  })

  it('shows the cycle once the close day is set', async () => {
    setup({ ...base, statement_close_day: 30 })

    expect((await screen.findAllByText(t('accounts.cycleSpending'))).length).toBeGreaterThan(0)
    expect(screen.queryByText(t('accounts.cycleMissingHint'))).not.toBeInTheDocument()
  })

  it('keeps the cycle for a card that has bills, even when none is active for today', async () => {
    const bill = (due_date: string) => ({ id: due_date, due_date, settlement: null })
    setup({ ...base, statement_close_day: null }, [bill('2026-10-10'), bill('2026-11-10')])

    expect((await screen.findAllByText(t('accounts.cycleSpending'))).length).toBeGreaterThan(0)
    expect(screen.queryByText(t('accounts.cycleMissingHint'))).not.toBeInTheDocument()
  })
})
