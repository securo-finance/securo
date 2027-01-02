import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor } from '@testing-library/react'

import {
  AgingWidget,
  AssistantWidget,
  CardSubscriptionsWidget,
  FlaggedWidget,
  InvoicesDueWidget,
  InvoiceTotalsWidget,
  RecurringRevenueWidget,
  CreditCardsWidget,
  MonthResultWidget,
  PluginWidget,
  SpendingDistributionWidget,
  SpendingPaceWidget,
  UpcomingWidget,
  type DashboardScope,
} from '@/components/dashboard-widgets'
import { AssistantContext } from '@/contexts/assistant-context'
import { formatCurrency } from '@/lib/format'
import { renderWithProviders, t } from '@/test/utils'
import { pluginWidgetEntries } from '@/lib/library'
import type { Account, DashboardSummary, InstalledPlugin, Invoice, InvoiceSummary, Transaction } from '@/types'
import { WorkspaceContext } from '@/contexts/workspace-context'

const api = vi.hoisted(() => ({
  dashboard: { summary: vi.fn(), spendingByCategory: vi.fn(), projectedTransactions: vi.fn() },
  budgets: { comparison: vi.fn() },
  accounts: { list: vi.fn() },
  invoices: { summary: vi.fn() },
  invoiceSchedules: { summary: vi.fn() },
  transactions: { list: vi.fn(), flaggedSummary: vi.fn() },
  reports: { plugin: vi.fn() },
  recurring: { cardDetected: vi.fn() },
}))
vi.mock('@/hooks/use-timezone', () => ({
  useEffectiveTimezone: () => 'UTC',
  useTimezones: () => ({ isPending: false }),
}))
vi.mock('@/lib/api', () => api)
vi.mock('@/contexts/workspace-context', async (original) => ({
  ...(await original<typeof import('@/contexts/workspace-context')>()),
  useWorkspace: () => ({ current: { id: 'ws-1' } }),
}))
vi.mock('@/hooks/use-display-locale', () => ({ useDisplayLocale: () => 'en-US', useDateLocale: () => 'en-US' }))
const privacy = vi.hoisted(() => ({ on: false }))
vi.mock('@/hooks/use-privacy-mode', () => ({
  usePrivacyMode: () => ({ mask: (v: string) => (privacy.on ? '••••' : v), privacyMode: privacy.on, MASK: '••••' }),
}))

const usd = (value: number) => formatCurrency(value, 'USD', 'en-US')
const PAST: DashboardScope = { month: '2026-03', activeAccountIds: null, activeWalletIds: null, noAccounts: false, currency: 'USD' }

function summary(income: number, expenses: number): DashboardSummary {
  return { monthly_income_primary: income, monthly_expenses_primary: expenses } as DashboardSummary
}

function account(overrides: Partial<Account>): Account {
  const base = {
    id: 'a', name: 'A', display_name: null, masked_number: null, type: 'checking', current_balance: 0,
    balance_primary: null, currency: 'USD', is_closed: false, exclude_from_reports: false, shared_balance_group: null, next_due_date: null,
    institution_logo_url: null, institution_name: null,
  }
  return { ...base, ...overrides } as unknown as Account
}

beforeEach(() => {
  vi.clearAllMocks()
  privacy.on = false
})

describe('SpendingPaceWidget', () => {
  it('does not request a workspace summary for an empty collection', async () => {
    api.dashboard.summary.mockResolvedValue(summary(0, 750))
    api.budgets.comparison.mockResolvedValue([])
    renderWithProviders(<SpendingPaceWidget scope={{ ...PAST, activeAccountIds: [], activeWalletIds: [], noAccounts: true }} />)
    await screen.findByText(t('widgets.spendingPace.noBudget'))
    expect(api.dashboard.summary).not.toHaveBeenCalled()
  })

  it('compares a past month with the sum of its budgets', async () => {
    api.dashboard.summary.mockResolvedValue(summary(0, 750))
    api.budgets.comparison.mockResolvedValue([{ budget_amount: 600 }, { budget_amount: 400 }, { budget_amount: null }])
    renderWithProviders(<SpendingPaceWidget scope={PAST} />)
    expect(await screen.findByText(usd(750))).toBeInTheDocument()
    expect(screen.getByText(`/ ${usd(1000)}`)).toBeInTheDocument()
    expect(screen.getByText(t('widgets.spendingPace.left', { amount: usd(250) }))).toBeInTheDocument()
  })

  it('says by how much the budget was passed', async () => {
    api.dashboard.summary.mockResolvedValue(summary(0, 1200))
    api.budgets.comparison.mockResolvedValue([{ budget_amount: 1000 }])
    renderWithProviders(<SpendingPaceWidget scope={PAST} />)
    expect(await screen.findByText(t('widgets.spendingPace.over', { amount: usd(200) }))).toBeInTheDocument()
  })

  it("says the budgets couldn't load rather than that there are none", async () => {
    api.dashboard.summary.mockResolvedValue(summary(0, 300))
    api.budgets.comparison.mockRejectedValue(new Error('offline'))
    renderWithProviders(<SpendingPaceWidget scope={PAST} />)
    expect(await screen.findByText(t('widgets.loadFailed'), {}, { timeout: 4000 })).toBeInTheDocument()
    expect(screen.queryByText(t('widgets.spendingPace.noBudget'))).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: t('common.retry') })).toBeInTheDocument()
  })

  it('asks for budgets when there are none', async () => {
    api.dashboard.summary.mockResolvedValue(summary(0, 300))
    api.budgets.comparison.mockResolvedValue([])
    renderWithProviders(<SpendingPaceWidget scope={PAST} />)
    expect(await screen.findByText(t('widgets.spendingPace.noBudget'))).toBeInTheDocument()
  })
})

describe('SpendingDistributionWidget', () => {
  it('lists the categories that took the most, with their share', async () => {
    api.dashboard.spendingByCategory.mockResolvedValue([
      { category_id: 'rent', category_name: 'Rent', category_icon: 'house', category_color: '#111111', total: 700, projected_total: 750, percentage: 0 },
      { category_id: 'food', category_name: 'Food', category_icon: 'utensils', category_color: '#222222', total: 250, projected_total: 250, percentage: 0 },
      { category_id: 'none', category_name: 'Nothing', category_icon: 'x', category_color: '#333333', total: 0, projected_total: 0, percentage: 0 },
    ])
    renderWithProviders(<SpendingDistributionWidget scope={PAST} />)
    expect(await screen.findByText('Rent')).toBeInTheDocument()
    expect(screen.getByText('75%')).toBeInTheDocument()
    expect(screen.getByText(usd(1000))).toBeInTheDocument()
    expect(screen.queryByText('Nothing')).not.toBeInTheDocument()
  })

  it('hides each category share, not only its amount, while values are hidden', async () => {
    privacy.on = true
    api.dashboard.spendingByCategory.mockResolvedValue([
      { category_id: 'rent', category_name: 'Rent', category_icon: 'house', category_color: '#111111', total: 750, projected_total: 750, percentage: 0 },
      { category_id: null, category_name: 'Sem categoria', category_icon: 'circle-help', category_color: '#6B7280', total: 250, projected_total: 250, percentage: 0 },
    ])
    renderWithProviders(<SpendingDistributionWidget scope={PAST} />)
    expect(await screen.findByText('Rent')).toBeInTheDocument()
    const rows = screen.getAllByRole('listitem')
    expect(rows).toHaveLength(2)
    for (const row of rows) expect(row.textContent).not.toMatch(/\d+\s*%/)
    expect(screen.queryByText(usd(1000))).not.toBeInTheDocument()
  })

  it('folds the categories that do not fit into one Other row, last', async () => {
    const totals = [400, 300, 200, 100, 60, 40]
    api.dashboard.spendingByCategory.mockResolvedValue(
      totals.map((total, i) => ({
        category_id: `c${i}`, category_name: `Category ${i}`, category_icon: 'tag', category_color: '#111111',
        total, projected_total: total, percentage: 0,
      })),
    )
    renderWithProviders(<SpendingDistributionWidget scope={PAST} />)
    // Five rows before the widget is measured: the four largest, then the rest.
    expect(await screen.findByText('Category 3')).toBeInTheDocument()
    expect(screen.queryByText('Category 4')).not.toBeInTheDocument()
    const rows = screen.getAllByRole('listitem')
    expect(rows).toHaveLength(5)
    expect(rows[4]).toHaveTextContent(t('widgets.distribution.other'))
    expect(rows[4]).toHaveTextContent(usd(100))
    expect(rows[4]).toHaveTextContent('9%')
    // Bars are as long as their row against the largest, small ones included.
    const width = (row: HTMLElement) => parseFloat([...row.querySelectorAll<HTMLElement>('[aria-hidden] > div')].at(-1)!.style.width)
    expect(width(rows[0])).toBeCloseTo(100)
    expect(width(rows[3])).toBeCloseTo(25)
  })

  // 496px holds five 2.5rem rows with their 0.75rem gaps at a 32px font, and
  // nine at 16px. Five is also the count before measuring, so the 16px case,
  // which has room for all seven, is what shows the widget measured at all.
  it.each([
    ['32px', 5],
    ['16px', 7],
  ])('fits its rows by the browser font size (%s: %i rows)', async (fontSize, rowCount) => {
    document.documentElement.style.fontSize = fontSize
    const rect = vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockReturnValue({ height: 496, width: 400 } as DOMRect)
    try {
      api.dashboard.spendingByCategory.mockResolvedValue(
        [400, 300, 200, 100, 60, 40, 20].map((total, i) => ({
          category_id: `c${i}`, category_name: `Category ${i}`, category_icon: 'tag', category_color: '#111111',
          total, projected_total: total, percentage: 0,
        })),
      )
      renderWithProviders(<SpendingDistributionWidget scope={PAST} />)
      await screen.findByText('Category 0')
      await waitFor(() => expect(screen.getAllByRole('listitem')).toHaveLength(rowCount))
      const last = screen.getAllByRole('listitem').at(-1)!
      // Five rows fold the last three categories into Other; seven show them all.
      if (rowCount === 5) expect(last).toHaveTextContent(t('widgets.distribution.other'))
      else expect(last).toHaveTextContent('Category 6')
    } finally {
      rect.mockRestore()
      document.documentElement.style.fontSize = ''
    }
  })

  it('names the uncategorized bucket in the reader language, whatever the API calls it', async () => {
    api.dashboard.spendingByCategory.mockResolvedValue([
      { category_id: 'rent', category_name: 'Rent', category_icon: 'house', category_color: '#111111', total: 700, projected_total: 700, percentage: 0 },
      { category_id: null, category_name: 'Sem categoria', category_icon: 'circle-help', category_color: '#6B7280', total: 300, projected_total: 300, percentage: 0 },
    ])
    renderWithProviders(<SpendingDistributionWidget scope={PAST} />)
    expect(await screen.findByText(t('dashboard.uncategorized'))).toBeInTheDocument()
    expect(screen.queryByText('Sem categoria')).not.toBeInTheDocument()
  })

  it('loads nothing for a collection of wallets only, and says there is nothing', () => {
    renderWithProviders(<SpendingDistributionWidget scope={{ ...PAST, noAccounts: true }} />)
    expect(api.dashboard.spendingByCategory).not.toHaveBeenCalled()
    expect(screen.getByText(t('dashboard.noData'))).toBeInTheDocument()
  })
})

describe('MonthResultWidget', () => {
  it('shows income minus spending, and last month for comparison', async () => {
    api.dashboard.summary.mockImplementation(async (month: string) => (month === '2026-03-01' ? summary(2000, 1500) : summary(1000, 1200)))
    renderWithProviders(<MonthResultWidget scope={PAST} />)
    expect(await screen.findByText(`+${usd(500)}`)).toBeInTheDocument()
    expect(await screen.findByText(t('widgets.monthResult.previous', { amount: usd(-200) }))).toBeInTheDocument()
  })
})

describe('UpcomingWidget', () => {
  it('lists what is due soonest first', async () => {
    api.dashboard.projectedTransactions.mockResolvedValue([
      { recurring_id: 'b', description: 'Gym', amount: 50, amount_primary: 50, currency: 'USD', type: 'debit', date: '2026-04-20', category_icon: null, category_color: null },
      { recurring_id: 'a', description: 'Salary', amount: 3000, amount_primary: 3000, currency: 'USD', type: 'credit', date: '2026-04-05', category_icon: null, category_color: null },
    ])
    renderWithProviders(<UpcomingWidget scope={PAST} />)
    const salary = await screen.findByText('Salary')
    const gym = screen.getByText('Gym')
    expect(salary.compareDocumentPosition(gym) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    expect(screen.getByText(`+${usd(3000)}`)).toBeInTheDocument()
  })

  it('keeps to the accounts in the active collection', async () => {
    api.dashboard.projectedTransactions.mockResolvedValue([
      { recurring_id: 'a', account_id: 'in', description: 'Rent', amount: 900, amount_primary: 900, currency: 'USD', type: 'debit', date: '2026-04-05', category_icon: null, category_color: null },
      { recurring_id: 'b', account_id: 'out', description: 'Gym', amount: 50, amount_primary: 50, currency: 'USD', type: 'debit', date: '2026-04-06', category_icon: null, category_color: null },
      { recurring_id: 'c', account_id: null, description: 'Cash', amount: 20, amount_primary: 20, currency: 'USD', type: 'debit', date: '2026-04-07', category_icon: null, category_color: null },
    ])
    renderWithProviders(<UpcomingWidget scope={{ ...PAST, activeAccountIds: ['in'] }} />)
    expect(await screen.findByText('Rent')).toBeInTheDocument()
    expect(screen.queryByText('Gym')).not.toBeInTheDocument()
    expect(screen.queryByText('Cash')).not.toBeInTheDocument()
  })

  it('says when nothing is due', async () => {
    api.dashboard.projectedTransactions.mockResolvedValue([])
    renderWithProviders(<UpcomingWidget scope={PAST} />)
    expect(await screen.findByText(t('widgets.upcoming.none', { days: 30 }))).toBeInTheDocument()
  })
})

describe('CreditCardsWidget', () => {
  it.each([
    { ids: null, left: 800 },
    { ids: ['mirror', 'cash'], left: 1500 },
  ])('scopes bills and available cash to the selection: $ids', async ({ ids, left }) => {
    api.accounts.list.mockResolvedValue([
      account({ id: 'checking', current_balance: 1000 }),
      account({ id: 'card', type: 'credit_card', current_balance: -200 }),
      account({ id: 'cash', current_balance: 2000, exclude_from_reports: true }),
      account({ id: 'mirror', type: 'credit_card', current_balance: -500, exclude_from_reports: true }),
    ])
    renderWithProviders(<CreditCardsWidget scope={{ ...PAST, activeAccountIds: ids }} />)
    expect(await screen.findByText(t('widgets.cards.afterPaying', { amount: usd(left) }))).toBeInTheDocument()
  })

  it('adds up what the cards owe once, and what is left after paying', async () => {
    api.accounts.list.mockResolvedValue([
      account({ id: 'checking', type: 'checking', current_balance: 2000 }),
      account({ id: 'card-a', name: 'Card A', type: 'credit_card', current_balance: -300, shared_balance_group: 'line', next_due_date: '2026-04-20' }),
      account({ id: 'card-b', name: 'Card B', type: 'credit_card', current_balance: -300, shared_balance_group: 'line', next_due_date: '2026-04-10' }),
      account({ id: 'card-c', name: 'Card C', type: 'credit_card', current_balance: -200 }),
      account({ id: 'closed', name: 'Old', type: 'credit_card', current_balance: -999, is_closed: true }),
    ])
    renderWithProviders(<CreditCardsWidget scope={PAST} />)
    // A shared credit line counts once: 300 + 200.
    expect(await screen.findByText(usd(500))).toBeInTheDocument()
    expect(screen.getByText(t('widgets.cards.afterPaying', { amount: usd(1500) }))).toBeInTheDocument()
    expect(screen.queryByText('Old')).not.toBeInTheDocument()
    // The shared line is listed once, under both cards, so the rows add up to the total.
    expect(screen.getByText('Card A · Card B')).toBeInTheDocument()
    expect(screen.getAllByText(usd(300))).toHaveLength(1)
    // The line is due on the earlier of its cards' dates.
    const line = screen.getByText('Card A · Card B').closest('li')!
    expect(line).toHaveTextContent(new Date('2026-04-10T00:00:00').toLocaleDateString('en-US', { day: '2-digit', month: 'short' }))
  })

  it('leads with each card\'s open bill and keeps its balance as a second line', async () => {
    api.accounts.list.mockResolvedValue([
      account({ id: 'checking', type: 'checking', current_balance: 3000 }),
      // Used limit 1300: this bill's 1000 plus installments due on later bills.
      account({ id: 'card-a', name: 'Card A', type: 'credit_card', current_balance: -1300, open_bill_total: 1000 }),
      // A shared line: its balance once, and what the line owes on its cards' bills once.
      account({ id: 'card-b', name: 'Card B', type: 'credit_card', current_balance: -900, shared_balance_group: 'line', open_bill_total: 200, line_open_bill_total: 350 }),
      account({ id: 'card-c', name: 'Card C', type: 'credit_card', current_balance: -900, shared_balance_group: 'line', open_bill_total: 150, line_open_bill_total: 350 }),
      // No cycle days, so no known bill: its balance stands in.
      account({ id: 'card-d', name: 'Card D', type: 'credit_card', current_balance: -80 }),
    ])
    renderWithProviders(<CreditCardsWidget scope={PAST} />)
    // 1000 + 200 + 150 + 80, not the 2280 of used limits.
    expect(await screen.findByText(usd(1430))).toBeInTheDocument()
    expect(screen.getByText(t('widgets.cards.afterPaying', { amount: usd(1570) }))).toBeInTheDocument()
    const cardA = screen.getByText('Card A').closest('li')!
    expect(cardA).toHaveTextContent(usd(1000))
    expect(cardA).toHaveTextContent(t('widgets.cards.balance', { amount: usd(1300) }))
    // A manual card's balance leaves out later charges: not called the used limit.
    expect(cardA).toHaveTextContent(`Balance ${usd(1300)}`)
    const line = screen.getByText('Card B · Card C').closest('li')!
    expect(line).toHaveTextContent(usd(350))
    expect(line).toHaveTextContent(t('widgets.cards.balance', { amount: usd(900) }))
    // Where the bill is the balance, there is no second line.
    expect(screen.getByText('Card D').closest('li')).not.toHaveTextContent(t('widgets.cards.balance', { amount: usd(80) }))
  })

  it('counts a shared line paid before its due date as owing nothing, later installments aside', async () => {
    const bill = {
      due_date: '2026-04-12', total_amount: 500, currency: 'USD', status: 'open' as const,
      paid_amount: 0, pending_amount: 0, remaining_amount: 500, last_payment_date: null,
    }
    api.accounts.list.mockResolvedValue([
      account({ id: 'checking', type: 'checking', current_balance: 2000 }),
      // A 500 bill on each card, the line paid in full on Apr 8: the payment
      // lands on one card, and both still report their bill's face value.
      // The line's balance still holds 2000 of installments due later.
      account({
        id: 'card-a', name: 'Card A', type: 'credit_card', current_balance: -2000, shared_balance_group: 'line',
        open_bill_total: 500, line_open_bill_total: 0,
        current_bill: { ...bill, status: 'paid', paid_amount: 500, remaining_amount: 0, last_payment_date: '2026-04-08' },
      }),
      account({
        id: 'card-b', name: 'Card B', type: 'credit_card', current_balance: -2000, shared_balance_group: 'line',
        open_bill_total: 500, line_open_bill_total: 0, current_bill: bill,
      }),
    ])
    renderWithProviders(<CreditCardsWidget scope={PAST} />)
    expect(await screen.findByText(t('widgets.cards.afterPaying', { amount: usd(2000) }))).toBeInTheDocument()
    const line = screen.getByText('Card A · Card B').closest('li')!
    expect(line).toHaveTextContent(usd(0))
    expect(line).toHaveTextContent(t('widgets.cards.balance', { amount: usd(2000) }))
  })

  it('counts a shared line by its balance while one of its cards has no known bill', async () => {
    api.accounts.list.mockResolvedValue([
      account({ id: 'checking', type: 'checking', current_balance: 2000 }),
      account({ id: 'card-a', name: 'Card A', type: 'credit_card', current_balance: -900, shared_balance_group: 'line', open_bill_total: 200 }),
      // This card's bill is not known yet: summing Card A's alone would undercount the line.
      account({ id: 'card-b', name: 'Card B', type: 'credit_card', current_balance: -900, shared_balance_group: 'line' }),
    ])
    renderWithProviders(<CreditCardsWidget scope={PAST} />)
    expect(await screen.findByText(t('widgets.cards.afterPaying', { amount: usd(1100) }))).toBeInTheDocument()
    const line = screen.getByText('Card A · Card B').closest('li')!
    expect(line).toHaveTextContent(usd(900))
    expect(line).not.toHaveTextContent(t('widgets.cards.balance', { amount: usd(900) }))
  })

  it('takes the open bill in the primary currency when there is one', async () => {
    api.accounts.list.mockResolvedValue([
      account({
        id: 'eur', name: 'Euro card', type: 'credit_card', currency: 'EUR',
        current_balance: -500, balance_primary: -550, open_bill_total: 400, open_bill_total_primary: 440,
      }),
    ])
    renderWithProviders(<CreditCardsWidget scope={PAST} />)
    const row = (await screen.findByText('Euro card')).closest('li')!
    expect(row).toHaveTextContent(usd(440))
    expect(row).toHaveTextContent(t('widgets.cards.balance', { amount: usd(550) }))
  })

  it('gives no due date to a card whose bill is paid', async () => {
    const bill = {
      due_date: '2026-04-10', total_amount: 300, currency: 'USD', status: 'paid' as const,
      paid_amount: 300, pending_amount: 0, remaining_amount: 0, last_payment_date: '2026-04-05',
    }
    const card = { type: 'credit_card' as const, current_balance: -50, next_due_date: '2026-04-10' }
    api.accounts.list.mockResolvedValue([
      account({ ...card, id: 'paid', name: 'Paid card', current_bill: bill }),
      account({ ...card, id: 'open', name: 'Open card', current_bill: { ...bill, status: 'open', paid_amount: 0, remaining_amount: 300 } }),
    ])
    renderWithProviders(<CreditCardsWidget scope={PAST} />)
    const due = new Date('2026-04-10T00:00:00').toLocaleDateString('en-US', { day: '2-digit', month: 'short' })
    expect((await screen.findByText('Open card')).closest('li')).toHaveTextContent(due)
    expect(screen.getByText('Paid card').closest('li')).not.toHaveTextContent(due)
  })

  it('says when there are no cards', async () => {
    api.accounts.list.mockResolvedValue([account({ type: 'checking', current_balance: 100 })])
    renderWithProviders(<CreditCardsWidget scope={PAST} />)
    expect(await screen.findByText(t('widgets.cards.none'))).toBeInTheDocument()
  })
})

describe('AssistantWidget', () => {
  function renderAssistant(available: boolean) {
    const ask = vi.fn()
    const result = renderWithProviders(
      <AssistantContext.Provider value={{ available, ask, open: vi.fn() }}>
        <AssistantWidget />
      </AssistantContext.Provider>,
    )
    return { ask, ...result }
  }

  it('sends a typed question to the agent', async () => {
    const { ask, user } = renderAssistant(true)
    await user.type(screen.getByRole('textbox', { name: t('widgets.assistant.placeholder') }), 'How am I doing?')
    await user.click(screen.getByRole('button', { name: t('widgets.assistant.send') }))
    expect(ask).toHaveBeenCalledWith('How am I doing?')
    expect(screen.getByRole('textbox', { name: t('widgets.assistant.placeholder') })).toHaveValue('')
  })

  it('sends a suggestion with one click', async () => {
    const { ask, user } = renderAssistant(true)
    await user.click(screen.getByRole('button', { name: t('widgets.assistant.suggestion1') }))
    expect(ask).toHaveBeenCalledWith(t('widgets.assistant.suggestion1'))
  })

  it("explains itself when agents aren't available", () => {
    renderAssistant(false)
    expect(screen.getByText(t('widgets.assistant.unavailable'))).toBeInTheDocument()
    expect(screen.queryByRole('textbox')).not.toBeInTheDocument()
  })
})

function invoiceSummary(overrides: Partial<InvoiceSummary> = {}): InvoiceSummary {
  return {
    outstanding: '0',
    overdue_amount: '0',
    overdue_count: 0,
    received_this_month: '0',
    buckets: { current: '0', d1_30: '0', d31_60: '0', d61_90: '0', d90_plus: '0' },
    upcoming: [],
    ...overrides,
  }
}

describe('InvoiceTotalsWidget', () => {
  it("shows what clients owe, the late part, and what came in", async () => {
    api.invoices.summary.mockResolvedValue(invoiceSummary({ outstanding: '1500', overdue_amount: '400', overdue_count: 2, received_this_month: '900' }))
    renderWithProviders(<InvoiceTotalsWidget direction="receivable" scope={PAST} />)
    expect(await screen.findByText(usd(1500))).toBeInTheDocument()
    expect(api.invoices.summary).toHaveBeenCalledWith('receivable')
    expect(screen.getByText(usd(400))).toBeInTheDocument()
    expect(screen.getByText(t('invoices.summary.overdueCount', { count: 2 }))).toBeInTheDocument()
    expect(screen.getByText(t('invoices.summary.receivedThisMonth'))).toBeInTheDocument()
    expect(screen.getByText(usd(900))).toBeInTheDocument()
  })

  it('reads the payable side for what is owed to suppliers', async () => {
    api.invoices.summary.mockResolvedValue(invoiceSummary({ outstanding: '300' }))
    renderWithProviders(<InvoiceTotalsWidget direction="payable" scope={PAST} />)
    expect(await screen.findByText(t('invoices.summary.paidThisMonth'))).toBeInTheDocument()
    expect(screen.getByText(t('widgets.payables.title'))).toBeInTheDocument()
    expect(screen.getByText(t('invoices.summary.owed'))).toBeInTheDocument()
    expect(api.invoices.summary).toHaveBeenCalledWith('payable')
  })

  it("says it couldn't load rather than showing zero", async () => {
    api.invoices.summary.mockRejectedValue(new Error('offline'))
    renderWithProviders(<InvoiceTotalsWidget direction="receivable" scope={PAST} />)
    expect(await screen.findByText(t('widgets.loadFailed'), {}, { timeout: 4000 })).toBeInTheDocument()
    expect(screen.queryByText(usd(0))).not.toBeInTheDocument()
  })
})

describe('AgingWidget', () => {
  it('splits what is owed by how late it is, leaving out empty buckets', async () => {
    api.invoices.summary.mockResolvedValue(invoiceSummary({ buckets: { current: '600', d1_30: '0', d31_60: '250', d61_90: '0', d90_plus: '0' } }))
    renderWithProviders(<AgingWidget scope={PAST} />)
    expect(await screen.findByText(t('invoices.bucket.current'))).toBeInTheDocument()
    expect(screen.getByText(usd(600))).toBeInTheDocument()
    expect(screen.getByText(t('invoices.bucket.d31_60'))).toBeInTheDocument()
    expect(screen.queryByText(t('invoices.bucket.d1_30'))).not.toBeInTheDocument()
  })

  it('says when nothing is owed', async () => {
    api.invoices.summary.mockResolvedValue(invoiceSummary())
    renderWithProviders(<AgingWidget scope={PAST} />)
    expect(await screen.findByText(t('invoices.summary.nothingDue'))).toBeInTheDocument()
  })
})

describe('InvoicesDueWidget', () => {
  const invoice = (overrides: Partial<Invoice>) =>
    ({ id: 'i1', origin: 'issued', number: 7, snapshot: null, external_number: null, payee: { id: 'p', name: 'Acme' }, balance: '1200', currency: 'USD', due_date: '2026-04-20', ...overrides }) as unknown as Invoice

  it('lists the next invoices with their client, number and balance, linked to each', async () => {
    api.invoices.summary.mockResolvedValue(invoiceSummary({ upcoming: [invoice({}), invoice({ id: 'i2', number: 8, payee: null, balance: '80' })] }))
    renderWithProviders(<InvoicesDueWidget />)
    expect(await screen.findByText('Acme')).toBeInTheDocument()
    expect(screen.getByText('#7')).toBeInTheDocument()
    expect(screen.getByText(usd(1200))).toBeInTheDocument()
    expect(screen.getByText(t('widgets.invoicesDue.noClient'))).toBeInTheDocument()
    expect(screen.getByText('Acme').closest('a')).toHaveAttribute('href', '/invoices/i1')
  })

  it('dates an invoice in installments by its next unpaid one', async () => {
    api.invoices.summary.mockResolvedValue(invoiceSummary({ upcoming: [invoice({ due_date: '2026-04-01', next_due_date: '2026-05-01' })] }))
    renderWithProviders(<InvoicesDueWidget />)
    const row = (await screen.findByText('Acme')).closest('a')!
    expect(row).toHaveTextContent(new Date('2026-05-01T00:00:00').toLocaleDateString('en-US', { day: '2-digit', month: 'short' }))
  })

  it('says when nothing is coming due', async () => {
    api.invoices.summary.mockResolvedValue(invoiceSummary())
    renderWithProviders(<InvoicesDueWidget />)
    expect(await screen.findByText(t('widgets.invoicesDue.none'))).toBeInTheDocument()
  })
})

describe('RecurringRevenueWidget', () => {
  const row = (currency: string, monthly: string, overrides = {}) => ({
    currency, monthly_recurring: monthly, active_count: 1, ended_recently_count: 0, monthly_lost: '0', past_due_count: 0, ...overrides,
  })

  it("leads with the reader's currency and adds up the agreements", async () => {
    api.invoiceSchedules.summary.mockResolvedValue({
      active_count: 3, paused_count: 0, ended_count: 0,
      by_currency: [row('EUR', '500', { monthly_lost: '40' }), row('USD', '2000', { active_count: 2, monthly_lost: '150', past_due_count: 1 })],
    })
    renderWithProviders(<RecurringRevenueWidget scope={PAST} />)
    const main = await screen.findByText(usd(2000))
    const other = screen.getByText(`+ ${formatCurrency(500, 'EUR', 'en-US')}`)
    expect(main.compareDocumentPosition(other) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    expect(screen.getByText(t('invoices.schedules.summary.activeCount', { count: 3 }))).toBeInTheDocument()
    expect(screen.getByText(usd(150))).toBeInTheDocument()
    // Losses in every currency, not just the reader's.
    expect(screen.getByText(formatCurrency(40, 'EUR', 'en-US'))).toBeInTheDocument()
  })

  it('says when nothing is recurring', async () => {
    api.invoiceSchedules.summary.mockResolvedValue({ active_count: 0, paused_count: 0, ended_count: 0, by_currency: [] })
    renderWithProviders(<RecurringRevenueWidget scope={PAST} />)
    expect(await screen.findByText(t('invoices.schedules.summary.none'))).toBeInTheDocument()
  })
})

describe('FlaggedWidget', () => {
  const flagged = (overrides: Partial<Transaction>) =>
    ({
      id: 'tx1', description: 'Amazon return', amount: 89.9, amount_primary: null, currency: 'USD', type: 'debit',
      is_flagged: true, flag_due_date: null, flag_note: null, ...overrides,
    }) as unknown as Transaction

  beforeEach(() => {
    vi.setSystemTime(new Date('2026-11-19T12:00:00'))
  })

  it('lists flagged rows by reminder date with the counts, and opens the one clicked', async () => {
    const overdue = flagged({ flag_due_date: '2026-11-10', flag_note: 'Refund not received yet' })
    api.transactions.list.mockResolvedValue({
      items: [overdue, flagged({ id: 'tx2', description: 'Flight deposit', amount: 300 })],
      total: 7, page: 1, limit: 5,
    })
    api.transactions.flaggedSummary.mockResolvedValue({ flagged: 7, overdue: 1, due_soon: 2 })
    const onOpen = vi.fn()
    const { user } = renderWithProviders(<FlaggedWidget scope={PAST} onOpen={onOpen} />)

    expect(await screen.findByText('Amazon return')).toBeInTheDocument()
    expect(screen.getByText('Refund not received yet')).toBeInTheDocument()
    expect(screen.getByText(t('widgets.flagged.noDate'))).toBeInTheDocument()
    expect(await screen.findByText(t('widgets.flagged.overdue', { count: 1 }))).toBeInTheDocument()
    expect(screen.getByText(t('widgets.flagged.dueSoon', { count: 2 }))).toBeInTheDocument()
    expect(screen.getByText(t('widgets.flagged.more', { count: 5 }))).toBeInTheDocument()
    expect(api.transactions.list).toHaveBeenCalledWith(expect.objectContaining({
      flagged: true, sort_by: 'flag_due_date', sort_dir: 'asc', limit: 5,
    }))
    // Overdue first, so "view all" opens the overdue view.
    expect(screen.getByText(t('widgets.viewAll'), { exact: false }).closest('a'))
      .toHaveAttribute('href', '/transactions?flagged=overdue')

    await user.click(screen.getByText('Amazon return'))
    expect(onOpen).toHaveBeenCalledWith(overdue)
  })

  it('says so when nothing is flagged', async () => {
    api.transactions.list.mockResolvedValue({ items: [], total: 0, page: 1, limit: 5 })
    api.transactions.flaggedSummary.mockResolvedValue({ flagged: 0, overdue: 0, due_soon: 0 })
    renderWithProviders(<FlaggedWidget scope={PAST} onOpen={vi.fn()} />)
    expect(await screen.findByText(t('widgets.flagged.none'))).toBeInTheDocument()
  })
})

describe('PluginWidget', () => {
  const [pets, mix] = pluginWidgetEntries([{
    plugin_id: 'maria/casa',
    name: { en: 'Home' },
    widgets: [
      { key: 'pets', name: { en: 'Pets this year' }, measure: 'expenses', group_by: 'month', chart: 'bar', width: 'third', period: 'last_12_months' },
      { key: 'mix', name: { en: 'Mix' }, code: true, inputs: ['transactions'], measure: 'expenses', chart: 'bar', width: 'half', period: 'month' },
    ],
  } as unknown as InstalledPlugin])

  it('reads its period back from the month on screen and draws the total and the chart in its card', async () => {
    api.reports.plugin.mockResolvedValue({
      key: 'pets', code: false, measure: 'expenses', group_by: 'month', chart: 'bar', currency: 'USD', total: 140,
      rows: [{ key: '2026-02', label: null, value: 40 }, { key: '2026-03', label: null, value: 100 }],
    })
    renderWithProviders(<PluginWidget entry={pets} scope={{ ...PAST, activeAccountIds: ['a1'] }} />)
    expect(await screen.findByText(usd(140))).toBeInTheDocument()
    expect(api.reports.plugin).toHaveBeenCalledWith('maria/casa', 'pets', '2025-04-01', '2026-03-31', ['a1'], 'dashboard')
    expect(screen.getByText('Pets this year')).toBeInTheDocument()
    expect(screen.getByText(t('widgets.plugin.period.last_12_months'))).toBeInTheDocument()
    expect(screen.getByText(t('library.fromPlugin', { name: 'Home' }))).toBeInTheDocument()
    // A widget keeps to the figure and the chart: the report page's table stays there.
    expect(screen.queryByRole('table')).not.toBeInTheDocument()
  })

  it("says why a code widget failed, with a retry, and doesn't retry on its own", async () => {
    api.reports.plugin.mockRejectedValue({ isAxiosError: true, response: { status: 502, data: { detail: 'RuntimeError: the widget fell over' } } })
    renderWithProviders(<PluginWidget entry={mix} scope={PAST} />)
    expect(await screen.findByText('RuntimeError: the widget fell over')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: t('common.retry') })).toBeInTheDocument()
    expect(api.reports.plugin).toHaveBeenCalledTimes(1)
    expect(api.reports.plugin).toHaveBeenCalledWith('maria/casa', 'mix', '2026-03-01', '2026-03-31', undefined, 'dashboard')
  })

  it('counts and names its period in financial months', async () => {
    // A span of the current year is named without it.
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(new Date('2026-12-30T12:00:00Z'))
    api.reports.plugin.mockResolvedValue({
      key: 'pets', code: false, measure: 'expenses', group_by: 'month', chart: 'table', currency: 'USD', total: 40,
      rows: [{ key: '2026-03', label: null, value: 40 }],
    })
    const workspace = { current: { id: 'ws-1', financial_month_mode: 'fixed_day', financial_month_day: 21 } }
    const table = { ...pets, report: { ...pets.report, chart: 'table' as const } }
    renderWithProviders(
      <WorkspaceContext.Provider value={workspace as never}>
        <PluginWidget entry={table} scope={PAST} />
      </WorkspaceContext.Provider>,
    )

    expect(await screen.findByRole('cell', { name: /Feb 21 – Mar 20/ })).toBeInTheDocument()
    expect(api.reports.plugin).toHaveBeenCalledWith('maria/casa', 'pets', '2025-03-21', '2026-03-20', undefined, 'dashboard')
    vi.useRealTimers()
  })

  it('reads nothing for a collection without accounts', async () => {
    renderWithProviders(<PluginWidget entry={pets} scope={{ ...PAST, noAccounts: true }} />)
    expect(await screen.findByText(t('dashboard.noData'))).toBeInTheDocument()
    expect(api.reports.plugin).not.toHaveBeenCalled()
  })
})

describe('CardSubscriptionsWidget', () => {
  const item = (key: string, monthly: string, overrides = {}) => ({
    key, brand: key, kind: 'subscription', merchant_names: [key.toUpperCase()], account_id: 'a', occurrence_count: 6,
    months_with_charges: 6, first_seen_date: '2026-01-01', last_seen_date: '2026-11-01', last_amount: monthly,
    monthly_cost: monthly, annual_cost: String(Number(monthly) * 12), currency: 'USD', is_active: true, ...overrides,
  })

  it('adds up the active subscriptions, biggest first, leaving out hidden, stopped and habits', async () => {
    localStorage.setItem('securo.cardRecurring.hidden.ws-1', JSON.stringify(['gym']))
    api.recurring.cardDetected.mockResolvedValue({
      workspace_id: 'w', currency: 'USD', installment_rows_left_out: 0, unconverted_currencies: [],
      active_subscriptions_monthly: '0', active_subscriptions_annual: '0', habits_annual: '0',
      items: [
        item('netflix', '20'), item('spotify', '30'), item('gym', '100'),
        item('old', '50', { is_active: false }), item('cafe', '80', { kind: 'habit' }),
      ],
    })
    renderWithProviders(<CardSubscriptionsWidget />)
    expect(await screen.findByText(t('cardRecurring.perMonth', { amount: usd(50) }))).toBeInTheDocument()
    expect(screen.getAllByTestId('card-subscription-row').map((row) => row.textContent)).toEqual([
      `SPOTIFY${usd(30)}`, `NETFLIX${usd(20)}`,
    ])
    localStorage.clear()
  })

  it('says which currencies were left out of the total, like the recurring page', async () => {
    api.recurring.cardDetected.mockResolvedValue({
      workspace_id: 'w', currency: 'USD', installment_rows_left_out: 0, unconverted_currencies: ['JPY'],
      active_subscriptions_monthly: '0', active_subscriptions_annual: '0', habits_annual: '0',
      items: [item('netflix', '20')],
    })
    renderWithProviders(<CardSubscriptionsWidget />)
    expect(await screen.findByText(t('cardRecurring.unconverted', { currencies: 'JPY' }))).toBeInTheDocument()
  })

  it('still says which currencies were left out when no subscription is left to show', async () => {
    api.recurring.cardDetected.mockResolvedValue({
      workspace_id: 'w', currency: 'USD', installment_rows_left_out: 0, unconverted_currencies: ['JPY'],
      active_subscriptions_monthly: '0', active_subscriptions_annual: '0', habits_annual: '0', items: [],
    })
    renderWithProviders(<CardSubscriptionsWidget />)
    expect(await screen.findByText(t('cardRecurring.none'))).toBeInTheDocument()
    expect(screen.getByText(t('cardRecurring.unconverted', { currencies: 'JPY' }))).toBeInTheDocument()
  })
})
