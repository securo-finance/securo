import { fireEvent, screen, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { renderWithProviders, t } from '@/test/utils'
import type { Account } from '@/types'

// The balances screen reads its numbers in the screen's format (#2518):
// pt-BR writes "1.234,56", and a browser number field took only the dot.
const display = vi.hoisted(() => ({ locale: 'pt-BR', settled: true }))
vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => display.locale,
  useDisplayLocaleSettled: () => display.settled,
  useDateLocale: () => display.locale,
}))
vi.mock('@/contexts/auth-context', () => ({ useAuth: () => ({ user: null }) }))
vi.mock('@/lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api')>()),
  currencies: { list: vi.fn().mockResolvedValue([]) },
  assets: { list: vi.fn().mockResolvedValue([]) },
}))
vi.mock('@/components/ui/date-picker-input', () => ({
  DatePickerInput: ({ value, onChange }: { value: string; onChange: (v: string) => void }) => (
    <input value={value} onChange={(e) => onChange(e.target.value)} />
  ),
}))

import { AccountDialog } from './accounts'
import { CreditCardSettingsDialog } from './account-detail'

beforeEach(() => {
  display.locale = 'pt-BR'
  display.settled = true
})

const loan = {
  id: 'loan-1',
  connection_id: null,
  name: 'Financiamento',
  display_name: null,
  type: 'loan',
  balance: 30000,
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
  loan_readjustments: [{ date: '2027-02-10', percent: 4.72 }],
} as Account

function renderLoan(account: Account = loan) {
  const onSave = vi.fn()
  const view = renderWithProviders(<AccountDialog open onClose={vi.fn()} account={account} onSave={onSave} loading={false} />)
  return { onSave, ...view }
}

const rateField = () => screen.getByLabelText(t('accounts.loanInterestRate'))
const percentField = () => screen.getByRole('textbox', { name: t('accounts.loanReadjustmentPercent') })
const save = () => fireEvent.click(screen.getByRole('button', { name: t('common.save') }))

describe('the loan terms read the screen format', () => {
  it('opens the saved rate and readjustment in the display format', () => {
    renderLoan()

    expect(rateField()).toHaveValue('1,2')
    expect(percentField()).toHaveValue('4,72')
  })

  it('saves an untouched edit with the values it opened with', () => {
    const { onSave } = renderLoan()

    save()

    expect(onSave).toHaveBeenCalledWith(
      expect.objectContaining({
        loan_interest_rate: 1.2,
        loan_readjustments: [{ date: '2027-02-10', percent: 4.72 }],
      }),
    )
  })

  it('saves a rate typed with a comma', () => {
    const { onSave } = renderLoan()

    fireEvent.change(rateField(), { target: { value: '0,9875' } })
    save()

    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({ loan_interest_rate: 0.9875 }))
  })

  it('saves a pasted rate of 0.025 as 0.025, not 25', () => {
    const { onSave } = renderLoan()

    fireEvent.change(rateField(), { target: { value: '0.025' } })
    save()

    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({ loan_interest_rate: 0.025 }))
  })

  it('keeps every stored decimal of a saved rate', () => {
    const { onSave } = renderLoan({ ...loan, loan_interest_rate: 1.234567 })

    expect(rateField()).toHaveValue('1,234567')
    save()

    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({ loan_interest_rate: 1.234567 }))
  })

  it.each(['abc', '0,1234567', '100,5', '-1'])('refuses the rate %s and says why', (typed) => {
    const { onSave } = renderLoan()

    fireEvent.change(rateField(), { target: { value: typed } })
    save()

    expect(onSave).not.toHaveBeenCalled()
    expect(rateField()).toHaveAttribute('aria-invalid', 'true')
    expect(screen.getByRole('alert')).toHaveTextContent(t('common.invalidAmount', { example: '1234,56' }))
  })

  it('saves a readjustment typed with a comma', () => {
    const { onSave } = renderLoan()

    fireEvent.change(percentField(), { target: { value: '-0,5' } })
    save()

    expect(onSave).toHaveBeenCalledWith(
      expect.objectContaining({ loan_readjustments: [{ date: '2027-02-10', percent: -0.5 }] }),
    )
  })

  it('refuses a readjustment that does not read and points at it', () => {
    const { onSave } = renderLoan()

    fireEvent.change(percentField(), { target: { value: '4.72%' } })
    save()

    expect(onSave).not.toHaveBeenCalled()
    expect(percentField()).toHaveAttribute('aria-invalid', 'true')
  })
})

describe('the account dialog waits for the number format', () => {
  it('keeps the number fields and Save closed until the format loads', () => {
    display.settled = false
    renderLoan()

    expect(screen.getByLabelText(t('accounts.balanceLoan'))).toBeDisabled()
    expect(screen.getByLabelText(t('accounts.loanOriginalAmount'))).toBeDisabled()
    expect(rateField()).toBeDisabled()
    expect(percentField()).toBeDisabled()
    expect(screen.getByRole('button', { name: t('accounts.loanReadjustmentRemove') })).toBeDisabled()
    expect(screen.getByRole('button', { name: t('common.save') })).toBeDisabled()
  })

  it('writes the untouched terms again in the format that loads', () => {
    display.locale = 'en-US'
    display.settled = false
    const { rerender } = renderLoan()
    expect(rateField()).toHaveValue('1.2')

    display.locale = 'pt-BR'
    display.settled = true
    rerender(<AccountDialog open onClose={vi.fn()} account={loan} onSave={vi.fn()} loading={false} />)

    expect(rateField()).toHaveValue('1,2')
    expect(percentField()).toHaveValue('4,72')
  })

  it('keeps the number of edited terms when the format loads again', () => {
    display.locale = 'en-US'
    const onSave = vi.fn()
    const dialog = () => <AccountDialog open onClose={vi.fn()} account={loan} onSave={onSave} loading={false} />
    const { rerender } = renderWithProviders(dialog())
    fireEvent.change(screen.getByLabelText(t('accounts.loanOriginalAmount')), { target: { value: '60,000.5' } })
    fireEvent.change(rateField(), { target: { value: '1.25' } })
    fireEvent.change(percentField(), { target: { value: '3.5' } })

    display.settled = false
    rerender(dialog())
    display.locale = 'de-DE'
    display.settled = true
    rerender(dialog())

    expect(screen.getByLabelText(t('accounts.loanOriginalAmount'))).toHaveValue('60000,5')
    expect(rateField()).toHaveValue('1,25')
    expect(percentField()).toHaveValue('3,5')
    save()
    expect(onSave).toHaveBeenCalledWith(
      expect.objectContaining({
        loan_original_amount: 60000.5,
        loan_interest_rate: 1.25,
        loan_readjustments: [{ date: '2027-02-10', percent: 3.5 }],
      }),
    )
  })
})

describe('a loan rate typed under fr-FR that did not read', () => {
  it.each([
    ['1 2', 'en-US'],
    ['1 2', 'de-DE'],
    ['1\u00a02', 'en-US'],
  ])('keeps %s refused once %s loads, until it is edited', (typed, to) => {
    display.locale = 'fr-FR'
    const onSave = vi.fn()
    const dialog = () => <AccountDialog open onClose={vi.fn()} account={loan} onSave={onSave} loading={false} />
    const { rerender } = renderWithProviders(dialog())
    fireEvent.change(rateField(), { target: { value: typed } })
    expect(rateField()).toHaveAttribute('aria-invalid', 'true')

    display.locale = to
    rerender(dialog())

    expect(rateField()).toHaveAttribute('aria-invalid', 'true')
    save()
    expect(onSave).not.toHaveBeenCalled()

    fireEvent.change(rateField(), { target: { value: to === 'de-DE' ? '1,2' : '1.2' } })
    expect(rateField()).not.toHaveAttribute('aria-invalid')
    save()
    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({ loan_interest_rate: 1.2 }))
  })

  it('keeps a stale readjustment refused when the format changes again', () => {
    display.locale = 'fr-FR'
    const onSave = vi.fn()
    const dialog = () => <AccountDialog open onClose={vi.fn()} account={loan} onSave={onSave} loading={false} />
    const { rerender } = renderWithProviders(dialog())
    fireEvent.change(percentField(), { target: { value: '1 2' } })

    display.locale = 'en-US'
    rerender(dialog())
    display.locale = 'de-DE'
    rerender(dialog())

    expect(percentField()).toHaveValue('1 2')
    save()
    expect(onSave).not.toHaveBeenCalled()
    expect(percentField()).toHaveAttribute('aria-invalid', 'true')
  })
})

describe('the card settings read the limit in the screen format', () => {
  const card = { credit_limit: 5000.5, statement_close_day: 3, payment_due_day: 10 }

  function renderSettings() {
    const onSave = vi.fn()
    const view = renderWithProviders(
      <CreditCardSettingsDialog
        open
        onClose={vi.fn()}
        account={card}
        linkedCards={[]}
        linkedCardsLoading={false}
        linkedCardsError={false}
        onRetryLinkedCards={vi.fn()}
        onSave={onSave}
        loading={false}
      />,
    )
    const dialog = screen.getByRole('dialog')
    return { onSave, dialog, ...view }
  }
  const limitField = (dialog: HTMLElement) => within(dialog).getByLabelText(t('accounts.creditLimit'))

  it('opens the saved limit in the display format and saves it back unchanged', () => {
    const { onSave, dialog } = renderSettings()

    expect(limitField(dialog)).toHaveValue('5000,5')
    fireEvent.click(within(dialog).getByRole('button', { name: t('common.save') }))

    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({ credit_limit: 5000.5 }), [])
  })

  it('saves a limit typed as 1.234,56', () => {
    const { onSave, dialog } = renderSettings()

    fireEvent.change(limitField(dialog), { target: { value: '1.234,56' } })
    fireEvent.click(within(dialog).getByRole('button', { name: t('common.save') }))

    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({ credit_limit: 1234.56 }), [])
  })

  it('sends no limit when the field is cleared', () => {
    const { onSave, dialog } = renderSettings()

    fireEvent.change(limitField(dialog), { target: { value: '' } })
    fireEvent.click(within(dialog).getByRole('button', { name: t('common.save') }))

    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({ credit_limit: null }), [])
  })

  it.each(['abc', '10,555', '-5'])('refuses the limit %s and says why', (typed) => {
    const { onSave, dialog } = renderSettings()

    fireEvent.change(limitField(dialog), { target: { value: typed } })

    expect(within(dialog).getByRole('button', { name: t('common.save') })).toBeDisabled()
    expect(within(dialog).getByRole('alert')).toHaveTextContent(t('common.invalidAmount', { example: '1234,56' }))
    fireEvent.submit(limitField(dialog).closest('form') as HTMLFormElement)
    expect(onSave).not.toHaveBeenCalled()
  })

  it('keeps the limit and Save closed until the format loads, then fills it in that format', () => {
    display.locale = 'en-US'
    display.settled = false
    const { dialog, rerender } = renderSettings()

    expect(limitField(dialog)).toBeDisabled()
    expect(within(dialog).getByRole('button', { name: t('common.save') })).toBeDisabled()

    display.locale = 'pt-BR'
    display.settled = true
    rerender(
      <CreditCardSettingsDialog
        open
        onClose={vi.fn()}
        account={card}
        linkedCards={[]}
        linkedCardsLoading={false}
        linkedCardsError={false}
        onRetryLinkedCards={vi.fn()}
        onSave={vi.fn()}
        loading={false}
      />,
    )

    expect(limitField(screen.getByRole('dialog'))).toBeEnabled()
    expect(limitField(screen.getByRole('dialog'))).toHaveValue('5000,5')
  })

  it('keeps the number of an edited limit when the format loads again', () => {
    // A failed format load falls back to en-US; a later refetch lands de-DE.
    display.locale = 'en-US'
    const { dialog, rerender } = renderSettings()
    fireEvent.change(limitField(dialog), { target: { value: '1,000' } })
    const onSave = vi.fn()
    const again = (onSave = vi.fn()) => (
      <CreditCardSettingsDialog
        open
        onClose={vi.fn()}
        account={card}
        linkedCards={[]}
        linkedCardsLoading={false}
        linkedCardsError={false}
        onRetryLinkedCards={vi.fn()}
        onSave={onSave}
        loading={false}
      />
    )

    display.settled = false
    rerender(again(onSave))
    display.settled = true
    display.locale = 'de-DE'
    rerender(again(onSave))

    expect(limitField(screen.getByRole('dialog'))).toHaveValue('1000')
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: t('common.save') }))
    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({ credit_limit: 1000 }), [])
  })

  it.each([
    ['1 2', 'en-US'],
    ['1 2', 'de-DE'],
    ['1\u00a02', 'de-DE'],
  ])('keeps a limit of %s typed under fr-FR refused once %s loads, until it is edited', (typed, to) => {
    display.locale = 'fr-FR'
    const onSave = vi.fn()
    const again = () => (
      <CreditCardSettingsDialog
        open
        onClose={vi.fn()}
        account={card}
        linkedCards={[]}
        linkedCardsLoading={false}
        linkedCardsError={false}
        onRetryLinkedCards={vi.fn()}
        onSave={onSave}
        loading={false}
      />
    )
    const { rerender } = renderWithProviders(again())
    fireEvent.change(limitField(screen.getByRole('dialog')), { target: { value: typed } })

    display.locale = to
    rerender(again())

    const after = screen.getByRole('dialog')
    expect(limitField(after)).toHaveAttribute('aria-invalid', 'true')
    expect(within(after).getByRole('button', { name: t('common.save') })).toBeDisabled()
    fireEvent.submit(limitField(after).closest('form') as HTMLFormElement)
    expect(onSave).not.toHaveBeenCalled()

    fireEvent.change(limitField(after), { target: { value: '12' } })
    fireEvent.click(within(after).getByRole('button', { name: t('common.save') }))
    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({ credit_limit: 12 }), [])
  })

  it('keeps a limit that did not read refused when the format loads again', () => {
    display.locale = 'en-US'
    const { dialog, rerender } = renderSettings()
    fireEvent.change(limitField(dialog), { target: { value: '1.234' } })

    display.locale = 'de-DE'
    rerender(
      <CreditCardSettingsDialog
        open
        onClose={vi.fn()}
        account={card}
        linkedCards={[]}
        linkedCardsLoading={false}
        linkedCardsError={false}
        onRetryLinkedCards={vi.fn()}
        onSave={vi.fn()}
        loading={false}
      />,
    )

    const after = screen.getByRole('dialog')
    expect(limitField(after)).toHaveValue('1,234')
    expect(limitField(after)).toHaveAttribute('aria-invalid', 'true')
    expect(within(after).getByRole('button', { name: t('common.save') })).toBeDisabled()
  })

  it('keeps the days typed while the format loads', () => {
    display.settled = false
    const { dialog, rerender } = renderSettings()
    const closeDay = within(dialog).getByDisplayValue('3')
    fireEvent.change(closeDay, { target: { value: '5' } })

    display.settled = true
    rerender(
      <CreditCardSettingsDialog
        open
        onClose={vi.fn()}
        account={card}
        linkedCards={[]}
        linkedCardsLoading={false}
        linkedCardsError={false}
        onRetryLinkedCards={vi.fn()}
        onSave={vi.fn()}
        loading={false}
      />,
    )

    expect(within(screen.getByRole('dialog')).getByDisplayValue('5')).toBeInTheDocument()
    expect(limitField(screen.getByRole('dialog'))).toHaveValue('5000,5')
  })
})
