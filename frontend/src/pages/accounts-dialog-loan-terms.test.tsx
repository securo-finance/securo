import { fireEvent, screen, waitFor, within } from '@testing-library/react'
import { expect, it, vi } from 'vitest'
import { renderWithProviders, t } from '@/test/utils'
import type { Account } from '@/types'

vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => 'en-US',
  useDisplayLocaleSettled: () => true,
  useDateLocale: () => 'en-US',
}))
vi.mock('@/contexts/auth-context', () => ({ useAuth: () => ({ user: null }) }))
vi.mock('@/lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api')>()),
  accounts: {
    list: vi.fn().mockResolvedValue([
      { id: 'chk-1', name: 'Main Checking', display_name: null, type: 'checking', currency: 'USD', is_closed: false, connection_id: null },
      { id: 'conn-chk-1', name: 'Synced Checking', display_name: null, type: 'checking', currency: 'USD', is_closed: false, connection_id: 'conn-1' },
      { id: 'cc-1', name: 'Credit Card', display_name: null, type: 'credit_card', currency: 'USD', is_closed: false, connection_id: null },
      { id: 'eur-1', name: 'Euro Checking', display_name: null, type: 'checking', currency: 'EUR', is_closed: false, connection_id: null },
      { id: 'loan-other', name: 'Other Loan', display_name: null, type: 'loan', currency: 'USD', is_closed: false, connection_id: null },
    ]),
    previewLoanPastPayments: vi.fn().mockResolvedValue({
      total_count: 3,
      expense_count: 0,
      expense_total: 0,
      principal_only_count: 3,
      principal_only_total: 300,
      matched_count: 0,
      matched_total: 0,
      matched_payments: [],
      stop_reason: null,
    }),
  },
  categories: {
    list: vi.fn().mockResolvedValue([
      { id: 'cat-housing', name: 'Housing', icon: 'house', color: '#8B5CF6', is_system: true, is_hidden: false, treat_as_transfer: false, is_ignored: false },
      { id: 'cat-mortgage', name: 'Mortgage', icon: 'home', color: '#3b82f6', is_system: false, is_hidden: false, treat_as_transfer: false, is_ignored: false },
    ]),
  },
  categoryGroups: { list: vi.fn().mockResolvedValue([]) },
  currencies: { list: vi.fn().mockResolvedValue([]) },
  assets: { list: vi.fn().mockResolvedValue([]) },
}))
// A plain input stands in for the calendar popover.
vi.mock('@/components/ui/date-picker-input', () => ({
  DatePickerInput: ({
    id,
    labelledBy,
    value,
    onChange,
  }: {
    id?: string
    labelledBy?: string
    value: string
    onChange: (v: string) => void
  }) => <input id={id} aria-labelledby={labelledBy} value={value} onChange={(e) => onChange(e.target.value)} />,
}))

import { AccountDialog } from './accounts'

const loan = {
  id: 'loan-1',
  connection_id: null,
  name: 'Car loan',
  display_name: null,
  type: 'loan',
  balance: -30000,
  currency: 'BRL',
  balance_date: '2026-08-01',
  credit_limit: null,
  statement_close_day: null,
  payment_due_day: null,
  secured_asset_id: null,
  loan_kind: 'auto',
  loan_original_amount: 50000,
  loan_interest_rate: 1.2,
  loan_rate_period: 'monthly',
  loan_term_months: 48,
  loan_first_payment_date: '2026-02-10',
  loan_amortization: 'price',
} as Account

function termsSection() {
  return screen.getByText(t('accounts.loanTerms')).closest('details') as HTMLDetailsElement
}

it('keeps the contract terms open while the amount is cleared', () => {
  renderWithProviders(<AccountDialog open onClose={vi.fn()} account={loan} onSave={vi.fn()} loading={false} />)

  expect(termsSection().open).toBe(true)
  const amount = within(termsSection()).getByLabelText(t('accounts.loanOriginalAmount'))
  fireEvent.change(amount, { target: { value: '' } })

  expect(termsSection().open).toBe(true)
})

it('starts with the contract terms closed for a loan without them', () => {
  const plain = { ...loan, loan_kind: null, loan_original_amount: null, loan_interest_rate: null, loan_term_months: null, loan_first_payment_date: null } as Account
  renderWithProviders(<AccountDialog open onClose={vi.fn()} account={plain} onSave={vi.fn()} loading={false} />)

  expect(termsSection().open).toBe(false)
})

it('sends the readjustments of an indexed contract with its terms', () => {
  const onSave = vi.fn()
  const indexed = { ...loan, balance: 30000, loan_readjustments: [{ date: '2027-02-10', percent: 4.72 }] } as Account
  renderWithProviders(<AccountDialog open onClose={vi.fn()} account={indexed} onSave={onSave} loading={false} />)

  expect(within(termsSection()).getByDisplayValue('2027-02-10')).toBeInTheDocument()
  fireEvent.click(within(termsSection()).getByRole('button', { name: t('accounts.loanReadjustmentAdd') }))
  const dates = within(termsSection()).getAllByDisplayValue('')
  fireEvent.change(dates[dates.length - 2], { target: { value: '2028-02-10' } })
  const percents = within(termsSection()).getAllByRole('textbox', { name: t('accounts.loanReadjustmentPercent') })
  fireEvent.change(percents[1], { target: { value: '-0.5' } })
  fireEvent.click(screen.getByRole('button', { name: t('common.save') }))

  expect(onSave).toHaveBeenCalledWith(
    expect.objectContaining({
      loan_readjustments: [
        { date: '2027-02-10', percent: 4.72 },
        { date: '2028-02-10', percent: -0.5 },
      ],
    }),
  )
})

it('clears the readjustments when the last one is removed', () => {
  const onSave = vi.fn()
  const indexed = { ...loan, balance: 30000, loan_readjustments: [{ date: '2027-02-10', percent: 4.72 }] } as Account
  renderWithProviders(<AccountDialog open onClose={vi.fn()} account={indexed} onSave={onSave} loading={false} />)

  fireEvent.click(within(termsSection()).getByRole('button', { name: t('accounts.loanReadjustmentRemove') }))
  fireEvent.click(screen.getByRole('button', { name: t('common.save') }))

  expect(onSave).toHaveBeenCalledWith(expect.objectContaining({ loan_readjustments: null }))
})

it('refuses to save a readjustment with a date but no percent', () => {
  const onSave = vi.fn()
  renderWithProviders(<AccountDialog open onClose={vi.fn()} account={{ ...loan, balance: 30000 } as Account} onSave={onSave} loading={false} />)

  fireEvent.click(within(termsSection()).getByRole('button', { name: t('accounts.loanReadjustmentAdd') }))
  const dates = within(termsSection()).getAllByDisplayValue('')
  fireEvent.change(dates[dates.length - 2], { target: { value: '2027-02-10' } })
  fireEvent.click(screen.getByRole('button', { name: t('common.save') }))

  expect(onSave).not.toHaveBeenCalled()
  expect(screen.getByRole('alert')).toHaveTextContent(t('accounts.loanReadjustmentIncomplete'))
})

it('saves a readjustment with the six decimals the contract keeps', () => {
  const onSave = vi.fn()
  const indexed = { ...loan, balance: 30000, loan_readjustments: [{ date: '2027-02-10', percent: 4.123456 }] } as Account
  renderWithProviders(<AccountDialog open onClose={vi.fn()} account={indexed} onSave={onSave} loading={false} />)

  fireEvent.click(screen.getByRole('button', { name: t('common.save') }))

  expect(onSave).toHaveBeenCalledWith(
    expect.objectContaining({ loan_readjustments: [{ date: '2027-02-10', percent: 4.123456 }] }),
  )
})

function editPercent(value: string) {
  const onSave = vi.fn()
  const indexed = { ...loan, balance: 30000, loan_readjustments: [{ date: '2027-02-10', percent: 4.72 }] } as Account
  renderWithProviders(<AccountDialog open onClose={vi.fn()} account={indexed} onSave={onSave} loading={false} />)
  const percent = within(termsSection()).getByRole('textbox', { name: t('accounts.loanReadjustmentPercent') })
  fireEvent.change(percent, { target: { value } })
  fireEvent.click(screen.getByRole('button', { name: t('common.save') }))
  return { onSave, percent }
}

it('refuses a percent with more decimals than the contract keeps and points at it', () => {
  const { onSave, percent } = editPercent('1.1234567')

  expect(onSave).not.toHaveBeenCalled()
  expect(screen.getByRole('alert')).toHaveTextContent(t('accounts.loanReadjustmentDecimals'))
  expect(percent).toHaveAttribute('aria-invalid', 'true')
})

// A text field has no min and max of its own: the dialog holds the range and points at the row.
it.each(['-100', '100.000001', '-250', 'abc'])('refuses the percent %s outside the range the contract takes', (value) => {
  const { onSave, percent } = editPercent(value)

  expect(onSave).not.toHaveBeenCalled()
  expect(screen.getByRole('alert')).toHaveTextContent(t('common.invalidAmount', { example: '1234.56' }))
  expect(percent).toHaveAttribute('aria-invalid', 'true')
})

it.each([
  ['4.58', 4.58],
  ['-1.25', -1.25],
  ['0', 0],
  ['100', 100],
  ['-99.999999', -99.999999],
])('still saves the percent %s', (value, sent) => {
  const { onSave } = editPercent(value)

  expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  expect(onSave).toHaveBeenCalledWith(
    expect.objectContaining({ loan_readjustments: [{ date: '2027-02-10', percent: sent }] }),
  )
})

it('refuses two readjustments on the same date', () => {
  const onSave = vi.fn()
  const indexed = { ...loan, balance: 30000, loan_readjustments: [{ date: '2027-02-10', percent: 4.72 }] } as Account
  renderWithProviders(<AccountDialog open onClose={vi.fn()} account={indexed} onSave={onSave} loading={false} />)

  fireEvent.click(within(termsSection()).getByRole('button', { name: t('accounts.loanReadjustmentAdd') }))
  const dates = within(termsSection()).getAllByDisplayValue('')
  fireEvent.change(dates[dates.length - 2], { target: { value: '2027-02-10' } })
  const percents = within(termsSection()).getAllByRole('textbox', { name: t('accounts.loanReadjustmentPercent') })
  fireEvent.change(percents[1], { target: { value: '1' } })
  fireEvent.click(screen.getByRole('button', { name: t('common.save') }))

  expect(onSave).not.toHaveBeenCalled()
  expect(screen.getByRole('alert')).toHaveTextContent(t('accounts.loanReadjustmentDuplicateDate'))
})

it('offers an opt-in switch to generate past principal payments for a new loan with a past balance date', async () => {
  const onSave = vi.fn()
  renderWithProviders(<AccountDialog open onClose={vi.fn()} account={null} onSave={onSave} loading={false} />)

  fireEvent.change(screen.getByLabelText(t('accounts.accountName')), { target: { value: 'Home mortgage' } })
  fireEvent.change(screen.getByLabelText(t('accounts.accountType')), { target: { value: 'loan' } })
  fireEvent.change(screen.getByLabelText(t('accounts.balanceLoan')), { target: { value: '200000' } })
  fireEvent.change(screen.getByLabelText(t('accounts.balanceDate')), { target: { value: '2020-01-01' } })

  // Visible with a past balance date, disabled until contract terms are filled in.
  const toggle = screen.getByRole('switch', { name: t('accounts.loanGeneratePastPayments') })
  expect(toggle).toBeDisabled()
  expect(screen.getByText(t('accounts.loanGeneratePastPaymentsNeedsTerms'))).toBeInTheDocument()

  // Fill in contract terms -> toggle enables.
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanOriginalAmount')), { target: { value: '250000' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanInterestRate')), { target: { value: '6' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanTermMonths')), { target: { value: '360' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanFirstPayment')), { target: { value: '2020-02-01' } })

  expect(toggle).not.toBeDisabled()
  expect(screen.getByText(t('accounts.loanGeneratePastPaymentsHint'))).toBeInTheDocument()

  fireEvent.click(toggle)
  // Defaults to "None (principal only on loan)" so net worth is not altered unexpectedly.
  const payerTrigger = await screen.findByRole('combobox', { name: t('accounts.loanPastPaymentsAccount') })
  fireEvent.click(payerTrigger)
  fireEvent.click(await screen.findByRole('option', { name: t('accounts.loanPastPaymentsAccountCreate') }))
  // Defaults to the Housing category once categories load.
  await screen.findByText('Housing')
  fireEvent.change(screen.getByLabelText(t('accounts.loanPastPaymentsAccountName')), {
    target: { value: 'Mortgage Checking' },
  })
  fireEvent.click(screen.getByRole('button', { name: t('common.save') }))

  expect(onSave).toHaveBeenCalledWith(
    expect.objectContaining({
      type: 'loan',
      balance: 200000,
      balance_date: '2020-01-01',
      generate_past_payments: true,
      create_past_payments_account: true,
      past_payments_account_name: 'Mortgage Checking',
      past_payments_category_id: 'cat-housing',
    }),
  )
})

it('does not send generate_past_payments unless the switch is turned on, and hides it when editing', () => {
  const onSave = vi.fn()
  renderWithProviders(<AccountDialog open onClose={vi.fn()} account={null} onSave={onSave} loading={false} />)

  fireEvent.change(screen.getByLabelText(t('accounts.accountName')), { target: { value: 'Home mortgage' } })
  fireEvent.change(screen.getByLabelText(t('accounts.accountType')), { target: { value: 'loan' } })
  fireEvent.change(screen.getByLabelText(t('accounts.balanceLoan')), { target: { value: '200000' } })
  fireEvent.change(screen.getByLabelText(t('accounts.balanceDate')), { target: { value: '2020-01-01' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanOriginalAmount')), { target: { value: '250000' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanInterestRate')), { target: { value: '6' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanTermMonths')), { target: { value: '360' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanFirstPayment')), { target: { value: '2020-02-01' } })
  fireEvent.click(screen.getByRole('button', { name: t('common.save') }))

  expect(onSave).toHaveBeenCalledTimes(1)
  expect(onSave.mock.calls[0][0]).not.toHaveProperty('generate_past_payments')
})

it('does not offer past payment generation when editing an existing loan', () => {
  renderWithProviders(
    <AccountDialog
      open
      onClose={vi.fn()}
      account={{ ...loan, balance: 30000, balance_date: '2020-01-01' } as Account}
      onSave={vi.fn()}
      loading={false}
    />,
  )

  expect(screen.queryByRole('switch', { name: t('accounts.loanGeneratePastPayments') })).not.toBeInTheDocument()
})

it('sends paying account and expense category when chosen for generated past payments', async () => {
  const onSave = vi.fn()
  renderWithProviders(<AccountDialog open onClose={vi.fn()} account={null} onSave={onSave} loading={false} />)

  fireEvent.change(screen.getByLabelText(t('accounts.accountName')), { target: { value: 'Home mortgage' } })
  fireEvent.change(screen.getByLabelText(t('accounts.accountType')), { target: { value: 'loan' } })
  fireEvent.change(screen.getByLabelText(t('accounts.balanceLoan')), { target: { value: '200000' } })
  fireEvent.change(screen.getByLabelText(t('accounts.balanceDate')), { target: { value: '2020-01-01' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanOriginalAmount')), { target: { value: '250000' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanInterestRate')), { target: { value: '6' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanTermMonths')), { target: { value: '360' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanFirstPayment')), { target: { value: '2020-02-01' } })

  fireEvent.click(screen.getByRole('switch', { name: t('accounts.loanGeneratePastPayments') }))

  // Pick the USD manual checking account (synced, credit card, EUR, and loan accounts are filtered out).
  const payerTrigger = await screen.findByRole('combobox', { name: t('accounts.loanPastPaymentsAccount') })
  fireEvent.click(payerTrigger)
  expect(await screen.findByRole('option', { name: 'Main Checking' })).toBeInTheDocument()
  expect(screen.queryByRole('option', { name: 'Synced Checking' })).not.toBeInTheDocument()
  expect(screen.queryByRole('option', { name: 'Credit Card' })).not.toBeInTheDocument()
  expect(screen.queryByRole('option', { name: 'Euro Checking' })).not.toBeInTheDocument()
  expect(screen.queryByRole('option', { name: 'Other Loan' })).not.toBeInTheDocument()
  fireEvent.click(screen.getByRole('option', { name: 'Main Checking' }))

  // Expense category picker appears once a paying account is selected.
  const categoryTrigger = await screen.findByLabelText(t('accounts.loanPastPaymentsCategory'))
  fireEvent.click(categoryTrigger)
  fireEvent.click(await screen.findByText('Mortgage'))

  fireEvent.click(screen.getByRole('button', { name: t('common.save') }))

  expect(onSave).toHaveBeenCalledWith(
    expect.objectContaining({
      generate_past_payments: true,
      past_payments_account_id: 'chk-1',
      past_payments_category_id: 'cat-mortgage',
    }),
  )
})

it('skips hidden and income Housing categories and sends null when none is selected', async () => {
  const { categories } = await import('@/lib/api')
  vi.mocked(categories.list).mockResolvedValueOnce([
    { id: 'cat-hidden-housing', name: 'Housing', icon: 'house', color: '#8B5CF6', is_system: true, is_hidden: true, treat_as_transfer: false, is_ignored: false } as never,
    { id: 'cat-income-housing', name: 'Moradia', icon: 'house', color: '#8B5CF6', is_system: false, is_hidden: false, treat_as_transfer: false, is_ignored: false, is_income: true } as never,
    { id: 'cat-other', name: 'Other', icon: 'tag', color: '#64748b', is_system: false, is_hidden: false, treat_as_transfer: false, is_ignored: false } as never,
  ])
  const onSave = vi.fn()
  renderWithProviders(<AccountDialog open onClose={vi.fn()} account={null} onSave={onSave} loading={false} />)

  fireEvent.change(screen.getByLabelText(t('accounts.accountName')), { target: { value: 'Home mortgage' } })
  fireEvent.change(screen.getByLabelText(t('accounts.accountType')), { target: { value: 'loan' } })
  fireEvent.change(screen.getByLabelText(t('accounts.balanceLoan')), { target: { value: '200000' } })
  fireEvent.change(screen.getByLabelText(t('accounts.balanceDate')), { target: { value: '2020-01-01' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanOriginalAmount')), { target: { value: '250000' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanInterestRate')), { target: { value: '6' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanTermMonths')), { target: { value: '360' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanFirstPayment')), { target: { value: '2020-02-01' } })

  fireEvent.click(screen.getByRole('switch', { name: t('accounts.loanGeneratePastPayments') }))
  const payerTrigger = await screen.findByRole('combobox', { name: t('accounts.loanPastPaymentsAccount') })
  fireEvent.click(payerTrigger)
  fireEvent.click(await screen.findByRole('option', { name: t('accounts.loanPastPaymentsAccountCreate') }))
  const categoryTrigger = await screen.findByLabelText(t('accounts.loanPastPaymentsCategory'))
  // Neither the hidden nor the income Housing category should be auto-selected.
  expect(categoryTrigger).not.toHaveTextContent('Housing')
  expect(categoryTrigger).not.toHaveTextContent('Moradia')
  fireEvent.click(screen.getByRole('button', { name: t('common.save') }))

  expect(onSave).toHaveBeenCalledWith(
    expect.objectContaining({
      generate_past_payments: true,
      create_past_payments_account: true,
      past_payments_category_id: null,
    }),
  )
})

it('sends explicit null for both paying-account branches when Housing is renamed and picker stays empty', async () => {
  const { categories } = await import('@/lib/api')
  vi.mocked(categories.list).mockResolvedValue([
    { id: 'cat-renamed', name: 'Home costs', icon: 'house', color: '#8B5CF6', is_system: true, is_hidden: false, treat_as_transfer: false, is_ignored: false } as never,
  ])
  const onSave = vi.fn()
  const { unmount } = renderWithProviders(
    <AccountDialog open onClose={vi.fn()} account={null} onSave={onSave} loading={false} />,
  )

  fireEvent.change(screen.getByLabelText(t('accounts.accountName')), { target: { value: 'Home mortgage' } })
  fireEvent.change(screen.getByLabelText(t('accounts.accountType')), { target: { value: 'loan' } })
  fireEvent.change(screen.getByLabelText(t('accounts.balanceLoan')), { target: { value: '200000' } })
  fireEvent.change(screen.getByLabelText(t('accounts.balanceDate')), { target: { value: '2020-01-01' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanOriginalAmount')), { target: { value: '250000' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanInterestRate')), { target: { value: '6' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanTermMonths')), { target: { value: '360' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanFirstPayment')), { target: { value: '2020-02-01' } })
  fireEvent.click(screen.getByRole('switch', { name: t('accounts.loanGeneratePastPayments') }))

  // Default is None (principal only on loan), so saving sends neither paying-account flag.
  fireEvent.click(screen.getByRole('button', { name: t('common.save') }))
  expect(onSave).toHaveBeenLastCalledWith(
    expect.objectContaining({ generate_past_payments: true }),
  )
  expect(onSave.mock.calls.at(-1)?.[0]).not.toHaveProperty('create_past_payments_account')
  expect(onSave.mock.calls.at(-1)?.[0]).not.toHaveProperty('past_payments_account_id')

  // Branch 1: auto-created checking account with untouched empty picker sends explicit null.
  const payerTrigger = await screen.findByRole('combobox', { name: t('accounts.loanPastPaymentsAccount') })
  fireEvent.click(payerTrigger)
  fireEvent.click(await screen.findByRole('option', { name: t('accounts.loanPastPaymentsAccountCreate') }))
  fireEvent.click(screen.getByRole('button', { name: t('common.save') }))
  expect(onSave).toHaveBeenLastCalledWith(
    expect.objectContaining({
      generate_past_payments: true,
      create_past_payments_account: true,
      past_payments_category_id: null,
    }),
  )

  // Branch 2: existing paying account with untouched empty picker also sends explicit null.
  fireEvent.click(payerTrigger)
  fireEvent.click(await screen.findByRole('option', { name: 'Main Checking' }))
  fireEvent.click(screen.getByRole('button', { name: t('common.save') }))
  expect(onSave).toHaveBeenLastCalledWith(
    expect.objectContaining({
      generate_past_payments: true,
      past_payments_account_id: 'chk-1',
      past_payments_category_id: null,
    }),
  )
  unmount()
})

it('shows matching existing payments and lets the user choose skip or include', async () => {
  const { accounts: accountsApi } = await import('@/lib/api')
  vi.mocked(accountsApi.list).mockResolvedValue([
    {
      id: 'chk-1',
      name: 'Main Checking',
      display_name: null,
      type: 'checking',
      currency: 'USD',
      is_closed: false,
      connection_id: null,
      balance_date: '2020-01-01',
    } as never,
  ])
  vi.mocked(accountsApi.previewLoanPastPayments).mockImplementation(async (payload) => {
    if (payload.balance > payload.loan_original_amount) {
      return {
        total_count: 0,
        expense_count: 0,
        expense_total: 0,
        principal_only_count: 0,
        principal_only_total: 0,
        matched_count: 0,
        matched_total: 0,
        matched_payments: [],
        stop_reason: 'payment_below_interest',
      }
    }
    if (payload.past_payments_account_id === 'chk-1') {
      return {
        total_count: 12,
        expense_count: 12,
        expense_total: 1200,
        principal_only_count: 0,
        principal_only_total: 0,
        matched_count: 2,
        matched_total: 200,
        matched_payments: [
          {
            number: 1,
            due_date: '2020-02-01',
            scheduled_amount: 100,
            recommended_action: 'link',
            candidates: [
              {
                transaction_id: 'tx-1',
                date: '2020-02-01',
                amount: 100,
                description: 'Mortgage Jan',
                can_link: true,
              },
            ],
          },
          {
            number: 2,
            due_date: '2020-03-01',
            scheduled_amount: 100,
            recommended_action: 'link',
            candidates: [
              {
                transaction_id: 'tx-2',
                date: '2020-03-01',
                amount: 100,
                description: 'Mortgage Feb',
                can_link: true,
              },
            ],
          },
        ],
        stop_reason: null,
      }
    }
    return {
      total_count: 12,
      expense_count: 0,
      expense_total: 0,
      principal_only_count: 12,
      principal_only_total: 1200,
      matched_count: 0,
      matched_total: 0,
      matched_payments: [],
      stop_reason: null,
    }
  })

  const onSave = vi.fn()
  renderWithProviders(<AccountDialog open onClose={vi.fn()} account={null} onSave={onSave} loading={false} />)

  fireEvent.change(screen.getByLabelText(t('accounts.accountName')), { target: { value: 'Home mortgage' } })
  fireEvent.change(screen.getByLabelText(t('accounts.accountType')), { target: { value: 'loan' } })
  fireEvent.change(screen.getByLabelText(t('accounts.balanceLoan')), { target: { value: '1200' } })
  fireEvent.change(screen.getByLabelText(t('accounts.balanceDate')), { target: { value: '2020-01-01' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanOriginalAmount')), { target: { value: '1200' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanInterestRate')), { target: { value: '0' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanTermMonths')), { target: { value: '12' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanFirstPayment')), { target: { value: '2020-02-01' } })

  fireEvent.click(screen.getByRole('switch', { name: t('accounts.loanGeneratePastPayments') }))
  await screen.findByText(/Will create 12 principal repayments/)

  const payerTrigger = await screen.findByRole('combobox', { name: t('accounts.loanPastPaymentsAccount') })
  fireEvent.click(payerTrigger)
  fireEvent.click(await screen.findByRole('option', { name: 'Main Checking' }))

  // Matched existing payments are shown and suggested to link by default.
  const matches = await screen.findByTestId('past-payments-matches')
  expect(matches).toHaveTextContent('Mortgage Jan')
  expect(matches).toHaveTextContent('Mortgage Feb')
  expect(screen.getByTestId('past-payments-preview')).toHaveTextContent('10')

  fireEvent.click(screen.getByRole('button', { name: t('common.save') }))
  expect(onSave).toHaveBeenLastCalledWith(
    expect.objectContaining({
      past_payments_account_id: 'chk-1',
      skip_existing_past_payments: true,
      past_payments_resolutions: [
        { number: 1, action: 'link', transaction_id: 'tx-1' },
        { number: 2, action: 'link', transaction_id: 'tx-2' },
      ],
    }),
  )

  // Switching all flagged rows to Generate warns about duplicates and sends generate resolutions.
  fireEvent.click(screen.getByRole('button', { name: t('accounts.loanPastPaymentsGenerateAll') }))
  expect(screen.getByTestId('past-payments-preview')).toHaveTextContent(
    t('accounts.loanPastPaymentsIncludeWarning', { count: 2 }),
  )
  fireEvent.click(screen.getByRole('button', { name: t('common.save') }))
  expect(onSave).toHaveBeenLastCalledWith(
    expect.objectContaining({
      past_payments_account_id: 'chk-1',
      skip_existing_past_payments: true,
      past_payments_resolutions: [
        { number: 1, action: 'generate' },
        { number: 2, action: 'generate' },
      ],
    }),
  )

  // Switching a single installment back via the per-row Select allows mixed link + generate choices.
  fireEvent.click(screen.getByRole('button', { name: t('accounts.loanPastPaymentsLinkAllSuggested') }))
  const row2Trigger = screen.getByRole('combobox', {
    name: t('accounts.loanPastPaymentsRowActionLabel', { number: 2 }),
  })
  fireEvent.click(row2Trigger)
  fireEvent.click(await screen.findByRole('option', { name: /Generate new/ }))
  fireEvent.click(screen.getByRole('button', { name: t('common.save') }))
  expect(onSave).toHaveBeenLastCalledWith(
    expect.objectContaining({
      past_payments_account_id: 'chk-1',
      skip_existing_past_payments: true,
      past_payments_resolutions: [
        { number: 1, action: 'link', transaction_id: 'tx-1' },
        { number: 2, action: 'generate' },
      ],
    }),
  )

  // Zero-payment interest-coverage warning still displays.
  fireEvent.change(screen.getByLabelText(t('accounts.balanceLoan')), { target: { value: '100000' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanOriginalAmount')), { target: { value: '10000' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanInterestRate')), { target: { value: '12' } })
  await screen.findByText(t('accounts.loanPastPaymentsPreviewZeroBelowInterest'))
})

it('sends skip_existing_past_payments: true even when saving before the preview finishes loading', async () => {
  const { accounts: accountsApi } = await import('@/lib/api')
  vi.mocked(accountsApi.list).mockResolvedValue([
    {
      id: 'chk-1',
      name: 'Main Checking',
      display_name: null,
      type: 'checking',
      currency: 'USD',
      is_closed: false,
      connection_id: null,
      balance_date: '2020-01-01',
    } as never,
  ])
  vi.mocked(accountsApi.previewLoanPastPayments).mockImplementation(() => new Promise(() => { }))

  const onSave = vi.fn()
  renderWithProviders(<AccountDialog open onClose={vi.fn()} account={null} onSave={onSave} loading={false} />)

  fireEvent.change(screen.getByLabelText(t('accounts.accountName')), { target: { value: 'Home mortgage' } })
  fireEvent.change(screen.getByLabelText(t('accounts.accountType')), { target: { value: 'loan' } })
  fireEvent.change(screen.getByLabelText(t('accounts.balanceLoan')), { target: { value: '1200' } })
  fireEvent.change(screen.getByLabelText(t('accounts.balanceDate')), { target: { value: '2020-01-01' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanOriginalAmount')), { target: { value: '1200' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanInterestRate')), { target: { value: '0' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanTermMonths')), { target: { value: '12' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanFirstPayment')), { target: { value: '2020-02-01' } })

  fireEvent.click(screen.getByRole('switch', { name: t('accounts.loanGeneratePastPayments') }))
  const payerTrigger = await screen.findByRole('combobox', { name: t('accounts.loanPastPaymentsAccount') })
  fireEvent.click(payerTrigger)
  fireEvent.click(await screen.findByRole('option', { name: 'Main Checking' }))

  expect(screen.queryByTestId('past-payments-preview')).not.toBeInTheDocument()
  fireEvent.click(screen.getByRole('button', { name: t('common.save') }))

  expect(onSave).toHaveBeenCalledWith(
    expect.objectContaining({
      generate_past_payments: true,
      past_payments_account_id: 'chk-1',
      skip_existing_past_payments: true,
    }),
  )
})

it('shows real matched amount while keeping remaining new expense total scheduled', async () => {
  const { accounts: accountsApi } = await import('@/lib/api')
  vi.mocked(accountsApi.list).mockResolvedValue([
    {
      id: 'chk-1',
      name: 'Main Checking',
      display_name: null,
      type: 'checking',
      currency: 'USD',
      is_closed: false,
      connection_id: null,
      balance_date: '2020-01-01',
    } as never,
  ])
  vi.mocked(accountsApi.previewLoanPastPayments).mockResolvedValue({
    total_count: 2,
    expense_count: 2,
    expense_total: 2869.42,
    principal_only_count: 0,
    principal_only_total: 0,
    matched_count: 1,
    matched_total: 1500,
    unmatched_expense_total: 1434.71,
    matched_payments: [
      {
        number: 1,
        due_date: '2020-02-01',
        scheduled_amount: 1434.71,
        recommended_action: 'link',
        candidates: [
          {
            transaction_id: 'tx-ins',
            date: '2020-02-01',
            amount: 1500,
            description: 'Mortgage + Insurance',
            can_link: true,
          },
        ],
      },
    ],
    stop_reason: null,
  })

  renderWithProviders(<AccountDialog open onClose={vi.fn()} account={null} onSave={vi.fn()} loading={false} />)

  fireEvent.change(screen.getByLabelText(t('accounts.accountName')), { target: { value: 'Home mortgage' } })
  fireEvent.change(screen.getByLabelText(t('accounts.accountType')), { target: { value: 'loan' } })
  fireEvent.change(screen.getByLabelText(t('accounts.balanceLoan')), { target: { value: '239298' } })
  fireEvent.change(screen.getByLabelText(t('accounts.balanceDate')), { target: { value: '2020-01-01' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanOriginalAmount')), { target: { value: '239298' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanInterestRate')), { target: { value: '6' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanTermMonths')), { target: { value: '360' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanFirstPayment')), { target: { value: '2020-02-01' } })

  fireEvent.click(screen.getByRole('switch', { name: t('accounts.loanGeneratePastPayments') }))
  const payerTrigger = await screen.findByRole('combobox', { name: t('accounts.loanPastPaymentsAccount') })
  fireEvent.click(payerTrigger)
  fireEvent.click(await screen.findByRole('option', { name: 'Main Checking' }))

  const preview = await screen.findByTestId('past-payments-preview')
  expect(preview).toHaveTextContent('$1,500.00')
  expect(preview).toHaveTextContent('$1,434.71')
  expect(preview).not.toHaveTextContent('$1,369.42')
})

it('shows an error message with a retry button when the payment preview fails', async () => {
  const { accounts: accountsApi } = await import('@/lib/api')
  vi.mocked(accountsApi.previewLoanPastPayments)
    .mockRejectedValueOnce(new Error('Network error'))
    .mockResolvedValueOnce({
      total_count: 12,
      expense_count: 0,
      expense_total: 0,
      principal_only_count: 12,
      principal_only_total: 1200,
      matched_count: 0,
      matched_total: 0,
      unmatched_expense_total: 0,
      matched_payments: [],
      stop_reason: null,
    })

  const onSave = vi.fn()
  renderWithProviders(<AccountDialog open onClose={vi.fn()} account={null} onSave={onSave} loading={false} />)

  fireEvent.change(screen.getByLabelText(t('accounts.accountName')), { target: { value: 'Home mortgage' } })
  fireEvent.change(screen.getByLabelText(t('accounts.accountType')), { target: { value: 'loan' } })
  fireEvent.change(screen.getByLabelText(t('accounts.balanceLoan')), { target: { value: '1200' } })
  fireEvent.change(screen.getByLabelText(t('accounts.balanceDate')), { target: { value: '2020-01-01' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanOriginalAmount')), { target: { value: '1200' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanInterestRate')), { target: { value: '0' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanTermMonths')), { target: { value: '12' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanFirstPayment')), { target: { value: '2020-02-01' } })

  fireEvent.click(screen.getByRole('switch', { name: t('accounts.loanGeneratePastPayments') }))

  const errorBanner = await screen.findByTestId('past-payments-preview-error')
  expect(errorBanner).toHaveTextContent(t('accounts.loanPastPaymentsPreviewFailed'))
  const retryButton = within(errorBanner).getByRole('button', { name: t('common.retry') })
  fireEvent.click(retryButton)

  expect(onSave).not.toHaveBeenCalled()
  await screen.findByText(/Will create 12 principal repayments/)
  expect(screen.queryByTestId('past-payments-preview-error')).not.toBeInTheDocument()
})

it('flags duplicate loan terms and requires confirmation before saving', async () => {
  const { accounts: accountsApi } = await import('@/lib/api')
  vi.mocked(accountsApi.list).mockResolvedValue([
    {
      id: 'existing-loan',
      name: 'Existing Home Mortgage',
      display_name: null,
      type: 'loan',
      currency: 'USD',
      is_closed: false,
      connection_id: null,
      loan_original_amount: 200000,
      loan_interest_rate: 6,
      loan_rate_period: 'yearly_nominal',
      loan_term_months: 360,
      loan_first_payment_date: '2020-02-01',
      loan_amortization: 'price',
      loan_readjustments: null,
    } as never,
  ])

  const onSave = vi.fn()
  renderWithProviders(<AccountDialog open onClose={vi.fn()} account={null} onSave={onSave} loading={false} />)

  fireEvent.change(screen.getByLabelText(t('accounts.accountName')), { target: { value: 'Second copy' } })
  fireEvent.change(screen.getByLabelText(t('accounts.accountType')), { target: { value: 'loan' } })
  fireEvent.change(screen.getByLabelText(t('accounts.balanceLoan')), { target: { value: '200000' } })
  fireEvent.change(screen.getByLabelText(t('accounts.balanceDate')), { target: { value: '2020-01-01' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanOriginalAmount')), { target: { value: '200000' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanInterestRate')), { target: { value: '6' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanTermMonths')), { target: { value: '360' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanFirstPayment')), { target: { value: '2020-02-01' } })

  // Duplicate warning appears and blocks saving until confirmed.
  const warning = await screen.findByTestId('duplicate-loan-warning')
  expect(warning).toHaveTextContent('Existing Home Mortgage')
  expect(warning).not.toHaveTextContent(t('accounts.duplicateLoanTermsPastPaymentsNote'))
  const saveButton = screen.getByRole('button', { name: t('common.save') })
  expect(saveButton).toBeDisabled()

  // Turning on past-payment generation adds the extra duplicate-installments note.
  fireEvent.click(screen.getByRole('switch', { name: t('accounts.loanGeneratePastPayments') }))
  expect(screen.getByTestId('duplicate-loan-warning')).toHaveTextContent(
    t('accounts.duplicateLoanTermsPastPaymentsNote'),
  )

  // Checking confirmation enables Save and includes confirm_duplicate_loan: true.
  const confirmBox = within(screen.getByTestId('duplicate-loan-warning')).getByRole('checkbox')
  fireEvent.click(confirmBox)
  expect(saveButton).not.toBeDisabled()
  fireEvent.click(saveButton)
  expect(onSave).toHaveBeenLastCalledWith(
    expect.objectContaining({
      confirm_duplicate_loan: true,
    }),
  )

  // Changing a term clears the duplicate flag and saves without confirm_duplicate_loan.
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanOriginalAmount')), { target: { value: '250000' } })
  expect(screen.queryByTestId('duplicate-loan-warning')).not.toBeInTheDocument()
  fireEvent.click(saveButton)
  expect(onSave.mock.calls.at(-1)?.[0]).not.toHaveProperty('confirm_duplicate_loan')
})

it('flags duplicate terms when editing a loan to match another active loan, and supports 409 server fallback', async () => {
  const { accounts: accountsApi } = await import('@/lib/api')
  vi.mocked(accountsApi.list).mockResolvedValue([
    {
      id: 'loan-other',
      name: 'Primary Mortgage',
      display_name: null,
      type: 'loan',
      currency: 'USD',
      is_closed: false,
      connection_id: null,
      loan_original_amount: 200000,
      loan_interest_rate: 6,
      loan_rate_period: 'yearly_nominal',
      loan_term_months: 360,
      loan_first_payment_date: '2020-02-01',
      loan_amortization: 'price',
      loan_readjustments: null,
    } as never,
  ])

  const editingLoan = {
    ...loan,
    id: 'loan-editing',
    name: 'Editable Loan',
    balance: 150000,
    currency: 'USD',
    is_closed: false,
    loan_original_amount: 150000,
    loan_interest_rate: 6,
    loan_rate_period: 'yearly_nominal',
    loan_term_months: 360,
    loan_first_payment_date: '2020-02-01',
    loan_amortization: 'price',
    loan_readjustments: null,
  } as Account

  const onSave = vi.fn()
  const { unmount } = renderWithProviders(
    <AccountDialog open onClose={vi.fn()} account={editingLoan} onSave={onSave} loading={false} />,
  )

  // Editing to match Primary Mortgage triggers the warning and disables Save until confirmed.
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanOriginalAmount')), { target: { value: '200000' } })
  const warning = await screen.findByTestId('duplicate-loan-warning')
  expect(warning).toHaveTextContent('Primary Mortgage')
  const saveButton = screen.getByRole('button', { name: t('common.save') })
  expect(saveButton).toBeDisabled()

  fireEvent.click(within(warning).getByRole('checkbox'))
  fireEvent.click(saveButton)
  expect(onSave).toHaveBeenLastCalledWith(
    expect.objectContaining({
      confirm_duplicate_loan: true,
    }),
  )
  unmount()

  // Server 409 fallback surfaces the warning and confirmation checkbox even with an empty local list.
  vi.mocked(accountsApi.list).mockResolvedValue([])
  const onSaveFallback = vi.fn()
  renderWithProviders(
    <AccountDialog
      open
      onClose={vi.fn()}
      account={null}
      onSave={onSaveFallback}
      loading={false}
      serverDuplicateLoanName="Stale Cache Mortgage"
    />,
  )
  fireEvent.change(screen.getByLabelText(t('accounts.accountName')), { target: { value: 'New Mortgage' } })
  fireEvent.change(screen.getByLabelText(t('accounts.accountType')), { target: { value: 'loan' } })
  const fallbackWarning = await screen.findByTestId('duplicate-loan-warning')
  expect(fallbackWarning).toHaveTextContent('Stale Cache Mortgage')
  const fallbackSave = screen.getByRole('button', { name: t('common.save') })
  expect(fallbackSave).toBeDisabled()
  fireEvent.click(within(fallbackWarning).getByRole('checkbox'))
  fireEvent.click(fallbackSave)
  expect(onSaveFallback).toHaveBeenCalledWith(
    expect.objectContaining({
      confirm_duplicate_loan: true,
    }),
  )
})

it('prompts to regenerate generated past payments only when editing schedule-affecting fields', () => {
  const editableLoan = {
    ...loan,
    id: 'loan-regen',
    name: 'My Mortgage',
    balance: 10000,
    currency: 'USD',
    is_closed: false,
    generated_past_payments_count: 3,
    can_undo_generated_past_payments: true,
  } as Account

  const onSave = vi.fn()
  const { unmount } = renderWithProviders(
    <AccountDialog open onClose={vi.fn()} account={editableLoan} onSave={onSave} loading={false} />,
  )

  // Unchanged or renaming only does not show the regeneration prompt.
  expect(screen.queryByTestId('regenerate-past-payments-prompt')).not.toBeInTheDocument()
  fireEvent.change(screen.getByLabelText(t('accounts.accountName')), { target: { value: 'Renamed Mortgage' } })
  expect(screen.queryByTestId('regenerate-past-payments-prompt')).not.toBeInTheDocument()

  // Changing a contract term reveals the opt-in prompt (off by default).
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanInterestRate')), { target: { value: '0.8' } })
  const prompt = screen.getByTestId('regenerate-past-payments-prompt')
  const toggle = within(prompt).getByRole('switch')
  expect(toggle).not.toBeChecked()

  // Saving while off does not include regenerate_past_payments.
  fireEvent.click(screen.getByRole('button', { name: t('common.save') }))
  expect(onSave.mock.calls.at(-1)?.[0]).not.toHaveProperty('regenerate_past_payments')

  // Turning the switch on sends regenerate_past_payments: true.
  fireEvent.click(toggle)
  fireEvent.click(screen.getByRole('button', { name: t('common.save') }))
  expect(onSave).toHaveBeenLastCalledWith(
    expect.objectContaining({
      regenerate_past_payments: true,
    }),
  )
  unmount()

  // Hidden when hand-entered breakdowns block undo/regeneration.
  renderWithProviders(
    <AccountDialog
      open
      onClose={vi.fn()}
      account={{ ...editableLoan, can_undo_generated_past_payments: false }}
      onSave={vi.fn()}
      loading={false}
    />,
  )
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanInterestRate')), { target: { value: '0.8' } })
  expect(screen.queryByTestId('regenerate-past-payments-prompt')).not.toBeInTheDocument()
})

it('shows per-installment suggest-and-link review when regenerating on edit and sends past_payments_resolutions', async () => {
  const { accounts: accountsApi } = await import('@/lib/api')
  vi.mocked(accountsApi.previewLoanPastPayments).mockResolvedValue({
    total_count: 13,
    expense_count: 13,
    expense_total: 11281.66,
    principal_only_count: 0,
    principal_only_total: 0,
    matched_count: 1,
    matched_total: 850,
    unmatched_expense_total: 10413.84,
    matched_payments: [
      {
        number: 1,
        due_date: '2025-03-10',
        scheduled_amount: 836.44,
        recommended_action: 'link',
        candidates: [
          {
            transaction_id: 'tx-bundled-1',
            date: '2025-03-10',
            amount: 850,
            description: 'Mortgage + insurance Mar',
            can_link: true,
            currently_linked: true,
          },
        ],
      },
    ],
    stop_reason: null,
  })

  const editableLoan = {
    ...loan,
    id: 'loan-edit-link',
    name: 'Bundled Mortgage',
    balance: 100000,
    balance_date: '2025-02-15',
    currency: 'USD',
    is_closed: false,
    generated_past_payments_count: 7,
    can_undo_generated_past_payments: true,
  } as Account

  const onSave = vi.fn()
  renderWithProviders(
    <AccountDialog open onClose={vi.fn()} account={editableLoan} onSave={onSave} loading={false} />,
  )

  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanInterestRate')), { target: { value: '8.5' } })
  const prompt = screen.getByTestId('regenerate-past-payments-prompt')
  fireEvent.click(within(prompt).getByRole('switch'))

  const matches = await screen.findByTestId('regenerate-past-payments-matches')
  expect(matches).toHaveTextContent('Mortgage + insurance Mar')
  expect(matches).toHaveTextContent(t('accounts.loanPastPaymentsAlreadyLinkedBadge'))
  expect(matches).toHaveTextContent('13.56')
  expect(accountsApi.previewLoanPastPayments).toHaveBeenCalledWith(
    expect.objectContaining({ account_id: 'loan-edit-link' }),
  )

  fireEvent.click(screen.getByRole('button', { name: t('common.save') }))
  expect(onSave).toHaveBeenLastCalledWith(
    expect.objectContaining({
      regenerate_past_payments: true,
      past_payments_resolutions: [
        { number: 1, action: 'link', transaction_id: 'tx-bundled-1' },
      ],
    }),
  )
})

it('shows optional fees/insurance input when generating past expense payments and sends past_payments_fees', async () => {
  const { accounts: accountsApi } = await import('@/lib/api')
  const onSave = vi.fn()
  renderWithProviders(<AccountDialog open onClose={vi.fn()} account={null} onSave={onSave} loading={false} />)

  fireEvent.change(screen.getByLabelText(t('accounts.accountName')), { target: { value: 'Home mortgage' } })
  fireEvent.change(screen.getByLabelText(t('accounts.accountType')), { target: { value: 'loan' } })
  fireEvent.change(screen.getByLabelText(t('accounts.balanceLoan')), { target: { value: '200000' } })
  fireEvent.change(screen.getByLabelText(t('accounts.balanceDate')), { target: { value: '2020-01-01' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanOriginalAmount')), { target: { value: '250000' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanInterestRate')), { target: { value: '6' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanTermMonths')), { target: { value: '360' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanFirstPayment')), { target: { value: '2020-02-01' } })

  fireEvent.click(screen.getByRole('switch', { name: t('accounts.loanGeneratePastPayments') }))
  // Principal-only mode does not show fees/insurance input.
  expect(screen.queryByLabelText(t('accounts.loanPastPaymentsFees'))).not.toBeInTheDocument()

  // Selecting a paying account reveals the optional fees/insurance field.
  const payerTrigger = await screen.findByRole('combobox', { name: t('accounts.loanPastPaymentsAccount') })
  fireEvent.click(payerTrigger)
  fireEvent.click(await screen.findByRole('option', { name: t('accounts.loanPastPaymentsAccountCreate') }))

  const feesInput = screen.getByLabelText(t('accounts.loanPastPaymentsFees'))
  expect(feesInput).toBeInTheDocument()
  expect(screen.getByText(t('accounts.loanPastPaymentsFeesHint'))).toBeInTheDocument()

  // Rejects invalid negative fees.
  fireEvent.change(feesInput, { target: { value: '-15' } })
  fireEvent.click(screen.getByRole('button', { name: t('common.save') }))
  expect(onSave).not.toHaveBeenCalled()
  expect(feesInput).toHaveAttribute('aria-invalid', 'true')

  // Valid fees are passed to preview and save payload.
  fireEvent.change(feesInput, { target: { value: '45.50' } })
  await screen.findByTestId('past-payments-preview')
  expect(accountsApi.previewLoanPastPayments).toHaveBeenCalledWith(
    expect.objectContaining({
      create_past_payments_account: true,
      past_payments_fees: 45.5,
    }),
  )

  fireEvent.click(screen.getByRole('button', { name: t('common.save') }))
  expect(onSave).toHaveBeenCalledWith(
    expect.objectContaining({
      generate_past_payments: true,
      create_past_payments_account: true,
      past_payments_fees: 45.5,
    }),
  )
})

it('shows optional fees/insurance input when regenerating past payments on edit', async () => {
  const { accounts: accountsApi } = await import('@/lib/api')
  vi.mocked(accountsApi.previewLoanPastPayments).mockResolvedValue({
    total_count: 4,
    expense_count: 4,
    expense_total: 3545.76,
    principal_only_count: 0,
    principal_only_total: 0,
    matched_count: 0,
    matched_total: 0,
    unmatched_expense_total: 3545.76,
    matched_payments: [],
    stop_reason: null,
  })

  const editableLoan = {
    ...loan,
    id: 'loan-edit-fees',
    name: 'Editable Mortgage',
    balance: 100000,
    balance_date: '2025-02-15',
    currency: 'USD',
    is_closed: false,
    generated_past_payments_count: 4,
    can_undo_generated_past_payments: true,
  } as Account

  const onSave = vi.fn()
  renderWithProviders(
    <AccountDialog open onClose={vi.fn()} account={editableLoan} onSave={onSave} loading={false} />,
  )

  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanInterestRate')), { target: { value: '8.5' } })
  const prompt = screen.getByTestId('regenerate-past-payments-prompt')
  fireEvent.click(within(prompt).getByRole('switch'))

  const feesInput = within(prompt).getByLabelText(t('accounts.loanPastPaymentsFees'))
  fireEvent.change(feesInput, { target: { value: '50' } })
  await screen.findByTestId('regenerate-past-payments-preview')
  expect(accountsApi.previewLoanPastPayments).toHaveBeenCalledWith(
    expect.objectContaining({
      account_id: 'loan-edit-fees',
      past_payments_fees: 50,
    }),
  )

  fireEvent.click(screen.getByRole('button', { name: t('common.save') }))
  expect(onSave).toHaveBeenLastCalledWith(
    expect.objectContaining({
      regenerate_past_payments: true,
      past_payments_fees: 50,
    }),
  )
})

it('clears stale resolution overrides when moving first-payment date from February to March', async () => {
  const { accounts: accountsApi } = await import('@/lib/api')
  vi.mocked(accountsApi.list).mockResolvedValue([
    {
      id: 'chk-1',
      name: 'Main Checking',
      display_name: null,
      type: 'checking',
      currency: 'USD',
      is_closed: false,
      connection_id: null,
      balance_date: '2026-01-01',
    } as never,
  ])
  vi.mocked(accountsApi.previewLoanPastPayments).mockImplementation(async (payload) => {
    const isMarch = payload.loan_first_payment_date === '2026-03-10'
    return {
      total_count: isMarch ? 1 : 2,
      expense_count: isMarch ? 1 : 2,
      expense_total: isMarch ? 836.44 : 1672.88,
      principal_only_count: 0,
      principal_only_total: 0,
      matched_count: 1,
      matched_total: 836.44,
      unmatched_expense_total: isMarch ? 0 : 836.44,
      matched_payments: [
        {
          number: 1,
          due_date: isMarch ? '2026-03-10' : '2026-02-10',
          scheduled_amount: 836.44,
          recommended_action: 'link',
          candidates: [
            {
              transaction_id: isMarch ? 'tx-mar-1' : 'tx-feb-1',
              date: isMarch ? '2026-03-10' : '2026-02-10',
              amount: 836.44,
              description: isMarch ? 'March debit' : 'February debit',
              can_link: true,
            },
            ...(!isMarch
              ? [
                {
                  transaction_id: 'tx-feb-2',
                  date: '2026-02-11',
                  amount: 836.44,
                  description: 'February alt',
                  can_link: true,
                },
              ]
              : []),
          ],
        },
      ],
      stop_reason: null,
    }
  })

  const onSave = vi.fn()
  renderWithProviders(<AccountDialog open onClose={vi.fn()} account={null} onSave={onSave} loading={false} />)

  fireEvent.change(screen.getByLabelText(t('accounts.accountName')), { target: { value: 'Shifted mortgage' } })
  fireEvent.change(screen.getByLabelText(t('accounts.accountType')), { target: { value: 'loan' } })
  fireEvent.change(screen.getByLabelText(t('accounts.balanceLoan')), { target: { value: '100000' } })
  fireEvent.change(screen.getByLabelText(t('accounts.balanceDate')), { target: { value: '2026-01-15' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanOriginalAmount')), { target: { value: '100000' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanInterestRate')), { target: { value: '8' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanTermMonths')), { target: { value: '240' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanFirstPayment')), { target: { value: '2026-02-10' } })

  fireEvent.click(screen.getByRole('switch', { name: t('accounts.loanGeneratePastPayments') }))
  const payerTrigger = await screen.findByRole('combobox', { name: t('accounts.loanPastPaymentsAccount') })
  fireEvent.click(payerTrigger)
  fireEvent.click(await screen.findByRole('option', { name: 'Main Checking' }))

  // Pick the alternate February debit for installment #1.
  const rowTrigger = await screen.findByRole('combobox', {
    name: t('accounts.loanPastPaymentsRowActionLabel', { number: 1 }),
  })
  fireEvent.click(rowTrigger)
  fireEvent.click(await screen.findByRole('option', { name: /February alt/ }))

  // Move first-payment date to March; preview refreshes with tx-mar-1.
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanFirstPayment')), {
    target: { value: '2026-03-10' },
  })
  await waitFor(() => {
    expect(
      screen.getByRole('combobox', {
        name: t('accounts.loanPastPaymentsRowActionLabel', { number: 1 }),
      }),
    ).toHaveTextContent(/March debit/)
  })

  fireEvent.click(screen.getByRole('button', { name: t('common.save') }))
  expect(onSave).toHaveBeenLastCalledWith(
    expect.objectContaining({
      past_payments_resolutions: [
        { number: 1, action: 'link', transaction_id: 'tx-mar-1' },
      ],
    }),
  )
})

it('reports skipped installments separately from linked payments in the preview summary', async () => {
  const { accounts: accountsApi } = await import('@/lib/api')
  vi.mocked(accountsApi.list).mockResolvedValue([
    {
      id: 'chk-1',
      name: 'Main Checking',
      display_name: null,
      type: 'checking',
      currency: 'USD',
      is_closed: false,
      connection_id: null,
      balance_date: '2026-01-01',
    } as never,
  ])
  vi.mocked(accountsApi.previewLoanPastPayments).mockResolvedValue({
    total_count: 1,
    expense_count: 1,
    expense_total: 836.44,
    principal_only_count: 0,
    principal_only_total: 0,
    matched_count: 1,
    matched_total: 836.44,
    unmatched_expense_total: 0,
    matched_payments: [
      {
        number: 1,
        due_date: '2026-02-10',
        scheduled_amount: 836.44,
        recommended_action: 'link',
        candidates: [
          {
            transaction_id: 'tx-feb-1',
            date: '2026-02-10',
            amount: 836.44,
            description: 'February debit',
            can_link: true,
          },
        ],
      },
    ],
    stop_reason: null,
  })

  renderWithProviders(<AccountDialog open onClose={vi.fn()} account={null} onSave={vi.fn()} loading={false} />)

  fireEvent.change(screen.getByLabelText(t('accounts.accountName')), { target: { value: 'Skip summary loan' } })
  fireEvent.change(screen.getByLabelText(t('accounts.accountType')), { target: { value: 'loan' } })
  fireEvent.change(screen.getByLabelText(t('accounts.balanceLoan')), { target: { value: '100000' } })
  fireEvent.change(screen.getByLabelText(t('accounts.balanceDate')), { target: { value: '2026-01-15' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanOriginalAmount')), { target: { value: '100000' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanInterestRate')), { target: { value: '8' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanTermMonths')), { target: { value: '240' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanFirstPayment')), { target: { value: '2026-02-10' } })

  fireEvent.click(screen.getByRole('switch', { name: t('accounts.loanGeneratePastPayments') }))
  const payerTrigger = await screen.findByRole('combobox', { name: t('accounts.loanPastPaymentsAccount') })
  fireEvent.click(payerTrigger)
  fireEvent.click(await screen.findByRole('option', { name: 'Main Checking' }))

  const rowTrigger = await screen.findByRole('combobox', {
    name: t('accounts.loanPastPaymentsRowActionLabel', { number: 1 }),
  })
  fireEvent.click(rowTrigger)
  fireEvent.click(await screen.findByRole('option', { name: t('accounts.loanPastPaymentsActionSkip') }))

  const preview = await screen.findByTestId('past-payments-preview')
  expect(preview).toHaveTextContent(
    t('accounts.loanPastPaymentsPreviewAllSkippedOnly', { skippedCount: 1 }),
  )
  expect(preview).not.toHaveTextContent(/will link them to the loan/i)
})

it('prompts to regenerate standalone principal-only generated entries without showing fees', async () => {
  const { accounts: accountsApi } = await import('@/lib/api')
  vi.mocked(accountsApi.previewLoanPastPayments).mockResolvedValue({
    total_count: 3,
    expense_count: 0,
    expense_total: 0,
    principal_only_count: 3,
    principal_only_total: 500,
    matched_count: 0,
    matched_total: 0,
    matched_payments: [],
    stop_reason: null,
  })

  const principalOnlyLoan = {
    ...loan,
    id: 'loan-principal-only',
    name: 'Principal Only Loan',
    balance: 100000,
    balance_date: '2025-12-15',
    currency: 'USD',
    is_closed: false,
    generated_past_payments_count: 0,
    can_undo_generated_past_payments: false,
    generated_standalone_payments_count: 3,
    can_regenerate_past_payments: true,
  } as Account

  const onSave = vi.fn()
  renderWithProviders(
    <AccountDialog open onClose={vi.fn()} account={principalOnlyLoan} onSave={onSave} loading={false} />,
  )

  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanInterestRate')), { target: { value: '8.5' } })
  const prompt = screen.getByTestId('regenerate-past-payments-prompt')
  expect(prompt).toHaveTextContent(
    t('accounts.regeneratePastPaymentsPrincipalLabel', { count: 3 }),
  )

  fireEvent.click(within(prompt).getByRole('switch'))
  expect(within(prompt).queryByLabelText(t('accounts.loanPastPaymentsFees'))).not.toBeInTheDocument()

  fireEvent.click(screen.getByRole('button', { name: t('common.save') }))
  expect(onSave).toHaveBeenLastCalledWith(
    expect.objectContaining({
      regenerate_past_payments: true,
    }),
  )
  expect(onSave.mock.calls.at(-1)?.[0]).not.toHaveProperty('past_payments_fees')
})

it('truncates long paying account and matched payment descriptions in the loan dialog', async () => {
  const { accounts: accountsApi } = await import('@/lib/api')
  const longCheckingName = 'VeryLongCheckingAccountNameWithoutSpaces'.repeat(5)
  const longPaymentDesc = 'VeryLongMortgagePaymentDescriptionWithoutSpaces'.repeat(5)
  vi.mocked(accountsApi.list).mockResolvedValue([
    {
      id: 'chk-long',
      name: longCheckingName,
      type: 'checking',
      balance: 50000,
      current_balance: 50000,
      currency: 'USD',
      connection_id: null,
      is_closed: false,
    } as Account,
  ])
  vi.mocked(accountsApi.previewLoanPastPayments).mockResolvedValue({
    total_count: 1,
    expense_count: 1,
    expense_total: 836.44,
    principal_only_count: 0,
    principal_only_total: 0,
    matched_count: 1,
    matched_total: 850,
    unmatched_expense_total: 0,
    matched_payments: [
      {
        number: 1,
        due_date: '2026-01-10',
        scheduled_amount: 836.44,
        fees_amount: 0,
        recommended_action: 'link',
        candidates: [
          {
            transaction_id: 'tx-long-1',
            date: '2026-01-10',
            amount: 850,
            description: longPaymentDesc,
            can_link: true,
            currently_linked: false,
          },
        ],
      },
    ],
    stop_reason: null,
  })

  renderWithProviders(
    <AccountDialog open onClose={vi.fn()} account={null} onSave={vi.fn()} loading={false} />,
  )

  fireEvent.change(screen.getByLabelText(t('accounts.accountName')), { target: { value: 'Long name loan' } })
  fireEvent.change(screen.getByLabelText(t('accounts.accountType')), { target: { value: 'loan' } })
  fireEvent.change(screen.getByLabelText(t('accounts.balanceLoan')), { target: { value: '100000' } })
  fireEvent.change(screen.getByLabelText(t('accounts.balanceDate')), { target: { value: '2025-12-15' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanOriginalAmount')), { target: { value: '100000' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanInterestRate')), { target: { value: '8' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanTermMonths')), { target: { value: '240' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanFirstPayment')), { target: { value: '2026-01-10' } })
  fireEvent.click(screen.getByRole('switch', { name: t('accounts.loanGeneratePastPayments') }))

  const payerTrigger = await screen.findByRole('combobox', { name: t('accounts.loanPastPaymentsAccount') })
  expect(payerTrigger.className).toContain('min-w-0')
  expect(payerTrigger.className).toContain('overflow-hidden')
  fireEvent.click(payerTrigger)
  fireEvent.click(await screen.findByRole('option', { name: longCheckingName }))

  const rowTrigger = await screen.findByRole('combobox', {
    name: t('accounts.loanPastPaymentsRowActionLabel', { number: 1 }),
  })
  expect(rowTrigger.className).toContain('min-w-0')
  expect(rowTrigger.className).toContain('overflow-hidden')
})

it('prompts to regenerate when a loan only has generated linked payments', async () => {
  const { accounts: accountsApi } = await import('@/lib/api')
  vi.mocked(accountsApi.previewLoanPastPayments).mockResolvedValue({
    total_count: 2,
    expense_count: 2,
    expense_total: 1700,
    principal_only_count: 0,
    principal_only_total: 0,
    matched_count: 2,
    matched_total: 1700,
    matched_payments: [],
    stop_reason: null,
  })

  const linkedOnlyLoan = {
    ...loan,
    id: 'loan-linked-only',
    name: 'Linked Only Loan',
    balance: 100000,
    balance_date: '2025-12-15',
    currency: 'USD',
    is_closed: false,
    generated_past_payments_count: 0,
    can_undo_generated_past_payments: false,
    generated_standalone_payments_count: 0,
    can_regenerate_past_payments: true,
  } as Account

  const onSave = vi.fn()
  renderWithProviders(
    <AccountDialog open onClose={vi.fn()} account={linkedOnlyLoan} onSave={onSave} loading={false} />,
  )

  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanInterestRate')), { target: { value: '8.5' } })
  const prompt = screen.getByTestId('regenerate-past-payments-prompt')
  fireEvent.click(within(prompt).getByRole('switch'))
  fireEvent.click(screen.getByRole('button', { name: t('common.save') }))

  expect(onSave).toHaveBeenLastCalledWith(
    expect.objectContaining({
      regenerate_past_payments: true,
    }),
  )
})

it('waits for a working preview before enabling Save once the user has made resolution choices', async () => {
  const { accounts: accountsApi } = await import('@/lib/api')
  vi.mocked(accountsApi.list).mockResolvedValue([
    {
      id: 'chk-1',
      name: 'Main Checking',
      display_name: null,
      type: 'checking',
      currency: 'USD',
      is_closed: false,
      connection_id: null,
    } as never,
  ])

  const matchedPreview = {
    total_count: 1,
    expense_count: 1,
    expense_total: 836.44,
    principal_only_count: 0,
    principal_only_total: 0,
    matched_count: 1,
    matched_total: 836.44,
    matched_payments: [
      {
        number: 1,
        due_date: '2026-01-10',
        scheduled_amount: 836.44,
        recommended_action: 'link' as const,
        candidates: [
          {
            transaction_id: 'tx-1',
            date: '2026-01-10',
            amount: 836.44,
            description: 'Mortgage Jan',
            can_link: true,
          },
        ],
      },
    ],
    stop_reason: null,
  }

  let failNext = false
  vi.mocked(accountsApi.previewLoanPastPayments).mockImplementation(async (payload) => {
    if (failNext) {
      throw new Error('preview failed')
    }
    return {
      ...matchedPreview,
      expense_total: payload.loan_interest_rate === 8.5 ? 867.82 : 836.44,
    }
  })

  const onSave = vi.fn()
  renderWithProviders(<AccountDialog open onClose={vi.fn()} account={null} onSave={onSave} loading={false} />)

  fireEvent.change(screen.getByLabelText(t('accounts.accountName')), { target: { value: 'Home mortgage' } })
  fireEvent.change(screen.getByLabelText(t('accounts.accountType')), { target: { value: 'loan' } })
  fireEvent.change(screen.getByLabelText(t('accounts.balanceLoan')), { target: { value: '100000' } })
  fireEvent.change(screen.getByLabelText(t('accounts.balanceDate')), { target: { value: '2025-12-15' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanOriginalAmount')), { target: { value: '100000' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanInterestRate')), { target: { value: '8' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanTermMonths')), { target: { value: '240' } })
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanFirstPayment')), { target: { value: '2026-01-10' } })
  fireEvent.click(screen.getByRole('switch', { name: t('accounts.loanGeneratePastPayments') }))

  const payerTrigger = await screen.findByRole('combobox', { name: t('accounts.loanPastPaymentsAccount') })
  fireEvent.click(payerTrigger)
  fireEvent.click(await screen.findByRole('option', { name: 'Main Checking' }))

  // Pick "Generate all" so the user has explicit resolution choices.
  fireEvent.click(await screen.findByRole('button', { name: t('accounts.loanPastPaymentsGenerateAll') }))

  // Change the rate while the refreshed preview fails -> Save must stay disabled.
  failNext = true
  fireEvent.change(within(termsSection()).getByLabelText(t('accounts.loanInterestRate')), { target: { value: '8.5' } })

  const retryButton = await screen.findByRole('button', { name: t('common.retry') })
  const saveButton = screen.getByRole('button', { name: t('common.save') })
  expect(saveButton).toBeDisabled()
  fireEvent.click(saveButton)
  expect(onSave).not.toHaveBeenCalled()

  // Once the preview recovers, Save becomes enabled again and still honors "Generate all".
  failNext = false
  fireEvent.click(retryButton)
  await waitFor(() => {
    expect(screen.getByRole('button', { name: t('common.save') })).toBeEnabled()
  })
  fireEvent.click(screen.getByRole('button', { name: t('common.save') }))
  expect(onSave).toHaveBeenLastCalledWith(
    expect.objectContaining({
      past_payments_resolutions: [{ number: 1, action: 'generate' }],
    }),
  )
})
