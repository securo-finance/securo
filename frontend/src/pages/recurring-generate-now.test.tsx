/**
 * "Generate now" on a recurring row (#2400): one bill's next occurrence,
 * whether or not its date has come.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor, within } from '@testing-library/react'

import RecurringPage from '@/pages/recurring'
import { renderWithProviders, t } from '@/test/utils'
import type { RecurringTransaction } from '@/types'

const api = vi.hoisted(() => ({
  categories: { list: vi.fn(), listIncludingHidden: vi.fn() },
  categoryGroups: { list: vi.fn() },
  accounts: { list: vi.fn() },
  currencies: { list: vi.fn() },
  payees: { list: vi.fn().mockResolvedValue([]) },
  recurring: {
    list: vi.fn(),
    generate: vi.fn(),
    generateNow: vi.fn(),
    recentPriceChanges: vi.fn(),
    monthSummary: vi.fn(),
  },
}))
const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn(), info: vi.fn() }))
const workspace = vi.hoisted(() => ({ canWrite: true }))

vi.mock('@/lib/api', () => api)
vi.mock('sonner', () => ({ toast }))
vi.mock('@/components/card-recurring-section', () => ({ CardRecurringSection: () => null }))

vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => 'en-US',
  useDateLocale: () => 'en-US',
  useDisplayLocaleSettled: () => true,
}))

vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { preferences: { currency_display: 'BRL' } } }),
}))

vi.mock('@/contexts/workspace-context', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/contexts/workspace-context')>()
  return { ...actual, useWorkspace: () => workspace }
})

const electricity: RecurringTransaction = {
  id: 'rt-electricity',
  user_id: 'u1',
  account_id: 'acct-1',
  category_id: null,
  description: 'Electricity',
  amount: 120,
  currency: 'BRL',
  type: 'debit',
  frequency: 'monthly',
  weekend_adjustment: 'none',
  day_of_month: null,
  business_day: null,
  count_saturdays: false,
  holiday_calendar: null,
  grace_days: 0,
  match_keywords: null,
  payee_id: null,
  follow_last_amount: false,
  amount_tolerance_percent: 0,
  start_date: '2026-01-10',
  end_date: null,
  is_active: true,
  auto_generate: true,
  next_occurrence: '2027-01-10',
  // A Sunday: the bill is due on the Monday after.
  next_due_date: '2027-01-11',
  amount_primary: null,
  fx_rate_used: null,
  source: null,
}

const paused: RecurringTransaction = {
  ...electricity,
  id: 'rt-gym',
  description: 'Gym',
  is_active: false,
}

function row(description: string) {
  const found = screen.getAllByRole('row').find((element) => within(element).queryByText(description))
  if (!found) throw new Error(`No table row for ${description}`)
  return found
}

const generateNow = (description: string) =>
  within(row(description)).getByRole('button', { name: t('recurring.generateNow') })

beforeEach(() => {
  vi.clearAllMocks()
  workspace.canWrite = true
  api.categories.list.mockResolvedValue([])
  api.categories.listIncludingHidden.mockResolvedValue([])
  api.categoryGroups.list.mockResolvedValue([])
  api.accounts.list.mockResolvedValue([])
  api.currencies.list.mockResolvedValue([])
  api.recurring.list.mockResolvedValue([electricity, paused])
  api.recurring.recentPriceChanges.mockResolvedValue([])
  api.recurring.monthSummary.mockResolvedValue({
    month: '2026-12-01',
    currency: 'BRL',
    income: '0.00',
    expenses: '120.00',
    net: '-120.00',
    transfer_count: 0,
    unconverted_count: 0,
  })
})

describe('Generate now on a recurring row', () => {
  it('generates that row only and names the date it stood for', async () => {
    api.recurring.generateNow.mockResolvedValue({
      generated: 1,
      linked: 0,
      recurring: { ...electricity, next_occurrence: '2027-02-10', next_due_date: '2027-02-10' },
    })
    const { user } = renderWithProviders(<RecurringPage />)
    await screen.findByText('Electricity')

    await user.click(generateNow('Electricity'))

    await waitFor(() => expect(api.recurring.generateNow).toHaveBeenCalledWith('rt-electricity'))
    expect(api.recurring.generate).not.toHaveBeenCalled()
    const date = new Date('2027-01-11T00:00:00').toLocaleDateString('en-US')
    await waitFor(() =>
      expect(toast.success).toHaveBeenCalledWith(t('recurring.generatedNow', { date })),
    )
    // The list is read again, for the row's new next date.
    await waitFor(() => expect(api.recurring.list).toHaveBeenCalledTimes(2))
  })

  it('says so when a charge that already paid it was linked instead', async () => {
    api.recurring.generateNow.mockResolvedValue({ generated: 0, linked: 1, recurring: electricity })
    const { user } = renderWithProviders(<RecurringPage />)
    await screen.findByText('Electricity')

    await user.click(generateNow('Electricity'))

    const date = new Date('2027-01-11T00:00:00').toLocaleDateString('en-US')
    await waitFor(() =>
      expect(toast.success).toHaveBeenCalledWith(t('recurring.linkedNow', { date })),
    )
  })

  it('shows the reason the API refused, translated', async () => {
    api.recurring.generateNow.mockRejectedValue({
      response: {
        data: { detail: 'This recurring transaction is being updated. Try again in a moment.' },
      },
    })
    const { user } = renderWithProviders(<RecurringPage />)
    await screen.findByText('Electricity')

    await user.click(generateNow('Electricity'))

    await waitFor(() => expect(toast.error).toHaveBeenCalledWith(t('recurring.generateBusy')))
  })

  it('is disabled on an inactive row', async () => {
    renderWithProviders(<RecurringPage />)
    await screen.findByText('Gym')

    expect(generateNow('Gym')).toBeDisabled()
    expect(generateNow('Electricity')).toBeEnabled()
  })

  it('is not offered in a read-only workspace', async () => {
    workspace.canWrite = false
    renderWithProviders(<RecurringPage />)
    await screen.findByText('Electricity')

    expect(
      screen.queryByRole('button', { name: t('recurring.generateNow') }),
    ).not.toBeInTheDocument()
  })
})
