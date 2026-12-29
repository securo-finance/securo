import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'

import type { DashboardScope } from '@/components/dashboard-widgets'
import { MonthSheetDetail, MonthSheetStory } from '@/components/month-sheet'
import { monthRange } from '@/lib/month-utils'
import { WorkspaceContext } from '@/contexts/workspace-context'
import { formatCurrency } from '@/lib/format'
import { renderWithProviders, t } from '@/test/utils'
import type { MonthSheet, MonthSheetRow } from '@/types'

const api = vi.hoisted(() => ({
  dashboard: { monthSheet: vi.fn() },
  transactions: { update: vi.fn() },
}))
vi.mock('@/lib/api', () => api)
vi.mock('@/hooks/use-display-locale', () => ({ useDisplayLocale: () => 'en-US', useDateLocale: () => 'en-US' }))
vi.mock('@/hooks/use-privacy-mode', () => ({ usePrivacyMode: () => ({ mask: (v: string) => v, privacyMode: false, MASK: '••••' }) }))

const usd = (value: number) => formatCurrency(value, 'USD', 'en-US')
const scope: DashboardScope = { month: '2026-11', activeAccountIds: null, activeWalletIds: null, noAccounts: false, currency: 'USD' }

function row(overrides: Partial<MonthSheetRow>): MonthSheetRow {
  return {
    kind: 'variable', transaction_id: overrides.description ?? 'tx', recurring_id: null, account_id: 'a',
    description: 'Row', detail: null, date: '2026-11-03', amount: '10.00', settled_amount: '10.00',
    paid_outside_month: '0', remaining: '0.00', status: 'settled', can_settle: true, ...overrides,
  }
}

const section = (...rows: MonthSheetRow[]) => ({
  rows, total: String(rows.reduce((sum, one) => sum + Number(one.amount), 0)),
})

const gym = row({
  kind: 'fixed', transaction_id: null, recurring_id: 'gym', description: 'Gym', date: '2026-11-20',
  amount: '50.00', settled_amount: '0', remaining: '50.00', status: 'planned', can_settle: false,
})

function sheet(overrides: Partial<MonthSheet> = {}): MonthSheet {
  return {
    month: '2026-11-01', today: '2026-11-12', currency: 'USD',
    // The calendar month of `month`, unless a test says otherwise.
    start: overrides.month ?? '2026-11-01',
    end: monthRange((overrides.month ?? '2026-11-01').slice(0, 7)).to,
    income: section(row({ kind: 'income', description: 'Salary', date: '2026-11-02', amount: '1000.00' })),
    fixed: section(gym),
    cards: section(),
    variable: section(row({ description: 'Market', amount: '40.00' })),
    opening_balance: '100.00', result: '960.00', outside: '-200.00',
    outside_items: [{ name: 'Loan payment', category: 'Loan', date: '2026-11-05', amount: '-200.00' }],
    outside_ahead: [],
    days: [{ date: '2026-11-02', balance: '1100.00' }, { date: '2026-11-03', balance: '1060.00' }, { date: '2026-11-05', balance: '860.00' }],
    balance: '860.00', expected_balance: '810.00', ...overrides,
  }
}

function open(data: MonthSheet, { canWrite = true, accrual = false, onAccrualChange = vi.fn() } = {}) {
  api.dashboard.monthSheet.mockResolvedValue(data)
  return renderWithProviders(
    <WorkspaceContext.Provider value={{ canWrite } as never}>
      <MonthSheetDetail
        scope={{ ...scope, month: data.month.slice(0, 7) }}
        spending={<p>spending</p>}
        savings={<p>savings</p>}
        netWorth={<p>net worth</p>}
        accrual={accrual}
        onAccrualChange={onAccrualChange}
      />
    </WorkspaceContext.Provider>,
  )
}

const list = async (title: string) => {
  const heading = await screen.findByRole('heading', { name: t(`widgets.monthSheet.${title}`) })
  return heading.closest('section')!
}

beforeEach(() => vi.clearAllMocks())

describe('MonthSheetDetail', () => {
  it('splits the month into what is still to happen and what already did, newest first', async () => {
    open(sheet())

    const upcoming = await list('upcoming')
    expect(within(upcoming).getAllByRole('listitem')).toHaveLength(1)
    expect(within(upcoming).getByText('Gym')).toBeInTheDocument()
    const past = within(await list('past')).getAllByRole('listitem').map((item) => item.textContent)
    expect(past.map((text) => ['Loan payment', 'Market', 'Salary'].find((name) => text!.includes(name)))).toEqual(
      ['Loan payment', 'Market', 'Salary'],
    )
    expect(past[0]).toContain(`−${usd(200)}`)
    expect(past[2]).toContain(`+${usd(1000)}`)
  })

  it('draws the balance from what the month began with to what it should leave', async () => {
    open(sheet())

    const chart = await screen.findByRole('img', {
      name: t('widgets.monthSheet.chart', { opening: usd(100), closing: usd(810) }),
    })
    const lines = [...chart.querySelectorAll('path[stroke-width="2.5"]')]
    expect(lines).toHaveLength(2)
    const [solid, dashed] = lines.map((line) => line.getAttribute('d')!.slice(1).split(' L'))
    expect(lines.map((line) => line.hasAttribute('stroke-dasharray'))).toEqual([false, true])
    // What is expected goes on from where today's balance stands.
    expect(solid[0].startsWith('0 ')).toBe(true)
    expect(dashed[0]).toBe(solid.at(-1))
    expect(dashed.at(-1)!.startsWith('100 ')).toBe(true)

    chart.getBoundingClientRect = () => ({ left: 0, width: 300 }) as DOMRect
    fireEvent.pointerMove(chart, { clientX: 25 })
    expect(chart).toHaveTextContent(`Nov 03${usd(1060)}`)
    expect(chart).toHaveTextContent(`Market−${usd(40)}`)
    fireEvent.pointerMove(chart, { clientX: 195 })
    expect(chart).toHaveTextContent(`Nov 20${usd(810)}`)
  })

  it('lets go of the day pointed at when the month changes', async () => {
    const october = sheet({ month: '2026-10-01', days: [], balance: '100.00', expected_balance: null })
    api.dashboard.monthSheet.mockImplementation(async (month: string) => (month === '2026-10-01' ? october : sheet()))
    const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity } } })
    client.setQueryData(['dashboard', 'month-sheet', '2026-11', null], sheet())
    const detail = (month: string) => (
      <QueryClientProvider client={client}>
        <WorkspaceContext.Provider value={{ canWrite: true } as never}>
          <MonthSheetDetail scope={{ ...scope, month }} spending={null} savings={null} netWorth={null} accrual={false} onAccrualChange={vi.fn()} />
        </WorkspaceContext.Provider>
      </QueryClientProvider>
    )
    const { rerender } = renderWithProviders(detail('2026-10'))
    const chart = await screen.findByRole('img', { name: /^Balance day by day/ })
    chart.getBoundingClientRect = () => ({ left: 0, width: 310 }) as DOMRect
    fireEvent.pointerMove(chart, { clientX: 309 })
    expect(chart).toHaveTextContent('Oct 31')

    rerender(detail('2026-11'))

    const next = await screen.findByRole('img', { name: t('widgets.monthSheet.chart', { opening: usd(100), closing: usd(810) }) })
    expect(next).not.toHaveTextContent('NaN')
  })

  // November has 30 days; the closing balance is labelled at its right end.
  it.each([
    ['income', 'mid-month', 15, true],
    ['income', 'with just enough room', 22, true],
    ['income', 'a day too late', 23, false],
    ['income', 'on the last day', 30, false],
    ['variable', 'with just enough room', 26, true],
    ['variable', 'a day too late', 27, false],
    ['variable', 'on the last day', 30, false],
  ] as const)('names a big %s day %s only if it clears the closing balance', async (group, _, day, named) => {
    const amount = group === 'income' ? 4000 : -4000
    open(sheet({
      income: section(), fixed: section(), variable: section(), outside_items: [], outside: '0', days: [],
      [group]: section(row({
        kind: group, date: `2026-11-${day}`, amount: '4000.00', settled_amount: '0', remaining: '4000.00', status: 'planned',
      })),
      opening_balance: '5000.00', balance: '5000.00', expected_balance: String(5000 + amount),
    }))

    const chart = await screen.findByRole('img', { name: /^Balance day by day/ })
    const name = within(chart).queryByText(t(`widgets.monthSheet.${group}`), { exact: false })
    expect(name !== null).toBe(named)
  })

  // jsdom does not lay out: the class is what keeps it off a narrow chart.
  it.each([
    [15, false],
    [16, true],
  ])('leaves today unnamed on a narrow chart late in the month: day %i', async (day, hidden) => {
    open(sheet({ today: `2026-11-${day}` }))

    const chart = await screen.findByRole('img', { name: /^Balance day by day/ })
    expect(within(chart).getByText(t('widgets.monthSheet.today')).classList.contains('hidden')).toBe(hidden)
  })

  it('counts the chart days from where a financial month starts', async () => {
    open(sheet({ start: '2026-10-21', end: '2026-11-20' }))

    const axis = (await screen.findByRole('figure')).lastElementChild!
    expect([...axis.children].map((tick) => tick.textContent)).toEqual(['21', '28', '4', '11', '18'])
  })

  it('keeps what never happened in a past month in sight', async () => {
    open(sheet({
      month: '2026-10-01', expected_balance: null, fixed: section(),
      variable: section(row({ description: 'Held', amount: '40.00', remaining: '40.00', status: 'waiting' })),
    }))

    expect(within(await list('waiting')).getByText('Held')).toBeInTheDocument()
    expect(within(await list('past')).queryByText('Held')).not.toBeInTheDocument()
  })

  it('counts a loan payment ahead among what is to come', async () => {
    open(sheet({
      expected_balance: '760.00',
      outside_ahead: [{ name: 'Next payment', category: 'Loan', date: '2026-11-25', amount: '-50.00' }],
    }))

    expect(within(await list('upcoming')).getByText('Next payment').closest('li')).toHaveTextContent(`−${usd(50)}`)
    expect(screen.getByRole('button', { name: /^Loan/ })).toHaveTextContent(usd(-250))
  })

  it('shows a bill no rate converts in its own currency', async () => {
    open(sheet({
      cards: { total: '0', rows: [row({
        kind: 'card', transaction_id: null, description: 'Card', date: '2026-11-25', amount: '90.00',
        settled_amount: '30.00', status: 'partial', can_settle: false, unconverted_currency: 'CHF',
      })] },
    }))

    const item = within(await list('upcoming')).getByText('Card').closest('li')!
    expect(item).toHaveTextContent(/−CHF\s60\.00/)
    expect(item).toHaveTextContent(t('assets.noFxRate'))
  })

  it('narrows both lists to one group, named by its only category', async () => {
    open(sheet())

    await userEvent.click(await screen.findByRole('button', { name: /^Loan/ }))

    expect(within(await list('past')).getAllByRole('listitem')).toHaveLength(1)
    expect(within(await list('upcoming')).getByText(t('widgets.monthSheet.nothingUpcoming'))).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: t('widgets.monthSheet.all') }))
    expect(within(await list('past')).getAllByRole('listitem')).toHaveLength(3)
  })

  it('shows a long month in part, and the rest on request', async () => {
    open(sheet({
      outside_items: [],
      variable: section(...Array.from({ length: 13 }, (_, index) => row({ description: `Market ${index}` }))),
    }))

    const past = await list('past')
    expect(within(past).getAllByRole('listitem')).toHaveLength(10)
    await userEvent.click(within(past).getByRole('button', { name: t('widgets.monthSheet.showMore', { n: 4 }) }))
    expect(within(past).getAllByRole('listitem')).toHaveLength(14)
  })

  it('marks a posted row as waiting, and offers it only to who can write', async () => {
    api.transactions.update.mockResolvedValue({})
    const { unmount } = open(sheet())

    await userEvent.click(await screen.findByRole('button', { name: `${t('widgets.monthSheet.markWaiting')}: Market` }))
    await waitFor(() => expect(api.transactions.update).toHaveBeenCalledWith('Market', { is_paid: false }))
    // A planned row is not in the ledger: there is nothing to mark.
    expect(screen.queryByRole('button', { name: /: Gym$/ })).not.toBeInTheDocument()
    unmount()

    open(sheet(), { canWrite: false })
    await list('past')
    expect(screen.queryByRole('button', { name: /: Market$/ })).not.toBeInTheDocument()
  })

  it('counts only what is left of a bill paid in part', async () => {
    open(sheet({
      cards: section(row({
        kind: 'card', transaction_id: null, description: 'Card', date: '2026-11-25', amount: '90.00',
        settled_amount: '30.00', remaining: '60.00', status: 'partial', can_settle: false,
      })),
    }))

    const item = within(await list('upcoming')).getByText('Card').closest('li')!
    expect(item).toHaveTextContent(`−${usd(60)}`)
    expect(item).toHaveTextContent(`${t('widgets.monthSheet.partial')} ${usd(30)}`)
    const chart = screen.getByRole('img', { name: /^Balance day by day/ })
    chart.getBoundingClientRect = () => ({ left: 0, width: 300 }) as DOMRect
    fireEvent.pointerMove(chart, { clientX: 245 })
    expect(chart).toHaveTextContent(`Card−${usd(60)}`)
  })

  const bill = (overrides: Partial<MonthSheetRow>) => row({
    kind: 'card', transaction_id: null, description: 'Card', date: '2026-11-20', amount: '90.00',
    settled_amount: '90.00', can_settle: false, ...overrides,
  })

  it.each([
    ['whole', '90.00', 'notFromAccounts', ''],
    ['in part', '30.00', 'partlyNotFromAccounts', `Card−${usd(60)}`],
  ])('keeps a bill paid %s from elsewhere listed, moving only what left these accounts this month', async (_, outside, note, moved) => {
    open(sheet({ cards: section(bill({ paid_outside_month: outside })) }))

    const item = within(await list('past')).getByText('Card').closest('li')!
    expect(item).toHaveTextContent(`−${usd(90)}`)
    expect(item).toHaveTextContent(t(`widgets.monthSheet.${note}`))
    const chart = screen.getByRole('img', { name: /^Balance day by day/ })
    chart.getBoundingClientRect = () => ({ left: 0, width: 300 }) as DOMRect
    fireEvent.pointerMove(chart, { clientX: 195 })
    expect(chart).toHaveTextContent('Nov 20')
    expect(chart.textContent!.match(/Card−\D*[\d.,]+/)?.[0] ?? '').toBe(moved)
  })

  it('lists a bill already paid in a month still ahead', async () => {
    open(sheet({
      month: '2026-12-01', balance: null, days: [], outside_items: [], outside: '0',
      cards: section(bill({ date: '2026-12-03', paid_outside_month: '90.00' })),
    }))

    expect(within(await list('past')).getByText('Card')).toBeInTheDocument()
  })

  it('carries an uncategorised bill left unpaid from an earlier month, from tomorrow on', async () => {
    open(sheet({
      expected_balance: '720.00',
      outside_ahead: [{ name: 'Old card', category: null, date: '2026-10-28', amount: '-90.00' }],
    }))

    const item = within(await list('upcoming')).getByText('Old card').closest('li')!
    expect(item).toHaveTextContent('Oct 28')
    expect(item).toHaveTextContent(`−${usd(90)}`)
    await userEvent.click(screen.getByRole('button', { name: new RegExp(`^${t('widgets.monthSheet.outside')}`) }))
    expect(within(await list('upcoming')).getByText('Old card')).toBeInTheDocument()

    // November 13 is tomorrow: the line already counts it, well before the 28th.
    const chart = screen.getByRole('img', { name: /^Balance day by day/ })
    chart.getBoundingClientRect = () => ({ left: 0, width: 300 }) as DOMRect
    fireEvent.pointerMove(chart, { clientX: 125 })
    expect(chart).toHaveTextContent(`Nov 13${usd(770)}`)
  })

  it('names a fall by what happened that day, not by a bill of an earlier month', async () => {
    const ahead = { date: '2026-11-20', amount: '3000.00', settled_amount: '0', remaining: '3000.00', status: 'planned' } as const
    open(sheet({
      income: section(), outside_items: [], outside: '0', days: [],
      fixed: section(row({ ...ahead, kind: 'fixed', amount: '2000.00', remaining: '2000.00' })), variable: section(row(ahead)),
      outside_ahead: [{ name: 'Old card', category: null, date: '2026-10-20', amount: '-4000.00' }],
      opening_balance: '9500.00', balance: '9500.00', expected_balance: '500.00',
    }))

    const chart = await screen.findByRole('img', { name: /^Balance day by day/ })
    expect(chart).toHaveTextContent(`${t('widgets.monthSheet.variable')}−${usd(5000)}`)
  })

  it('shows a month ahead only as what is to come', async () => {
    const ahead = { date: '2026-12-05', remaining: '40.00', status: 'waiting' } as const
    open(sheet({
      month: '2026-12-01', balance: null, days: [], outside_items: [], outside: '0',
      income: section(row({ kind: 'income', description: 'Salary', ...ahead })),
      variable: section(row({ description: 'Market', ...ahead })),
    }))

    expect(within(await list('upcoming')).getAllByRole('listitem')).toHaveLength(3)
    expect(screen.queryByRole('heading', { name: t('widgets.monthSheet.past') })).not.toBeInTheDocument()
  })

  it('keeps a row marked paid ahead among what is to come while its money has not moved', async () => {
    open(sheet({
      month: '2026-12-01', balance: null, days: [], outside_items: [], outside: '0',
      income: section(),
      fixed: section(),
      variable: section(row({
        description: 'Hosting', date: '2026-12-05', amount: '100.00', settled_amount: '100.00',
        remaining: '500.00', status: 'settled', unconverted_currency: 'CHF',
      })),
    }))

    expect(within(await list('upcoming')).getByText('Hosting')).toBeInTheDocument()
  })

  it('leaves the line out when the month is too far to have a balance', async () => {
    open(sheet({ month: '2028-06-01', balance: null, opening_balance: null, expected_balance: null, days: [] }))

    await list('upcoming')
    expect(screen.queryByRole('img', { name: /^Balance day by day/ })).not.toBeInTheDocument()
  })

  it('asks for the other accounting mode, and says what the current one counts', async () => {
    const onAccrualChange = vi.fn()
    open(sheet(), { onAccrualChange })

    expect(screen.getByText(t('widgets.monthSheet.purchaseHint'))).toBeInTheDocument()
    await userEvent.click(screen.getByRole('switch', { name: t('widgets.monthSheet.accrual') }))
    expect(onAccrualChange).toHaveBeenCalledWith(true)
  })

  it('says a failed load failed', async () => {
    api.dashboard.monthSheet.mockRejectedValue(new Error('down'))
    renderWithProviders(
      <WorkspaceContext.Provider value={{ canWrite: true } as never}>
        <MonthSheetDetail scope={scope} spending={null} savings={null} netWorth={null} accrual={false} onAccrualChange={vi.fn()} />
      </WorkspaceContext.Provider>,
    )

    expect(await screen.findByRole('button', { name: t('common.retry') })).toBeInTheDocument()
  })
})

describe('MonthSheetStory', () => {
  const salary = row({ kind: 'income', description: 'Salary', amount: '1000.00', remaining: '1000.00', status: 'planned' })
  it.each([
    ['one bill', {}, () => t('widgets.monthSheet.payOne', { name: 'Gym', amount: usd(50) })],
    ['several bills', { variable: section({ ...gym, description: 'Water' }) }, () => t('widgets.monthSheet.payMany', { amount: usd(100) })],
    ['one income', { fixed: section(), income: section(salary) }, () => t('widgets.monthSheet.receiveOne', { name: 'Salary', amount: usd(1000) })],
    ['both', { income: section(salary) }, () => t('widgets.monthSheet.payAndReceive', { pay: usd(50), receive: usd(1000) })],
    ['nothing', { fixed: section() }, () => t('widgets.monthSheet.nothingPending')],
    ['a past month', { expected_balance: null }, () => t('widgets.monthSheet.storyBegan', { opening: usd(100) })],
    ['a month ahead', { balance: null }, () => t('widgets.monthSheet.storyAhead', { opening: usd(100) })],
  ] as [string, Partial<MonthSheet>, () => string][])('tells what is missing: %s', (_, overrides, text) => {
    renderWithProviders(<MonthSheetStory sheet={sheet(overrides)} />)
    expect(screen.getByText(text())).toBeInTheDocument()
  })
})
