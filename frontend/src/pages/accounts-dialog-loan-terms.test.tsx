import { fireEvent, screen, within } from '@testing-library/react'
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
  currencies: { list: vi.fn().mockResolvedValue([]) },
  assets: { list: vi.fn().mockResolvedValue([]) },
}))
// A plain input stands in for the calendar popover.
vi.mock('@/components/ui/date-picker-input', () => ({
  DatePickerInput: ({ value, onChange }: { value: string; onChange: (v: string) => void }) => (
    <input value={value} onChange={(e) => onChange(e.target.value)} />
  ),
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
