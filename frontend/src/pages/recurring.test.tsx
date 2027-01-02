/**
 * Detected recurring records on the Recurring page (ADR 0077): a "Detected"
 * label on the ones Securo created, and `?source=detected` (the
 * notification's link) showing only those.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor, within } from '@testing-library/react'

import RecurringPage from '@/pages/recurring'
import { localDateString } from '@/lib/date-utils'
import { formatCurrency } from '@/lib/format'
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
  payee_id: null,
  follow_last_amount: false,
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

describe('Duplicating a recurring record', () => {
  const salary: RecurringTransaction = {
    ...rent,
    id: 'rt-salary',
    account_id: 'acct-1',
    description: 'Salary',
    amount: 4200.5,
    type: 'credit',
    business_day: 5,
    holiday_calendar: 'BR-SP',
    match_keywords: 'payroll',
    end_date: '2027-12-31',
  }

  it('opens the create dialog with the row\'s fields and starts today', async () => {
    api.recurring.list.mockResolvedValue([salary])
    const { user } = renderWithProviders(<RecurringPage />, { route: '/recurring' })

    await screen.findByText('Salary')
    await user.click(within(row('Salary')).getByRole('button', { name: t('recurring.duplicateAction') }))

    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText(t('recurring.add'))).toBeInTheDocument()
    expect(within(dialog).getByLabelText(t('recurring.description'))).toHaveValue('Salary')
    expect(within(dialog).getByLabelText(t('recurring.amount'))).toHaveValue('4200.50')
    expect(within(dialog).getByDisplayValue('payroll')).toBeInTheDocument()
  })

  it('creates a new record, without the id, instead of updating the original', async () => {
    api.recurring.list.mockResolvedValue([salary])
    api.accounts.list.mockResolvedValue([{ id: 'acct-1', name: 'Checking' }])
    api.recurring.create.mockResolvedValue({ ...salary, id: 'rt-copy' })
    const { user } = renderWithProviders(<RecurringPage />, { route: '/recurring' })

    await screen.findByText('Salary')
    await user.click(within(row('Salary')).getByRole('button', { name: t('recurring.duplicateAction') }))
    const dialog = await screen.findByRole('dialog')
    await user.click(within(dialog).getByRole('button', { name: t('common.save') }))

    expect(api.recurring.update).not.toHaveBeenCalled()
    expect(api.recurring.create).toHaveBeenCalledTimes(1)
    const payload = api.recurring.create.mock.calls[0][0]
    expect(payload).not.toHaveProperty('id')
    expect(payload).toMatchObject({
      description: 'Salary',
      amount: 4200.5,
      type: 'credit',
      business_day: 5,
      holiday_calendar: 'BR-SP',
      match_keywords: 'payroll',
      account_id: 'acct-1',
      start_date: localDateString(),
      end_date: null,
    })
  })

  it('keeps the expected payee and amount following', async () => {
    api.recurring.list.mockResolvedValue([{ ...salary, payee_id: 'payee-1', follow_last_amount: true }])
    api.accounts.list.mockResolvedValue([{ id: 'acct-1', name: 'Checking' }])
    api.recurring.create.mockResolvedValue({ ...salary, id: 'rt-copy' })
    const { user } = renderWithProviders(<RecurringPage />, { route: '/recurring' })

    await screen.findByText('Salary')
    await user.click(within(row('Salary')).getByRole('button', { name: t('recurring.duplicateAction') }))
    await user.click(within(await screen.findByRole('dialog')).getByRole('button', { name: t('common.save') }))

    expect(api.recurring.create.mock.calls[0][0]).toMatchObject({
      payee_id: 'payee-1',
      follow_last_amount: true,
    })
  })

  it('keeps the due day a monthly bill had from its start date', async () => {
    const mid: RecurringTransaction = {
      ...salary, id: 'rt-mid', description: 'Insurance', type: 'debit', business_day: null,
      holiday_calendar: null, start_date: '2026-01-15', day_of_month: null, end_date: null,
    }
    api.recurring.list.mockResolvedValue([mid])
    api.accounts.list.mockResolvedValue([{ id: 'acct-1', name: 'Checking' }])
    api.recurring.create.mockResolvedValue({ ...mid, id: 'rt-copy' })
    const { user } = renderWithProviders(<RecurringPage />, { route: '/recurring' })

    await screen.findByText('Insurance')
    await user.click(within(row('Insurance')).getByRole('button', { name: t('recurring.duplicateAction') }))
    await user.click(within(await screen.findByRole('dialog')).getByRole('button', { name: t('common.save') }))

    expect(api.recurring.create.mock.calls[0][0]).toMatchObject({
      day_of_month: 15,
      start_date: localDateString(),
    })
  })

  it('does not carry a copy into the next "Add Recurring"', async () => {
    api.recurring.list.mockResolvedValue([salary])
    const { user } = renderWithProviders(<RecurringPage />, { route: '/recurring' })

    await screen.findByText('Salary')
    await user.click(within(row('Salary')).getByRole('button', { name: t('recurring.duplicateAction') }))
    await user.click(within(await screen.findByRole('dialog')).getByRole('button', { name: t('common.cancel') }))
    await user.click(screen.getByRole('button', { name: t('recurring.add') }))

    expect(await screen.findByLabelText(t('recurring.description'))).toHaveValue('')
  })
})

describe('A recurring record on a closed account', () => {
  const openAccounts = [
    { id: 'acct-card', name: 'Card', is_closed: false },
    { id: 'acct-open', name: 'Checking', is_closed: false },
  ]
  const closedAccount = { id: 'acct-closed', name: 'Old bank', display_name: 'Old savings', is_closed: true }
  const closedLabel = t('recurring.closedAccountOption', { name: 'Old savings' })
  const gym: RecurringTransaction = { ...rent, id: 'rt-gym', account_id: 'acct-closed', description: 'Gym' }

  beforeEach(() => {
    api.recurring.list.mockResolvedValue([gym])
    api.recurring.create.mockResolvedValue({ ...gym, id: 'rt-copy' })
    api.recurring.update.mockResolvedValue(gym)
    api.accounts.list.mockImplementation(async (includeClosed = false) =>
      includeClosed ? [...openAccounts, closedAccount] : openAccounts)
  })

  async function open(action: string) {
    const { user } = renderWithProviders(<RecurringPage />, { route: '/recurring' })
    await screen.findByText(gym.description)
    await user.click(within(row(gym.description)).getByRole('button', { name: action }))
    const dialog = await screen.findByRole('dialog')
    const accountField = within(dialog).getByRole('combobox', { name: t('recurring.account') })
    const options = async () => {
      await user.click(accountField)
      return screen.findAllByRole('option')
    }
    const pick = async (name: string) => {
      await user.click(accountField)
      await user.click(await screen.findByRole('option', { name }))
    }
    const close = () => user.keyboard('{Escape}')
    return { user, dialog, accountField, options, pick, close, save: () => user.click(within(dialog).getByRole('button', { name: t('common.save') })) }
  }

  it('asks for an open account when duplicating, and saves the one picked', async () => {
    const { accountField, options, pick, close, save } = await open(t('recurring.duplicateAction'))

    expect(accountField).toHaveTextContent(t('transactions.createCounterpartSelectAccount'))
    expect((await options()).map((o) => o.textContent)).not.toContain(closedLabel)
    await close()
    await save()
    expect(api.recurring.create).not.toHaveBeenCalled()

    await pick('Checking')
    await save()
    expect(api.recurring.create.mock.calls[0][0]).toMatchObject({ account_id: 'acct-open' })
  })

  it('shows the closed account when editing, and keeps it on save', async () => {
    const { accountField, save } = await open(t('common.edit'))

    await waitFor(() => expect(accountField).toHaveTextContent(closedLabel))
    await save()
    expect(api.recurring.update.mock.calls[0][1]).toMatchObject({ account_id: 'acct-closed' })
  })

  it('can move the record to an open account when editing', async () => {
    const { accountField, pick, save } = await open(t('common.edit'))

    await waitFor(() => expect(accountField).toHaveTextContent(closedLabel))
    await pick('Checking')
    await save()
    expect(api.recurring.update.mock.calls[0][1]).toMatchObject({ account_id: 'acct-open' })
  })

  it.each(['common.edit', 'recurring.duplicateAction'])('keeps an open account selected (%s)', async (action) => {
    api.recurring.list.mockResolvedValue([{ ...gym, account_id: 'acct-open' }])
    const { accountField, options } = await open(t(action))

    await waitFor(() => expect(accountField).toHaveTextContent('Checking'))
    expect(await options()).toHaveLength(openAccounts.length)
    expect(api.accounts.list).not.toHaveBeenCalledWith(true)
  })
})

describe('The list on a phone (board task #1023)', () => {
  // jsdom applies no CSS, so these read the classes that hide each part:
  // below md the frequency and next date columns are hidden, below sm the
  // status column, and the name cell carries them instead.
  const ended: RecurringTransaction = { ...rent, id: 'rt-ended', description: 'Gym', is_active: false }

  it('shows the frequency and next date under the name below md', async () => {
    api.recurring.list.mockResolvedValue([rent])
    renderWithProviders(<RecurringPage />, { route: '/recurring' })

    await screen.findByText('Rent')
    const nameCell = within(row('Rent')).getAllByRole('cell')[0]
    const nextDate = new Date('2027-01-01T00:00:00').toLocaleDateString('en-US')
    const under = within(nameCell).getByText(nextDate).closest('div')
    expect(under).toHaveClass('md:hidden')
    expect(within(under as HTMLElement).getByText(t('recurring.monthly'))).toBeInTheDocument()
    // Frequency and date stack on their own lines; the date never breaks.
    expect(under).toHaveClass('flex-col')
    expect(within(nameCell).getByText(nextDate)).toHaveClass('whitespace-nowrap')
    expect(within(nameCell).queryByText('·')).not.toBeInTheDocument()
    expect(within(nameCell).queryByText(t('recurring.inactive'))).not.toBeInTheDocument()
  })

  it('marks an inactive record under its name below sm', async () => {
    api.recurring.list.mockResolvedValue([rent, ended])
    renderWithProviders(<RecurringPage />, { route: '/recurring' })

    await screen.findByText('Gym')
    const nameCell = within(row('Gym')).getAllByRole('cell')[0]
    const badge = within(nameCell).getByText(t('recurring.inactive'))
    expect(badge).toHaveClass('sm:hidden')
    // text-foreground on bg-muted clears 4.5:1 in both themes (DESIGN.md).
    expect(badge).toHaveClass('text-foreground')
    expect(badge).not.toHaveClass('text-muted-foreground')
    // The status column, shown from sm up, keeps its own label.
    const statusCells = within(row('Gym')).getAllByText(t('recurring.inactive'))
    expect(statusCells).toHaveLength(2)
    for (const label of statusCells) expect(label).toHaveClass('text-foreground')
  })
})
