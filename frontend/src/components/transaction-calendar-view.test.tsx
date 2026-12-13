import { useState, type ComponentProps } from 'react'
import { screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import { TransactionCalendarView } from '@/components/transaction-calendar-view'
import { renderWithProviders, t } from '@/test/utils'
import type { TransactionCalendarDay, TransactionCalendarItem } from '@/types'

vi.mock('@/hooks/use-timezone', () => ({ useEffectiveTimezone: () => 'UTC' }))

const item: TransactionCalendarItem = {
  kind: 'actual',
  id: 'expense',
  recurring_id: null,
  date: '2026-07-02',
  description: 'Grocery shopping',
  amount: 25,
  amount_primary: null,
  currency: 'USD',
  type: 'debit',
  account_id: null,
  account_name: null,
  category_id: null,
  category_name: null,
  category_icon: null,
  category_color: null,
  status: 'posted',
  source: 'manual',
  transfer_pair_id: null,
  is_transfer: false,
  is_ignored: false,
  exclude_from_pnl: false,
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

function MobileCalendar({ onOpenTransaction = vi.fn() }: {
  onOpenTransaction?: ComponentProps<typeof TransactionCalendarView>['onOpenTransaction']
}) {
  const [selectedDate, setSelectedDate] = useState(emptyDay.date)
  return (
    <TransactionCalendarView
      calendar={{
        month: '2026-07-01',
        currency: 'USD',
        account_ids: null,
        days: [
          emptyDay,
          {
            ...emptyDay,
            date: item.date,
            ending_balance: 75,
            expense: 25,
            actual_expense: 25,
            actual_count: 1,
            has_expense: true,
            items: [item],
          },
        ],
      }}
      isLoading={false}
      locale="en-US"
      dateLocale="en-US"
      mask={(value) => value}
      selectedDate={selectedDate}
      onSelectedDateChange={setSelectedDate}
      onOpenTransaction={onOpenTransaction}
      userCurrency="USD"
      dateBasis="reporting"
      onDateBasisChange={vi.fn()}
    />
  )
}

beforeEach(() => {
  const matchMedia = window.matchMedia
  vi.spyOn(window, 'matchMedia').mockImplementation((query) => ({
    ...matchMedia(query),
    matches: query === '(width < 64rem)',
  }))
})

afterEach(() => vi.restoreAllMocks())

it('shows the selected day in a mobile dialog and returns focus to the date on close', async () => {
  const { user } = renderWithProviders(<MobileCalendar />)
  const date = screen.getByRole('button', { name: /July 2, 2026/ })
  expect(screen.queryByRole('dialog')).not.toBeInTheDocument()

  await user.click(date)
  const details = screen.getByRole('dialog', { name: 'Thursday, July 2' })
  expect(within(details).getByRole('button', { name: /Grocery shopping/ })).toBeVisible()

  await user.click(within(details).getByRole('button', { name: t('common.close') }))
  await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
  await waitFor(() => expect(date).toHaveFocus())
  expect(date).toHaveAttribute('aria-pressed', 'true')
})

it('passes the calendar date as the focus target when a transaction opens', async () => {
  const onOpenTransaction = vi.fn()
  const { user } = renderWithProviders(<MobileCalendar onOpenTransaction={onOpenTransaction} />)
  const date = screen.getByRole('button', { name: /July 2, 2026/ })
  await user.click(date)
  const details = screen.getByRole('dialog', { name: 'Thursday, July 2' })
  await user.click(within(details).getByRole('button', { name: /Grocery shopping/ }))

  expect(onOpenTransaction).toHaveBeenCalledWith(item.id, date)
  await waitFor(() => expect(details).not.toBeInTheDocument())
  expect(date).toBeInTheDocument()
})
