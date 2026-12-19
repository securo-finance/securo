/**
 * The cycle window a credit card's date fields produce, and what it makes the
 * page ask the API for.
 *
 * `lib/credit-card-cycle.test.ts` covers the arithmetic. This covers the wiring,
 * which is where the bug actually lived: the page decided it was on the open
 * cycle whenever the window matched no bill, so touching a date field made it
 * request unbilled transactions only over a period that had already closed,
 * and the charges those bills carry disappeared from a window that had just
 * been made wider.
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

// Closes on the 30th, bills due on the 10th. The newest bill is due
// 2026-05-10, so the cycle that is still open starts on 2026-04-30.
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

const bills = [
  { id: 'bill-apr', account_id: 'acc-1', external_id: 'a', due_date: '2026-04-10', total_amount: 125, currency: 'BRL', minimum_payment: null },
  { id: 'bill-may', account_id: 'acc-1', external_id: 'b', due_date: '2026-05-10', total_amount: 280, currency: 'BRL', minimum_payment: null },
]

/** The cycle header. Matching on the month alone is ambiguous: the timeline
 *  bar for the same cycle carries the same text. */
function cycleHeader() {
  return screen
    .getAllByRole('button')
    .find((b) => b.getAttribute('aria-haspopup') === 'dialog' && /\d{4}|-/.test(b.textContent ?? ''))!
}

/** Every `transactions.list` call the page has made, oldest first. */
function txCalls() {
  return api.transactions.list.mock.calls.map(([args]) => args as Record<string, unknown>)
}

beforeEach(() => {
  vi.clearAllMocks()
  vi.setSystemTime(new Date('2026-09-08T12:00:00'))
  api.accounts.get.mockResolvedValue(account)
  api.accounts.bills.mockResolvedValue(bills)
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
  const rendered = renderWithProviders(<AccountDetailPage />, {
    route: '/accounts/acc-1',
    path: '/accounts/:id',
  })
  await waitFor(() => expect(api.transactions.list).toHaveBeenCalled())
  return rendered
}

describe('credit card cycle window', () => {
  it('asks for unbilled transactions only on the cycle that is still open', async () => {
    await renderPage()

    // No bill is due after today, so the page opens on the trailing cycle.
    // Excluding already-billed rows there is the whole point of the flag:
    // the window overlaps the newest closed bill's range.
    await waitFor(() => {
      const last = txCalls().at(-1)!
      expect(last.unbilled_only).toBe(true)
      expect(last.statement_view).toBe(true)
      expect(String(last.from) >= '2026-04-30').toBe(true)
    })
  })

  it('does not ask for unbilled transactions only on a bill cycle', async () => {
    const { user } = await renderPage()

    await user.click(await screen.findByTitle('Previous cycle'))

    await waitFor(() => {
      const last = txCalls().at(-1)!
      expect(last.bill_id).toBe('bill-may')
      expect(last.unbilled_only).toBeUndefined()
    })
  })

  it('does not ask for unbilled transactions only on a hand-picked range', async () => {
    const { user } = await renderPage()

    // Land on a real bill first, then move the end date off it. The window
    // still covers everything the bill cycle did, so nothing about the edit
    // may remove a transaction from the answer.
    await user.click(await screen.findByTitle('Previous cycle'))
    await waitFor(() => expect(txCalls().at(-1)!.bill_id).toBe('bill-may'))

    await user.click(cycleHeader())
    await user.click(await screen.findByRole('button', { name: '5/10/2026' }))
    await user.click(await screen.findByRole('button', { name: '15' }))

    await waitFor(() => {
      const last = txCalls().at(-1)!
      expect(last.to).toBe('2026-05-15')
      expect(last.bill_id).toBeUndefined()
      // The regression: this used to be `true`, and the R$280 bill's charges
      // vanished from a window five days wider than the one that showed them.
      expect(last.unbilled_only).toBeUndefined()
    })
  })

  it('names a hand-picked range by its own dates instead of a statement month', async () => {
    const { user } = await renderPage()

    await user.click(await screen.findByTitle('Previous cycle'))
    await user.click(cycleHeader())
    await user.click(await screen.findByRole('button', { name: '5/10/2026' }))
    await user.click(await screen.findByRole('button', { name: '15' }))

    // Before the fix this read "Jun 2026", naming the window after a bill it
    // has no claim to.
    await waitFor(() => expect(cycleHeader().textContent).toMatch(/11 Apr - 15 May/i))
  })
})

describe('credit card default window on the statement close day (issue #2040)', () => {
  // Closes on the 4th, bills due on the 11th. The newest published bill is
  // November's; December's closes today and the provider has not published it.
  const closeDayCard = { ...account, statement_close_day: 4, payment_due_day: 11 }
  const novemberBill = {
    id: 'bill-nov', account_id: 'acc-1', external_id: 'n', due_date: '2026-11-11',
    total_amount: 410, currency: 'BRL', minimum_payment: null,
  }

  beforeEach(() => {
    api.accounts.get.mockResolvedValue(closeDayCard)
    api.accounts.list.mockResolvedValue([closeDayCard])
    api.accounts.bills.mockResolvedValue([novemberBill])
  })

  it('opens the cycle that just closed, with its own due date', async () => {
    vi.setSystemTime(new Date('2026-12-04T12:00:00'))
    await renderPage()

    // Before the fix the page opened on 2026-12-04 to 2027-01-03, the empty
    // cycle that started today, and counted down to January's bill.
    await waitFor(() => {
      const last = txCalls().at(-1)!
      expect(last.from).toBe('2026-11-04')
      expect(last.to).toBe('2026-12-03')
      // Nothing in it is billed yet, so the closed bill's rows cannot leak in.
      expect(last.unbilled_only).toBe(true)
    })
    expect(await screen.findByText('Due in 7 days')).toBeInTheDocument()
    // The window the page opened on is the default, so there is nothing to clear.
    expect(screen.queryByTitle('Clear filters')).not.toBeInTheDocument()
  })

  it('keeps the closed cycle until its due date, then moves to the open one', async () => {
    vi.setSystemTime(new Date('2026-12-11T12:00:00'))
    const { unmount } = await renderPage()
    await waitFor(() => expect(txCalls().at(-1)!.from).toBe('2026-11-04'))
    expect(await screen.findByText('Due today')).toBeInTheDocument()
    unmount()

    vi.clearAllMocks()
    api.accounts.get.mockResolvedValue(closeDayCard)
    api.accounts.list.mockResolvedValue([closeDayCard])
    api.accounts.bills.mockResolvedValue([novemberBill])
    api.accounts.summary.mockResolvedValue({
      monthly_income: 0, monthly_expenses: 0, projected_income: 0, projected_expenses: 0,
    })
    api.transactions.list.mockResolvedValue({ items: [], total: 0 })
    vi.setSystemTime(new Date('2026-12-12T12:00:00'))
    await renderPage()
    await waitFor(() => {
      const last = txCalls().at(-1)!
      expect(last.from).toBe('2026-12-04')
      expect(last.to).toBe('2027-01-03')
    })
    expect(screen.queryByTitle('Clear filters')).not.toBeInTheDocument()
  })

  it('never reopens a cycle the newest bill already covers', async () => {
    // December's bill is published with its due date moved back to the 9th,
    // so on the 10th no bill is due ahead, yet the card's due day (11) still
    // is. The page moves on to the open cycle instead of the billed one.
    const decemberBill = {
      ...novemberBill, id: 'bill-dec', external_id: 'd', due_date: '2026-12-09',
    }
    api.accounts.bills.mockResolvedValue([novemberBill, decemberBill])
    vi.setSystemTime(new Date('2026-12-10T12:00:00'))
    await renderPage()

    await waitFor(() => {
      const last = txCalls().at(-1)!
      expect(last.from).toBe('2026-12-04')
      expect(last.to).toBe('2027-01-03')
    })
  })
})

describe('credit card default window with an overdue bill', () => {
  // Closes on the 25th, bills due on the 5th. December's R$ 1,000.00 bill is
  // past its due date and nothing paid it; January's has not closed yet.
  const overdueCard = { ...account, statement_close_day: 25, payment_due_day: 5 }
  const novemberBill = {
    id: 'bill-nov', account_id: 'acc-1', external_id: 'n', due_date: '2026-11-05',
    total_amount: 640, currency: 'BRL', minimum_payment: null,
  }
  const decemberBill = {
    id: 'bill-dec', account_id: 'acc-1', external_id: 'd', due_date: '2026-12-05',
    total_amount: 1000, currency: 'BRL', minimum_payment: null,
  }
  const settlement = (status: 'open' | 'paid') => ({
    due_date: '2026-12-05', total_amount: 1000, currency: 'BRL', status,
    paid_amount: status === 'paid' ? 1000 : 0, pending_amount: 0,
    remaining_amount: status === 'paid' ? 0 : 1000,
    last_payment_date: status === 'paid' ? '2026-12-04' : null,
  })

  function mockCard(currentBill: ReturnType<typeof settlement> | null) {
    const card = { ...overdueCard, current_bill: currentBill, next_due_date: '2027-01-05' }
    api.accounts.get.mockResolvedValue(card)
    api.accounts.list.mockResolvedValue([card])
    api.accounts.bills.mockResolvedValue([novemberBill, decemberBill])
    vi.setSystemTime(new Date('2026-12-17T12:00:00'))
  }

  it('opens the bill that is overdue and unpaid', async () => {
    mockCard(settlement('open'))
    await renderPage()

    // Before the fix the page opened on January's cycle and said "Due in 19 days".
    await waitFor(() => {
      const last = txCalls().at(-1)!
      expect(last.bill_id).toBe('bill-dec')
      expect(last.from).toBe('2026-11-06')
      expect(last.to).toBe('2026-12-05')
    })
    expect(await screen.findByText('Overdue by 12 days')).toBeInTheDocument()
    expect(screen.queryByText('Due in 19 days')).not.toBeInTheDocument()
    expect(screen.queryByTitle('Clear filters')).not.toBeInTheDocument()
  })

  it('counts the overdue days from the bill\'s own due date when no bill is published', async () => {
    // The bank moved the due date to Monday 2026-12-07; the card's due day is
    // the 5th. Without a published bill the window comes from cycle math, but
    // the due date shown is still the bill's.
    mockCard({ ...settlement('open'), due_date: '2026-12-07' })
    api.accounts.bills.mockResolvedValue([])
    await renderPage()

    expect(await screen.findByText('Overdue by 10 days')).toBeInTheDocument()
    expect(screen.queryByText('Overdue by 12 days')).not.toBeInTheDocument()
  })

  it('opens the open cycle as before once that bill is paid', async () => {
    mockCard(settlement('paid'))
    await renderPage()

    await waitFor(() => {
      const last = txCalls().at(-1)!
      expect(last.bill_id).toBeUndefined()
      // January's bill: the cycle that closes on 2026-12-25.
      expect(last.from).toBe('2026-11-25')
      expect(last.to).toBe('2026-12-24')
    })
  })
})

describe('credit card due date of the cycle after the newest bill', () => {
  const paid = (due_date: string) => ({
    due_date, total_amount: 1000, currency: 'BRL', status: 'paid' as const,
    paid_amount: 1000, pending_amount: 0, remaining_amount: 0, last_payment_date: due_date,
  })

  function mockCard(card: Record<string, unknown>, bills: unknown[], today: string) {
    const full = { ...account, ...card }
    api.accounts.get.mockResolvedValue(full)
    api.accounts.list.mockResolvedValue([full])
    api.accounts.bills.mockResolvedValue(bills)
    vi.setSystemTime(new Date(today + 'T12:00:00'))
  }

  it('keeps the card\'s due date on the next cycle when the unpublished bill is near it', async () => {
    // The bank moved the paid February bill to the 19th; the next cycle is
    // due on March 5, 14 days later, and is not that bill.
    mockCard(
      { statement_close_day: 25, payment_due_day: 5, current_bill: paid('2027-02-19'), next_due_date: '2027-03-05' },
      [], '2027-02-25',
    )
    await renderPage()

    expect(await screen.findByText('Due in 8 days')).toBeInTheDocument()
  })

  it('does not lend a published bill\'s payment to the cycle after it', async () => {
    // The due day moved from the 16th to the 1st after the February 16 bill
    // was published and paid; the open cycle is due on March 1.
    const februaryBill = {
      id: 'bill-feb', account_id: 'acc-1', external_id: 'f', due_date: '2026-02-16',
      total_amount: 1000, currency: 'BRL', minimum_payment: null,
    }
    mockCard(
      { statement_close_day: 25, payment_due_day: 1, current_bill: paid('2026-02-16'), next_due_date: '2026-03-01' },
      [februaryBill], '2026-02-20',
    )
    await renderPage()

    expect(await screen.findByText('Due in 9 days')).toBeInTheDocument()
  })
})
