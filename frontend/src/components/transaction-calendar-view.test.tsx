import { screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import { accounts, admin, categories, categoryGroups, currencies, groups, info, payees, recurring, rules, settings, transactions } from '@/lib/api'
import TransactionsPage from '@/pages/transactions'
import { renderWithProviders, t } from '@/test/utils'
import type { Transaction, TransactionCalendarDay, TransactionCalendarResponse } from '@/types'

vi.mock('@/contexts/auth-context', () => ({ useAuth: () => ({ user: null }) }))
vi.mock('@/contexts/workspace-context', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/contexts/workspace-context')>(),
  useWorkspace: () => ({ canWrite: true, hasModule: () => false }),
}))
vi.mock('@/contexts/collection-filter-context', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/contexts/collection-filter-context')>(),
  useCollectionFilter: () => ({ collections: [], activeAccountIds: null }),
}))
vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => 'en-US',
  useDateLocale: () => 'en-US',
  useDisplayLocaleSettled: () => true,
  useDisplayLocaleFailed: () => false,
}))
vi.mock('@/hooks/use-timezone', () => ({
  useEffectiveTimezone: () => 'UTC',
  useTimezones: () => ({ isPending: false }),
}))

const transaction: Transaction = {
  id: 'expense',
  user_id: 'user-1',
  date: '2026-07-02',
  description: 'Grocery shopping',
  original_description: null,
  external_id: null,
  amount: 25,
  amount_primary: null,
  fx_rate_used: null,
  fx_fallback: false,
  currency: 'USD',
  type: 'debit',
  account_id: null,
  category: null,
  category_id: null,
  status: 'posted',
  source: 'manual',
  notes: null,
  payee: null,
  payee_id: null,
  payee_name: null,
  transfer_pair_id: null,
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
}

const emptyDay: TransactionCalendarDay = {
  date: '2026-07-01',
  in_month: true,
  ending_balance: 100,
  income: 0,
  expense: 0,
  transfer_net: 0,
  actual_income: 0,
  actual_expense: 0,
  actual_transfer_net: 0,
  projected_income: 0,
  projected_expense: 0,
  projected_transfer_net: 0,
  actual_count: 0,
  projected_count: 0,
  has_income: false,
  has_expense: false,
  has_transfer: false,
  items: [],
}

const calendar: TransactionCalendarResponse = {
  month: '2026-07-01',
  currency: 'USD',
  account_ids: null,
  days: [
    emptyDay,
    {
      ...emptyDay,
      date: transaction.date,
      ending_balance: 75,
      expense: 25,
      actual_expense: 25,
      actual_count: 1,
      has_expense: true,
      items: [{
        ...transaction,
        kind: 'actual',
        recurring_id: null,
        account_name: null,
        category_name: null,
        category_icon: null,
        category_color: null,
        is_transfer: false,
        exclude_from_pnl: false,
      }],
    },
  ],
}

function renderMobileCalendar() {
  return renderWithProviders(<TransactionsPage />, {
    route: '/transactions?view=calendar&from=2026-07-01&to=2026-07-31',
  })
}

beforeEach(() => {
  const matchMedia = window.matchMedia
  vi.spyOn(window, 'matchMedia').mockImplementation((query) => ({
    ...matchMedia(query),
    matches: query === '(width < 64rem)' || query === '(max-width: 767px)',
  }))
  vi.spyOn(transactions, 'calendar').mockResolvedValue(calendar)
  vi.spyOn(transactions, 'get').mockResolvedValue(transaction)
  vi.spyOn(transactions, 'list').mockResolvedValue({ items: [transaction], total: 1, page: 1, limit: 20 })
  vi.spyOn(transactions.attachments, 'list').mockResolvedValue([])
  vi.spyOn(accounts, 'list').mockResolvedValue([])
  vi.spyOn(accounts, 'linkedCards').mockResolvedValue([])
  vi.spyOn(admin, 'accountingMode').mockResolvedValue({ mode: 'cash' })
  vi.spyOn(categories, 'list').mockResolvedValue([])
  vi.spyOn(categories, 'listIncludingHidden').mockResolvedValue([])
  vi.spyOn(categoryGroups, 'list').mockResolvedValue([])
  vi.spyOn(categoryGroups, 'listIncludingHidden').mockResolvedValue([])
  vi.spyOn(currencies, 'list').mockResolvedValue([])
  vi.spyOn(groups, 'list').mockResolvedValue([])
  vi.spyOn(info, 'get').mockResolvedValue({ features: { agents: false } })
  vi.spyOn(payees, 'list').mockResolvedValue([])
  vi.spyOn(recurring, 'list').mockResolvedValue([])
  vi.spyOn(rules, 'list').mockResolvedValue([])
  vi.spyOn(settings, 'attachments').mockResolvedValue({
    allowed_extensions: [], max_file_size_mb: 10, max_attachments_per_transaction: 10,
  })
})

afterEach(() => vi.restoreAllMocks())

it('shows the selected day in a mobile dialog and returns focus to the date on close', async () => {
  const { user } = renderMobileCalendar()
  const date = await screen.findByRole('button', { name: /July 2, 2026/ })
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument()

  await user.click(date)
  const details = await screen.findByRole('dialog', { name: 'Thursday, July 2' })
  expect(within(details).getByRole('button', { name: /Grocery shopping/ })).toBeVisible()

  await user.click(within(details).getByRole('button', { name: t('common.close') }))
  await waitFor(() => expect(details).not.toBeInTheDocument())
  await waitFor(() => expect(date).toHaveFocus())
  expect(date).toHaveAttribute('aria-pressed', 'true')
})

it('returns focus to the selected date after closing the transaction editor', async () => {
  const { user } = renderMobileCalendar()
  const date = await screen.findByRole('button', { name: /July 2, 2026/ })
  await user.click(date)
  const details = await screen.findByRole('dialog', { name: 'Thursday, July 2' })
  await user.click(within(details).getByRole('button', { name: /Grocery shopping/ }))

  const editor = await screen.findByRole('dialog', { name: t('common.edit') })
  expect(within(editor).getByDisplayValue(transaction.description)).toBeVisible()
  await user.keyboard('{Escape}')

  await waitFor(() => expect(editor).not.toBeInTheDocument())
  await waitFor(() => expect(date).toHaveFocus())
})
