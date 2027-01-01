/** The "Bill total" headline of a credit card and its comparison with the
 * bill before (#2557): a closed bill the bank published is what is owed. */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor, within } from '@testing-library/react'

import AccountDetailPage from '@/pages/account-detail'
import { formatCurrency } from '@/lib/format'
import { renderWithProviders, t } from '@/test/utils'
import type { BillSettlement, CreditCardBill } from '@/types'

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

function settlement(due_date: string, total: number): BillSettlement {
  return {
    due_date, total_amount: total, currency: 'BRL', status: 'open',
    paid_amount: 0, pending_amount: 0, remaining_amount: total, last_payment_date: null,
  }
}

function bill(due_date: string, total: number, closed = true): CreditCardBill {
  return {
    id: `bill-${due_date}`, account_id: 'acc-1', external_id: due_date, due_date,
    total_amount: total, currency: 'BRL', minimum_payment: null,
    settlement: closed ? settlement(due_date, total) : null,
  }
}

function renderCard(bills: CreditCardBill[], currency = 'BRL') {
  const current = bills.at(-1)?.settlement ?? null
  const account = {
    id: 'acc-1', name: 'Card', type: 'credit_card', currency, balance: -1000, current_balance: -1000,
    is_active: true, credit_limit: 5000, statement_close_day: 30, payment_due_day: 10,
    next_due_date: '2026-05-10', current_bill: current,
  }
  api.accounts.get.mockResolvedValue(account)
  api.accounts.list.mockResolvedValue([account])
  api.accounts.bills.mockResolvedValue(bills)
  return renderWithProviders(<AccountDetailPage />, { route: '/accounts/acc-1', path: '/accounts/:id' })
}

/** The figure under the "Bill total" label. */
async function headline() {
  const label = await screen.findByText(t('accounts.cycleBillTotal'))
  return label.nextElementSibling as HTMLElement
}

/** The cycle's rows under the headline: the label, then the figure on a
 * line of its own, so a narrow card never cuts it off (#1145). */
const cycleSpending = (amount: number) => (_: string, node: Element | null) =>
  node?.previousElementSibling?.textContent === t('accounts.cycleSpending') && node.textContent === brl(amount)

beforeEach(() => {
  vi.clearAllMocks()
  vi.setSystemTime(new Date('2026-05-08T12:00:00'))
  // The cycle's rows: 1,300 of purchases plus 50 the bank put on another
  // bill. The 300 paid ahead is a transfer, so it never reduces them.
  api.accounts.summary.mockResolvedValue({
    monthly_income: 0, monthly_expenses: 1350, projected_income: 0, projected_expenses: 1350,
  })
  api.transactions.list.mockResolvedValue({ items: [], total: 0 })
  api.dashboard.projectedTransactions.mockResolvedValue([])
  api.categories.list.mockResolvedValue([])
  api.categoryGroups.list.mockResolvedValue([])
})

describe('credit card bill total', () => {
  it('leads with the bill the bank published, the rows beside it', async () => {
    renderCard([bill('2026-04-10', 900), bill('2026-05-10', 1000)])

    await waitFor(async () => expect(await headline()).toHaveTextContent(brl(1000)))
    expect(screen.getByText(cycleSpending(1350))).toBeInTheDocument()
    // The strip must not display the rows' sum as the historical bill.
    // Match the month followed by the amount, not the month-only date picker.
    expect(await screen.findByRole('button', { name: /^Apr 2026 .+/ })).toHaveTextContent(brl(900))
    expect(await screen.findByRole('button', { name: /^May 2026 .+/ })).toHaveTextContent(brl(1000))
  })

  it('compares the published bill with the one before on the same measure', async () => {
    renderCard([bill('2026-04-10', 900), bill('2026-05-10', 1000)])

    // 1,000 against 900, not the rows' 1,350 against 900 (+50%).
    expect(await screen.findByText('+11%')).toBeInTheDocument()
    expect(screen.queryByText('+50%')).not.toBeInTheDocument()
  })

  it.each([
    [1004, '+0%'],
    [996, '-0%'],
  ])('keeps the direction of a change that rounds to zero (%s against 1,000)', async (total, change) => {
    // A formatter that signs "except zero" wrote both as a bare "0%".
    renderCard([bill('2026-04-10', 1000), bill('2026-05-10', total)])

    expect(await screen.findByText(change)).toBeInTheDocument()
  })

  it('keeps a negative bill with its minus sign and the available credit label whole until the row fits three figures', async () => {
    // Credit above the purchases: the bank published a negative bill.
    renderCard([bill('2026-04-10', 900), bill('2026-05-10', -1234.56)])

    const value = await headline()
    await waitFor(() => expect(value).toHaveTextContent(brl(-1234.56)))
    // In a third of a phone the figure broke after its minus sign.
    expect(value).toHaveClass('whitespace-nowrap')
    // So the bill takes the whole row and the other two cards share the next
    // one, until the row itself is wide enough for three seven-digit figures.
    // Three in a row from sm (640 px window) still cut "R$ 8.765.432,10".
    const row = screen.getByTestId('card-summary-row')
    expect(row).toHaveClass('grid-cols-2', '@4xl:grid-cols-3')
    expect(row).not.toHaveClass('grid-cols-3')
    expect(row).not.toHaveClass('sm:grid-cols-3')
    // The row's own width decides, so the desktop sidebar is counted.
    expect(row.parentElement).toHaveClass('@container')
    expect(value.parentElement).toHaveClass('col-span-2', '@4xl:col-span-1')
    expect(value.parentElement).not.toHaveClass('sm:col-span-1')
    // "Available credit" and its tag wrap instead of being cut.
    const label = within(row).getByText(t('accounts.availableCredit')).parentElement!
    expect(label).toHaveClass('flex-wrap')
    expect(label).not.toHaveClass('truncate')
    expect(label.nextElementSibling).toHaveClass('whitespace-nowrap')
  })

  it('keeps the rows beside a bill in another currency, even at the same figure', async () => {
    const usd = (b: CreditCardBill): CreditCardBill => ({
      ...b, currency: 'USD', settlement: b.settlement && { ...b.settlement, currency: 'USD' },
    })
    api.accounts.summary.mockResolvedValue({
      monthly_income: 0, monthly_expenses: 5000, projected_income: 0, projected_expenses: 5000,
      projected_expenses_primary: 1000, fx_fallback: false,
    })
    const { user } = renderCard([usd(bill('2026-04-10', 900)), usd(bill('2026-05-10', 1000))], 'USD')

    await waitFor(async () => expect(await headline()).toHaveTextContent(formatCurrency(1000, 'USD', 'en-US')))
    const primary = await screen.findByRole('button', { name: 'BRL' })
    await waitFor(() => expect(primary).toBeEnabled())
    await user.click(primary)
    // 1,000 USD owed, 1,000 BRL of rows: both stay on screen.
    expect(await screen.findByText(cycleSpending(1000))).toBeInTheDocument()
  })

  it('labels a published statement with its own currency in the timeline', async () => {
    const previous = bill('2026-04-10', 900)
    const current = bill('2026-05-10', 1000)
    renderCard([previous, { ...current, currency: 'USD' }])

    expect(await screen.findByRole('button', { name: /^Apr 2026 .+/ })).toHaveTextContent(brl(900))
    const may = await screen.findByRole('button', { name: /^May 2026 .+/ })
    expect(within(may).getByText(formatCurrency(1000, 'USD', 'en-US'), { exact: true })).toBeInTheDocument()
  })

  it('never cuts the cycle spending off on a narrow card', async () => {
    renderCard([bill('2026-04-10', 900), bill('2026-05-10', 1000)])

    const figure = await screen.findByText(cycleSpending(1350))
    const label = figure.previousElementSibling as HTMLElement
    for (const node of [figure, label, figure.parentElement as HTMLElement]) {
      expect(node.className).not.toMatch(/\btruncate\b/)
    }
  })

  it('shows the rows while the bill is still open for purchases', async () => {
    renderCard([bill('2026-04-10', 900), bill('2026-05-10', 1000, false)])

    await waitFor(async () => expect(await headline()).toHaveTextContent(brl(1350)))
    expect(screen.queryByText(cycleSpending(1350))).not.toBeInTheDocument()
    expect(await screen.findByRole('button', { name: /^Apr 2026 .+/ })).toHaveTextContent(brl(900))
    await waitFor(() => expect(screen.getByRole('button', { name: /^May 2026 .+/ })).toHaveTextContent(brl(1350)))
  })

  it('leads with a bill already due even when its close is unknown', async () => {
    // No settlement: neither the bank nor the card gives the close day.
    renderCard([bill('2026-04-08', 900, false), bill('2026-05-08', 1000, false)])

    await waitFor(async () => expect(await headline()).toHaveTextContent(brl(1000)))
    expect(screen.getByText(cycleSpending(1350))).toBeInTheDocument()
    expect(screen.getByText('+11%')).toBeInTheDocument()
    expect(await screen.findByRole('button', { name: /^May 2026 .+/ })).toHaveTextContent(brl(1000))
  })

  it('takes the credit earlier cycles left off a card without bills', async () => {
    // 100 spent and 25 refunded now, 25 left from last month: owe 50 (#2345).
    api.accounts.summary.mockResolvedValue({
      monthly_income: 25, monthly_expenses: 75, projected_income: 25, projected_expenses: 75,
      carried_credit: 25,
    })
    renderCard([])

    await waitFor(async () => expect(await headline()).toHaveTextContent(brl(50)))
    expect(screen.getByText(cycleSpending(75))).toBeInTheDocument()
  })

  it('compares with the cycle before net of the credit it carried', async () => {
    // Last cycle: 75 spent with 25 carried in, a bill of 50. This one: 100.
    api.accounts.summary.mockImplementation(async (...args: unknown[]) => (
      args.length === 3
        ? { monthly_income: 0, monthly_expenses: 75, projected_income: 0, projected_expenses: 75, carried_credit: 25 }
        : { monthly_income: 0, monthly_expenses: 100, projected_income: 0, projected_expenses: 100, carried_credit: 0 }
    ))
    renderCard([])

    await waitFor(async () => expect(await headline()).toHaveTextContent(brl(100)))
    expect(await screen.findByText('+100%')).toBeInTheDocument()
    expect(screen.queryByText('+33%')).not.toBeInTheDocument()
  })

  it('leaves the bill the bank published as it is, credit or not', async () => {
    api.accounts.summary.mockResolvedValue({
      monthly_income: 0, monthly_expenses: 1350, projected_income: 0, projected_expenses: 1350,
      carried_credit: 200,
    })
    renderCard([bill('2026-04-10', 900), bill('2026-05-10', 1000)])

    await waitFor(async () => expect(await headline()).toHaveTextContent(brl(1000)))
  })

  it('keeps a card without published bills on its rows', async () => {
    renderCard([])

    await waitFor(async () => expect(await headline()).toHaveTextContent(brl(1350)))
    expect(screen.queryByText(cycleSpending(1350))).not.toBeInTheDocument()
  })
})
