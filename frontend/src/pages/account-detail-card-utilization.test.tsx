/**
 * The limit usage bar of a credit card (#2214).
 *
 * It used to measure only the spending of the cycle being viewed, so a card
 * with R$20 in December and R$40 in January showed 20/100 on one cycle and
 * 40/100 on the other. The limit is taken by everything still owed, which
 * the API already returns as available_credit: the bar is limit minus that,
 * the same on every cycle.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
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
vi.mock('@/contexts/workspace-context', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/contexts/workspace-context')>()),
  useWorkspace: () => ({ canWrite: true }),
}))

// R$20 charged in the cycle on screen and R$40 in the next one: R$60 owed,
// R$40 of the R$100 limit still available.
const card = {
  id: 'acc-1', name: 'Card', type: 'credit_card', currency: 'BRL',
  balance: -60, is_active: true, credit_limit: 100, available_credit: 40,
  statement_close_day: 30, payment_due_day: 10,
}

beforeEach(() => {
  vi.clearAllMocks()
  vi.setSystemTime(new Date('2026-12-15T12:00:00'))
  api.accounts.get.mockResolvedValue(card)
  api.accounts.bills.mockResolvedValue([])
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
})

describe("a credit card's limit usage", () => {
  it('counts everything still owed on the card, not only the cycle on screen', async () => {
    renderWithProviders(<AccountDetailPage />, {
      route: '/accounts/acc-1',
      path: '/accounts/:id',
    })

    expect(await screen.findByText('60.0%')).toBeInTheDocument()
    expect(
      screen.getByText((_, el) => el?.tagName === 'P' && el.textContent === 'R$60.00 / R$100.00'),
    ).toBeInTheDocument()
    expect(screen.queryByText('20.0%')).not.toBeInTheDocument()
  })

  it('masks the utilization percentage in privacy mode', async () => {
    privacy.on = true
    try {
      renderWithProviders(<AccountDetailPage />, {
        route: '/accounts/acc-1',
        path: '/accounts/:id',
      })

      expect(await screen.findByText(t('accounts.utilization'))).toBeInTheDocument()
      expect(screen.queryByText('60.0%')).not.toBeInTheDocument()
    } finally {
      privacy.on = false
    }
  })
})
