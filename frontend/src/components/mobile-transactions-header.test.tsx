/**
 * Below 768 px the Transactions page has one fixed header instead of the page
 * title, the desktop actions and the totals at the end of the list.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor } from '@testing-library/react'
import { Link } from 'react-router-dom'

import TransactionsPage from '@/pages/transactions'
import { renderWithProviders } from '@/test/utils'
import type { Transaction } from '@/types'

const viewport = vi.hoisted(() => ({ mobile: true }))
const api = vi.hoisted(() => ({
  transactions: { list: vi.fn(), calendar: vi.fn(), update: vi.fn(), delete: vi.fn(), create: vi.fn() },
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
  timezones: { list: vi.fn() },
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
  timezones: api.timezones,
}))
vi.mock('@/hooks/use-mobile', () => ({ useIsMobile: () => viewport.mobile }))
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

function tx(over: Partial<Transaction> & { id: string; description: string }): Transaction {
  return {
    user_id: 'user-1', account_id: 'acc-1', category_id: null, category: null,
    external_id: null, original_description: null, amount: 1, currency: 'BRL',
    date: '2026-04-05', type: 'debit', source: 'manual', status: 'posted',
    payee: null, payee_id: null, payee_name: null, notes: null,
    transfer_pair_id: null, transfer_counterpart: null, amount_primary: null,
    fx_rate_used: null, fx_fallback: false, installment_number: null,
    total_installments: null, installment_total_amount: null,
    installment_purchase_date: null, installment_series_id: null, bill_id: null,
    effective_bill_date: null, splits: [], is_ignored: false,
    ...over,
    reporting_date_override: over.reporting_date_override ?? null,
  }
}

beforeEach(() => {
  vi.clearAllMocks()
  vi.setSystemTime(new Date('2026-04-20T12:00:00'))
  viewport.mobile = true
  api.transactions.list.mockResolvedValue({
    items: [tx({ id: 'tx-rent', description: 'April rent', date: '2026-04-05' })],
    total: 1, page: 1, limit: 50,
    summary: { income: 100, expense: 40, net: 60, excluded: 0, currency: 'BRL' },
  })
  api.transactions.calendar.mockResolvedValue({ month: '2026-04-01', days: [], summary: {} })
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
  api.timezones.list.mockResolvedValue([])
})

describe('the top of the Transactions page', () => {
  const open = async () => {
    renderWithProviders(<TransactionsPage />, { route: '/transactions', path: '/transactions' })
    await screen.findByText('April rent')
  }

  it('is one header on a phone: one month control, menu and add, and the totals once', async () => {
    await open()

    expect(screen.getByRole('heading', { level: 1, name: 'Transactions' })).toHaveClass('sr-only')
    expect(screen.getAllByRole('button', { name: 'Previous month' })).toHaveLength(1)
    // The whole text: the compact "04/2026" is not drawn beside it.
    expect(screen.getByRole('button', { name: 'April 2026' }).textContent).toBe('April 2026')
    expect(screen.getAllByRole('button', { name: 'More actions' })).toHaveLength(1)
    expect(screen.getAllByRole('button', { name: 'Add Transaction' })).toHaveLength(1)
    expect(screen.getByRole('button', { name: /^Income/ })).toBeInTheDocument()
    expect(screen.getAllByText('Income')).toHaveLength(1)
    expect(screen.queryByTestId('transactions-page-actions')).not.toBeInTheDocument()
  })

  it('stays as it was from 768 px up', async () => {
    viewport.mobile = false
    await open()

    expect(screen.getByRole('heading', { level: 1, name: 'Transactions' })).not.toHaveClass('sr-only')
    expect(screen.getByTestId('transactions-page-actions')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /^Income/ })).not.toBeInTheDocument()
    expect(screen.getByText('Income')).toBeInTheDocument()
  })

  it('draws the chips of the active filters outside the fixed header', async () => {
    renderWithProviders(<TransactionsPage />, { route: '/transactions?type=debit', path: '/transactions' })

    const chip = (await screen.findByText('Type:')).closest('button')!
    const header = screen.getByRole('heading', { level: 1 }).parentElement!
    expect(header).not.toContainElement(chip)
  })

  it.each([
    { url: '?type=debit', count: '1' },
    { url: '?account_id=a,b,c&category_id=x,y&uncategorized=1&tags=%23one,%23two', count: '3' },
    { url: '?linked_card_id=a,b&tags=%23one', count: '2' },
  ])('counts one per kind of filter on $url', async ({ url, count }) => {
    renderWithProviders(<TransactionsPage />, { route: `/transactions${url}`, path: '/transactions' })
    // The count is part of the name, not only of the badge.
    await waitFor(() =>
      expect(screen.getByRole('button', { name: `Filters (${count})` })).toHaveTextContent(`Filters${count}`),
    )
  })

  it.each([
    { change: 'month', mobile: true, calls: [[0, 0]] },
    { change: 'month', mobile: false, calls: [] },
    { change: 'view', mobile: true, calls: [[0, 0]] },
  ])('starts another $change from the top only on a phone (mobile: $mobile)', async ({ change, mobile, calls }) => {
    viewport.mobile = mobile
    const scrollTo = vi.spyOn(window, 'scrollTo').mockImplementation(() => {})
    const { user } = renderWithProviders(<TransactionsPage />, { route: '/transactions?tags=%23one', path: '/transactions' })
    await screen.findByText('April rent')
    expect(scrollTo).not.toHaveBeenCalled()

    if (change === 'month') {
      await user.click(screen.getByRole('button', { name: 'Previous month' }))
      await waitFor(() => expect(api.transactions.list).toHaveBeenLastCalledWith(expect.objectContaining({ from: '2026-03-01' })))
    } else {
      await user.click(screen.getByRole('button', { name: 'More actions' }))
      await user.click(await screen.findByRole('menuitemradio', { name: 'Calendar' }))
      await waitFor(() => expect(api.transactions.calendar).toHaveBeenCalled())
    }
    expect(scrollTo.mock.calls).toEqual(calls)
    scrollTo.mockRestore()
  })

  // The link clears the month, which is a change of filters too.
  it('leaves the scroll to the row a link asks for, and only that once', async () => {
    const scrollTo = vi.spyOn(window, 'scrollTo').mockImplementation(() => {})
    const { user } = renderWithProviders(
      <>
        <Link to="/transactions?highlight=tx-rent">Open the rent</Link>
        <TransactionsPage />
      </>,
      { route: '/transactions', path: '/transactions' },
    )
    await screen.findByText('April rent')

    await user.click(screen.getByRole('link', { name: 'Open the rent' }))
    await waitFor(() => expect(api.transactions.list).toHaveBeenLastCalledWith(expect.objectContaining({ from: undefined })))
    expect(scrollTo).not.toHaveBeenCalled()

    await user.click(screen.getByRole('button', { name: 'Previous month' }))
    await waitFor(() => expect(scrollTo.mock.calls).toEqual([[0, 0]]))
    scrollTo.mockRestore()
  })
})
