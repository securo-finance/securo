/**
 * "Generate now" on a recurring row (#2400): one bill's next occurrence,
 * whether or not its date has come.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor, within } from '@testing-library/react'

import RecurringPage from '@/pages/recurring'
import i18n from '@/lib/i18n'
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
  it('generates that row only, names the date it stood for and shows the next one', async () => {
    const moved = { ...electricity, next_occurrence: '2027-02-10', next_due_date: '2027-02-10' }
    api.recurring.generateNow.mockResolvedValue({
      generated: 1, linked: 0, due_date: '2027-01-11', recurring: moved,
    })
    // What the list answers once the schedule has moved on.
    api.recurring.list.mockResolvedValueOnce([electricity, paused]).mockResolvedValue([moved, paused])
    const { user } = renderWithProviders(<RecurringPage />)
    await screen.findByText('Electricity')
    const shown = (iso: string) => new Date(`${iso}T00:00:00`).toLocaleDateString('en-US')
    expect(within(row('Electricity')).getAllByText(shown('2027-01-11')).length).toBeGreaterThan(0)

    await user.click(generateNow('Electricity'))

    // The request names the occurrence the row was showing.
    await waitFor(() =>
      expect(api.recurring.generateNow).toHaveBeenCalledWith('rt-electricity', '2027-01-10'),
    )
    expect(api.recurring.generate).not.toHaveBeenCalled()
    await waitFor(() =>
      expect(toast.success).toHaveBeenCalledWith(
        t('recurring.generatedNow', { date: shown('2027-01-11') }),
      ),
    )
    await waitFor(() =>
      expect(within(row('Electricity')).getAllByText(shown('2027-02-10')).length).toBeGreaterThan(0),
    )
    expect(within(row('Electricity')).queryByText(shown('2027-01-11'))).not.toBeInTheDocument()
  })

  it('keeps the buttons disabled until the rows show their new dates', async () => {
    api.recurring.generateNow.mockResolvedValue({
      generated: 1, linked: 0, due_date: '2027-01-11', recurring: electricity,
    })
    let refreshed: (rows: RecurringTransaction[]) => void = () => {}
    api.recurring.list
      .mockResolvedValueOnce([electricity, paused])
      .mockImplementation(() => new Promise((resolve) => { refreshed = resolve }))
    const { user } = renderWithProviders(<RecurringPage />)
    await screen.findByText('Electricity')

    await user.click(generateNow('Electricity'))

    await waitFor(() => expect(api.recurring.list).toHaveBeenCalledTimes(2))
    // The API answered, the list has not: a second click cannot go out yet.
    expect(toast.success).toHaveBeenCalled()
    expect(generateNow('Electricity')).toBeDisabled()

    refreshed([electricity, paused])
    await waitFor(() => expect(generateNow('Electricity')).toBeEnabled())
  })

  it('names the day the API settled when the row showed another', async () => {
    // Another member set the bill to the Friday before while this row was shown.
    api.recurring.generateNow.mockResolvedValue({
      generated: 1, linked: 0, due_date: '2027-01-08', recurring: electricity,
    })
    const { user } = renderWithProviders(<RecurringPage />)
    await screen.findByText('Electricity')

    await user.click(generateNow('Electricity'))

    const date = new Date('2027-01-08T00:00:00').toLocaleDateString('en-US')
    await waitFor(() =>
      expect(toast.success).toHaveBeenCalledWith(t('recurring.generatedNow', { date })),
    )
  })

  it('says so when a charge that already paid it was linked instead', async () => {
    api.recurring.generateNow.mockResolvedValue({
      generated: 0, linked: 1, due_date: '2027-01-11', recurring: electricity,
    })
    const { user } = renderWithProviders(<RecurringPage />)
    await screen.findByText('Electricity')

    await user.click(generateNow('Electricity'))

    const date = new Date('2027-01-11T00:00:00').toLocaleDateString('en-US')
    await waitFor(() =>
      expect(toast.success).toHaveBeenCalledWith(t('recurring.linkedNow', { date })),
    )
  })

  it('keeps the buttons disabled after a refusal until the rows are read again', async () => {
    api.recurring.generateNow.mockRejectedValue({
      response: {
        data: { detail: "This recurring transaction's next date has changed. Check it and try again." },
      },
    })
    let refreshed: (rows: RecurringTransaction[]) => void = () => {}
    api.recurring.list
      .mockResolvedValueOnce([electricity, paused])
      .mockImplementation(() => new Promise((resolve) => { refreshed = resolve }))
    const { user } = renderWithProviders(<RecurringPage />)
    await screen.findByText('Electricity')

    await user.click(generateNow('Electricity'))

    await waitFor(() => expect(api.recurring.list).toHaveBeenCalledTimes(2))
    expect(toast.error).toHaveBeenCalledWith(t('recurring.generateMoved'))
    // The old date is still on the row: another click would only be refused again.
    expect(generateNow('Electricity')).toBeDisabled()

    refreshed([electricity, paused])
    await waitFor(() => expect(generateNow('Electricity')).toBeEnabled())
  })

  // In another language than the API's: in English the translation reads the
  // same as the server's text, and a missing mapping would go unnoticed.
  it.each([
    ['This recurring transaction is being updated. Try again in a moment.', 'recurring.generateBusy'],
    ["This recurring transaction's next date has changed. Check it and try again.", 'recurring.generateMoved'],
    ['This recurring transaction is inactive. Turn it on to generate it.', 'recurring.generateInactive'],
    ['This recurring transaction has no occurrence left before its end date', 'recurring.generateNothingLeft'],
    ['This recurring transaction has no account to write to. Pick one to generate it.', 'recurring.generateNoAccount'],
  ])('translates the refusal "%s" and reads the list again', async (detail, key) => {
    await i18n.changeLanguage('pt-BR')
    try {
      api.recurring.generateNow.mockRejectedValue({ response: { data: { detail } } })
      const { user } = renderWithProviders(<RecurringPage />)
      await screen.findByText('Electricity')

      await user.click(generateNow('Electricity'))

      const translated = t(key)
      expect(translated).not.toBe(detail)
      await waitFor(() => expect(toast.error).toHaveBeenCalledWith(translated))
      // The row may be out of date: it is read again.
      await waitFor(() => expect(api.recurring.list).toHaveBeenCalledTimes(2))
    } finally {
      await i18n.changeLanguage('en')
    }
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
