import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, screen } from '@testing-library/react'
import { TransferDialog } from './transfer-dialog'
import { renderWithProviders, t } from '@/test/utils'
import type { Account } from '@/types'

const display = vi.hoisted(() => ({ locale: 'en-US', settled: true }))

vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => display.locale,
  useDisplayLocaleSettled: () => display.settled,
  useDateLocale: () => display.locale,
}))

vi.mock('@/contexts/auth-context', () => ({ useAuth: () => ({ user: null }) }))

const accounts = [
  { id: 'a', name: 'Source', type: 'checking', currency: 'BRL' },
  { id: 'b', name: 'Same currency', type: 'checking', currency: 'BRL' },
  { id: 'c', name: 'Other currency', type: 'checking', currency: 'USD' },
] as Account[]

function renderDialog() {
  const onSave = vi.fn()
  const view = renderWithProviders(
    <TransferDialog open accounts={accounts} onClose={vi.fn()} onSave={onSave} loading={false} defaultFromAccountId="a" />,
  )
  return { ...view, onSave }
}

function fillTransfer(to: string, amount: string) {
  fireEvent.change(screen.getByLabelText(t('transactions.transferToAccount')), { target: { value: to } })
  fireEvent.change(screen.getByLabelText(/^Amount\s*\(BRL\)$/), { target: { value: amount } })
  fireEvent.change(screen.getByLabelText(t('transactions.transferDescription')), { target: { value: 'Savings' } })
}

const amountField = () => screen.getByLabelText(/^Amount\s*\(BRL\)$/)
const destinationField = () => screen.getByLabelText(t('transactions.convertedAmount', { currency: 'USD' }))
const saveButton = () => screen.getByRole('button', { name: t('common.save') })

describe('transfer dialog amounts', () => {
  beforeEach(() => {
    display.locale = 'pt-BR'
    display.settled = true
  })

  it('keeps the amounts and Save closed until the number format settles', () => {
    display.settled = false
    display.locale = 'en-US'
    const { onSave, rerender } = renderDialog()
    fireEvent.change(screen.getByLabelText(t('transactions.transferToAccount')), { target: { value: 'c' } })

    expect(amountField()).toBeDisabled()
    expect(destinationField()).toBeDisabled()
    expect(saveButton()).toBeDisabled()
    fireEvent.submit(saveButton().closest('form')!)
    expect(onSave).not.toHaveBeenCalled()

    display.settled = true
    display.locale = 'de-DE'
    rerender(
      <TransferDialog open accounts={accounts} onClose={vi.fn()} onSave={onSave} loading={false} defaultFromAccountId="a" />,
    )
    fireEvent.change(amountField(), { target: { value: '1.000' } })
    fireEvent.change(screen.getByLabelText(t('transactions.transferDescription')), { target: { value: 'Savings' } })
    fireEvent.click(saveButton())

    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({ amount: 1000 }))
  })

  it.each([
    ['10,25', 10.25],
    ['1.234,50', 1234.5],
  ])('reads the amount %s in the display format', (typed, expected) => {
    const { onSave } = renderDialog()
    fillTransfer('b', typed)

    fireEvent.click(saveButton())

    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({ amount: expected, destination_amount: undefined }))
  })

  it('reads the converted amount in the display format', () => {
    const { onSave } = renderDialog()
    fillTransfer('c', '1.000,00')
    fireEvent.change(destinationField(), { target: { value: '182,35' } })

    fireEvent.click(saveButton())

    expect(onSave).toHaveBeenCalledWith(expect.objectContaining({ amount: 1000, destination_amount: 182.35 }))
  })

  it('shows the amount placeholder in the display format', () => {
    renderDialog()
    expect(amountField()).toHaveAttribute('placeholder', '0,00')
  })

  it.each(['12abc', '10,255'])('refuses an unreadable amount %s with a message', (typed) => {
    const { onSave } = renderDialog()
    fillTransfer('b', typed)

    expect(amountField()).toHaveAttribute('aria-invalid', 'true')
    expect(screen.getByRole('alert')).toHaveTextContent(t('common.invalidAmount', { example: '1234,56' }))
    expect(saveButton()).toBeDisabled()
    fireEvent.submit(saveButton().closest('form')!)
    expect(onSave).not.toHaveBeenCalled()
  })

  it.each(['0', '-5'])('refuses an amount of %s that is not above zero', (typed) => {
    const { onSave } = renderDialog()
    fillTransfer('b', typed)

    expect(screen.getByRole('alert')).toHaveTextContent(t('transactions.amountErrors.notPositive'))
    expect(saveButton()).toBeDisabled()
    expect(onSave).not.toHaveBeenCalled()
  })

  it('refuses an unreadable converted amount instead of dropping it', () => {
    const { onSave } = renderDialog()
    fillTransfer('c', '100')
    fireEvent.change(destinationField(), { target: { value: '18x' } })

    expect(destinationField()).toHaveAttribute('aria-invalid', 'true')
    expect(saveButton()).toBeDisabled()
    fireEvent.submit(saveButton().closest('form')!)
    expect(onSave).not.toHaveBeenCalled()
  })
})
