import { useState } from 'react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, within } from '@testing-library/react'

import { InvoiceInstallmentsEditor } from '@/components/invoice-installments-editor'
import { splitEvenly } from '@/lib/installment-utils'
import { renderWithProviders, t } from '@/test/utils'
import type { InstallmentInput } from '@/types'

const display = vi.hoisted(() => ({ locale: 'en-US' }))

vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => display.locale,
  useDateLocale: () => display.locale,
  useDisplayLocaleSettled: () => true,
  useDisplayLocaleFailed: () => false,
}))

function Harness({ total = 3000, initial = null }: { total?: number; initial?: InstallmentInput[] | null }) {
  const [value, setValue] = useState<InstallmentInput[] | null>(initial)
  return (
    <InvoiceInstallmentsEditor
      value={value}
      onChange={setValue}
      total={total}
      currency="USD"
      firstDueDate="2026-10-01"
      minDate="2026-09-01"
    />
  )
}

describe('InvoiceInstallmentsEditor', () => {
  beforeEach(() => {
    display.locale = 'en-US'
  })

  it('seeds and checks the amounts in the reader\'s notation', async () => {
    display.locale = 'pt-BR'
    const { user } = renderWithProviders(<Harness />)
    await user.click(screen.getByRole('switch'))
    expect(screen.getByTestId('installment-amount-0')).toHaveValue('1500,00')
    expect(screen.getByTestId('installments-check')).toHaveTextContent(/3\.000,00/)
    await user.clear(screen.getByTestId('installment-amount-1'))
    await user.type(screen.getByTestId('installment-amount-1'), '1.499,99')
    // Read as 1499.99, not as nothing: one cent short.
    expect(screen.getByTestId('installments-check')).toHaveTextContent(/2\.999,99/)
  })

  it('says beside the row when an amount cannot be read', async () => {
    const { user } = renderWithProviders(<Harness />)
    await user.click(screen.getByRole('switch'))
    await user.clear(screen.getByTestId('installment-amount-1'))
    await user.type(screen.getByTestId('installment-amount-1'), '15abc')
    expect(screen.getByTestId('installment-amount-1')).toHaveAttribute('aria-invalid', 'true')
    expect(screen.getByRole('alert')).toHaveTextContent(t('common.invalidAmount', { example: '1234.56' }))
  })

  it('says in the row when its date is missing', async () => {
    const { user } = renderWithProviders(<Harness />)
    await user.click(screen.getByRole('switch'))
    await user.clear(screen.getByTestId('installment-due-1'))
    const row = screen.getAllByTestId('installment-row')[1]
    const error = within(row).getByRole('alert')
    expect(error).toHaveTextContent(t('invoices.errors.installment_due_required'))
    expect(screen.getByTestId('installment-due-1')).toHaveAttribute('aria-invalid', 'true')
    expect(screen.getByTestId('installment-due-1')).toHaveAttribute('aria-describedby', error.id)
    expect(screen.getAllByRole('alert')).toHaveLength(1)
  })

  it('says in each row worth nothing that it needs an amount', async () => {
    // 0.10 in 12: eleven rows of 0.00 and the last one takes it all.
    const { user } = renderWithProviders(<Harness total={0.1} initial={splitEvenly(0.1, 12, '2026-10-01')} />)
    const rows = screen.getAllByTestId('installment-row')
    expect(rows).toHaveLength(12)
    for (const row of rows.slice(0, 11)) {
      expect(within(row).getByRole('alert')).toHaveTextContent(t('invoices.errors.installment_amount_not_positive'))
    }
    expect(within(rows[11]).queryByRole('alert')).not.toBeInTheDocument()
    expect(screen.getByTestId('installment-amount-0')).toHaveAttribute('aria-invalid', 'true')
    await user.clear(screen.getByTestId('installment-amount-0'))
    await user.type(screen.getByTestId('installment-amount-0'), '0.01')
    expect(within(rows[0]).queryByRole('alert')).not.toBeInTheDocument()
  })

  it('is one switch, off, until asked', () => {
    renderWithProviders(<Harness />)
    expect(screen.getByRole('switch')).toBeInTheDocument()
    expect(screen.queryByTestId('installment-row')).not.toBeInTheDocument()
  })

  it('seeds two equal installments a month apart when switched on', async () => {
    const { user } = renderWithProviders(<Harness />)
    await user.click(screen.getByRole('switch'))
    const rows = screen.getAllByTestId('installment-row')
    expect(rows).toHaveLength(2)
    expect(screen.getByTestId('installment-due-0')).toHaveValue('2026-10-01')
    expect(screen.getByTestId('installment-due-1')).toHaveValue('2026-11-01')
    expect(screen.getByTestId('installment-amount-0')).toHaveValue('1500.00')
    expect(screen.getByTestId('installments-check')).toHaveTextContent(t('invoices.installments.addsUp', { total: '$3,000.00' }))
  })

  it('shows the mismatch, to the cent, as the amounts are edited', async () => {
    const { user } = renderWithProviders(<Harness />)
    await user.click(screen.getByRole('switch'))
    await user.clear(screen.getByTestId('installment-amount-1'))
    await user.type(screen.getByTestId('installment-amount-1'), '1499.99')
    expect(screen.getByTestId('installments-check')).toHaveTextContent(
      t('invoices.installments.mismatch', { scheduled: '$2,999.99', total: '$3,000.00' }),
    )
  })

  it('adds a row a month after the last one and never drops below two', async () => {
    const { user } = renderWithProviders(<Harness />)
    await user.click(screen.getByRole('switch'))
    await user.click(screen.getByTestId('installments-add'))
    expect(screen.getAllByTestId('installment-row')).toHaveLength(3)
    expect(screen.getByTestId('installment-due-2')).toHaveValue('2026-12-01')
    await user.click(screen.getByTestId('installment-remove-2'))
    expect(screen.getAllByTestId('installment-row')).toHaveLength(2)
    expect(screen.getByTestId('installment-remove-0')).toBeDisabled()
  })

  it('switching off clears the schedule', async () => {
    const { user } = renderWithProviders(<Harness initial={[{ due_date: '2026-10-01', amount: '1500.00' }, { due_date: '2026-11-01', amount: '1500.00' }]} />)
    expect(screen.getAllByTestId('installment-row')).toHaveLength(2)
    await user.click(screen.getByRole('switch'))
    expect(screen.queryByTestId('installment-row')).not.toBeInTheDocument()
  })
})
