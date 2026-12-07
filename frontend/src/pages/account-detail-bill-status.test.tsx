/** What a credit card's page says about the bill on screen: paid, partly paid,
 * processing or overdue. The rule itself is the backend's. */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor } from '@testing-library/react'

import AccountDetailPage from '@/pages/account-detail'
import { formatCurrency } from '@/lib/format'
import { renderWithProviders, t } from '@/test/utils'
import type { BillSettlement } from '@/types'

const api = vi.hoisted(() => ({
  accounts: { get: vi.fn(), bills: vi.fn(), summary: vi.fn(), list: vi.fn(), update: vi.fn() },
  transactions: { list: vi.fn(), update: vi.fn(), delete: vi.fn(), create: vi.fn() },
  dashboard: { projectedTransactions: vi.fn() },
  categories: { list: vi.fn() },
  categoryGroups: { list: vi.fn() },
}))
vi.mock('@/lib/api', () => api)
vi.mock('@/hooks/use-display-locale', () => ({ useDisplayLocale: () => 'en-US', useDisplayLocaleSettled: () => true, useDateLocale: () => 'en-US' }))
vi.mock('@/hooks/use-privacy-mode', () => ({
  usePrivacyMode: () => ({ mask: (value: string) => value, privacyMode: false, MASK: '***' }),
}))
vi.mock('@/contexts/auth-context', () => ({ useAuth: () => ({ user: { preferences: { currency_display: 'BRL' } } }) }))
vi.mock('@/contexts/workspace-context', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/contexts/workspace-context')>()),
  useWorkspace: () => ({ canWrite: true }),
}))

const brl = (value: number) => formatCurrency(value, 'BRL', 'en-US')

const open: BillSettlement = {
  due_date: '2026-05-10', total_amount: 280, currency: 'BRL', status: 'open',
  paid_amount: 0, pending_amount: 0, remaining_amount: 280, last_payment_date: null,
}

function renderCard(
  settlement: BillSettlement,
  { published = true, nextDue = '2026-05-10', earlier }: { published?: boolean; nextDue?: string; earlier?: BillSettlement } = {},
) {
  const account = {
    id: 'acc-1', name: 'Card', type: 'credit_card', currency: 'BRL', balance: -280, current_balance: -280,
    is_active: true, credit_limit: 5000, statement_close_day: 30, payment_due_day: 10,
    next_due_date: nextDue, current_bill: settlement,
  }
  api.accounts.get.mockResolvedValue(account)
  api.accounts.list.mockResolvedValue([account])
  api.accounts.bills.mockResolvedValue(
    published
      ? [...(earlier ? [earlier] : []), settlement].map((s) => ({
          id: `bill-${s.due_date}`, account_id: 'acc-1', external_id: s.due_date, due_date: s.due_date,
          total_amount: 280, currency: 'BRL', minimum_payment: null, settlement: s,
        }))
      : [],
  )
  return renderWithProviders(<AccountDetailPage />, { route: '/accounts/acc-1', path: '/accounts/:id' })
}

beforeEach(() => {
  vi.clearAllMocks()
  vi.setSystemTime(new Date('2026-05-08T12:00:00'))
  api.accounts.summary.mockResolvedValue({
    monthly_income: 0, monthly_expenses: 0, projected_income: 0, projected_expenses: 0,
  })
  api.transactions.list.mockResolvedValue({ items: [], total: 0 })
  api.dashboard.projectedTransactions.mockResolvedValue([])
  api.categories.list.mockResolvedValue([])
  api.categoryGroups.list.mockResolvedValue([])
})

describe('credit card bill status', () => {
  it('shows a paid bill as paid, with the amount and the date, and no due warning', async () => {
    renderCard({ ...open, status: 'paid', paid_amount: 280, remaining_amount: 0, last_payment_date: '2026-05-05' })

    // The header and the due date card.
    expect(await screen.findAllByText(t('accounts.billPaid'))).toHaveLength(2)
    expect(screen.getByText((text) => text.startsWith(`${brl(280)} paid on`))).toBeInTheDocument()
    expect(screen.queryByText(t('accounts.dueIn', { count: 2 }))).not.toBeInTheDocument()
  })

  it('shows how much of a partly paid bill is left, and still when it is due', async () => {
    renderCard({ ...open, status: 'partial', paid_amount: 100, remaining_amount: 180, last_payment_date: '2026-05-05' })

    expect(
      await screen.findByText(t('accounts.billPartlyPaid', { paid: brl(100), remaining: brl(180) })),
    ).toBeInTheDocument()
    expect(screen.getAllByText(t('accounts.dueIn', { count: 2 }))).toHaveLength(2)
  })

  it('shows a pending payment that covers the bill as processing', async () => {
    renderCard({ ...open, pending_amount: 280 })

    expect(await screen.findAllByText(t('accounts.billProcessing'))).toHaveLength(2)
    expect(screen.queryByText(t('accounts.dueIn', { count: 2 }))).not.toBeInTheDocument()
  })

  it('keeps an unpaid bill overdue after its due date', async () => {
    vi.setSystemTime(new Date('2026-05-12T12:00:00'))
    renderCard(open, { nextDue: '2026-06-10' })

    // The page opens on that bill, the one left to pay (issue #982).
    expect(await screen.findByText(t('accounts.overdue'))).toBeInTheDocument()
    expect(await screen.findByText(t('accounts.overdueDays', { count: 2 }))).toBeInTheDocument()
  })

  it('keeps what was paid of a past bill, without its countdown', async () => {
    vi.setSystemTime(new Date('2026-06-08T12:00:00'))
    const june = { ...open, due_date: '2026-06-10' }
    const may: BillSettlement = {
      ...open, status: 'partial', paid_amount: 100, remaining_amount: 180, last_payment_date: '2026-05-05',
    }
    const { user } = renderCard(june, { nextDue: '2026-06-10', earlier: may })

    await screen.findAllByText(t('accounts.dueIn', { count: 2 }))
    await user.click(await screen.findByTitle('Previous cycle'))
    expect(
      await screen.findByText(t('accounts.billPartlyPaid', { paid: brl(100), remaining: brl(180) })),
    ).toBeInTheDocument()
    expect(screen.queryByText(/overdue/i)).not.toBeInTheDocument()
  })

  it('reads the status from the card when no bill is published', async () => {
    const { user } = renderCard(
      { ...open, status: 'paid', paid_amount: 280, remaining_amount: 0, last_payment_date: '2026-05-05' },
      { published: false },
    )

    expect(await screen.findAllByText(t('accounts.billPaid'))).toHaveLength(2)
    // The next cycle is not the paid one: only the header still says it.
    await user.click(await screen.findByTitle('Next cycle'))
    await waitFor(() => expect(screen.getAllByText(t('accounts.billPaid'))).toHaveLength(1))
  })
})
