/**
 * Detected recurring records on the Recurring page (ADR 0077): a "Detected"
 * label on the ones Securo created, and `?source=detected` (the
 * notification's link) showing only those.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, within } from '@testing-library/react'

import RecurringPage from '@/pages/recurring'
import { formatCurrency } from '@/lib/format'
import { renderWithProviders, t } from '@/test/utils'
import type { RecurringTransaction } from '@/types'

const api = vi.hoisted(() => ({
  categories: { list: vi.fn(), listIncludingHidden: vi.fn() },
  categoryGroups: { list: vi.fn() },
  accounts: { list: vi.fn() },
  currencies: { list: vi.fn() },
  recurring: {
    list: vi.fn(),
    create: vi.fn(),
    update: vi.fn(),
    delete: vi.fn(),
    generate: vi.fn(),
    recentPriceChanges: vi.fn(),
    priceHistory: vi.fn(),
    monthSummary: vi.fn(),
  },
}))

vi.mock('@/lib/api', () => api)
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
  return { ...actual, useWorkspace: () => ({ canWrite: true }) }
})

const rent: RecurringTransaction = {
  id: 'rt-rent',
  user_id: 'u1',
  account_id: null,
  category_id: null,
  description: 'Rent',
  amount: 2500,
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
  amount_tolerance_percent: 0,
  start_date: '2026-01-01',
  end_date: null,
  is_active: true,
  auto_generate: true,
  next_occurrence: '2027-01-01',
  amount_primary: null,
  fx_rate_used: null,
  source: null,
}

const streaming: RecurringTransaction = {
  ...rent,
  id: 'rt-streaming',
  description: 'Streaming Plus',
  amount: 39.9,
  auto_generate: false,
  source: 'detected',
}

function row(description: string) {
  const found = screen.getAllByRole('row').find((element) => within(element).queryByText(description))
  if (!found) throw new Error(`No table row for ${description}`)
  return found
}

beforeEach(() => {
  vi.clearAllMocks()
  api.categories.list.mockResolvedValue([])
  api.categories.listIncludingHidden.mockResolvedValue([])
  api.categoryGroups.list.mockResolvedValue([])
  api.accounts.list.mockResolvedValue([])
  api.currencies.list.mockResolvedValue([])
  api.recurring.list.mockResolvedValue([rent, streaming])
  api.recurring.recentPriceChanges.mockResolvedValue([])
  // What the backend answers for each scope: with ?source=detected only the
  // detected definitions count (#900).
  api.recurring.monthSummary.mockImplementation(async (month: string, source?: string) => ({
    month: `${month}-01`,
    currency: 'BRL',
    income: '0.00',
    expenses: source === 'detected' ? '520.58' : '576.48',
    net: source === 'detected' ? '-520.58' : '-576.48',
    transfer_count: 0,
    unconverted_count: 0,
  }))
})

const money = (value: number) => formatCurrency(value, 'BRL', 'en-US')

describe('Detected recurring records', () => {
  it('labels the records Securo detected and only those', async () => {
    renderWithProviders(<RecurringPage />, { route: '/recurring' })

    await screen.findByText('Streaming Plus')
    expect(within(row('Streaming Plus')).getByText(t('recurring.detected'))).toBeInTheDocument()
    expect(within(row('Rent')).queryByText(t('recurring.detected'))).not.toBeInTheDocument()
    expect(screen.queryByTestId('recurring-detected-filter')).not.toBeInTheDocument()
  })

  it('shows only the detected records with ?source=detected, until asked for all', async () => {
    const { user } = renderWithProviders(<RecurringPage />, { route: '/recurring?source=detected' })

    await screen.findByText('Streaming Plus')
    expect(screen.queryByText('Rent')).not.toBeInTheDocument()
    expect(screen.getByText(t('recurring.detectedFilter'))).toBeInTheDocument()

    // The month totals above the list follow the same filter (#900).
    expect(await screen.findByText(money(520.58))).toBeInTheDocument()
    expect(screen.queryByText(money(576.48))).not.toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: t('recurring.showAll') }))

    expect(await screen.findByText('Rent')).toBeInTheDocument()
    expect(screen.queryByTestId('recurring-detected-filter')).not.toBeInTheDocument()
    expect(await screen.findByText(money(576.48))).toBeInTheDocument()
    expect(screen.queryByText(money(520.58))).not.toBeInTheDocument()
  })

  it('says so when nothing was detected', async () => {
    api.recurring.list.mockResolvedValue([rent])
    renderWithProviders(<RecurringPage />, { route: '/recurring?source=detected' })

    expect(await screen.findByText(t('recurring.detectedEmpty'))).toBeInTheDocument()
  })
})
