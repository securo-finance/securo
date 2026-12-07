import { fireEvent, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import { FinancialMonthSettings } from '@/components/financial-month-settings'
import { DEFAULT_FORM, formFromWorkspace, payloadFromForm } from '@/lib/financial-month-form'
import { renderWithProviders } from '@/test/utils'

describe('financial month form', () => {
  it('maps a workspace with no rule to the calendar month and back to all null', () => {
    expect(formFromWorkspace({ financial_month_mode: null })).toEqual(DEFAULT_FORM)
    expect(payloadFromForm(DEFAULT_FORM)).toEqual({
      financial_month_mode: null,
      financial_month_day: null,
      financial_month_shift_to_banking_day: null,
    })
  })

  it('sends the day and shift of a fixed day', () => {
    expect(payloadFromForm({ mode: 'fixed_day', day: 21, shiftToBankingDay: true })).toEqual({
      financial_month_mode: 'fixed_day',
      financial_month_day: 21,
      financial_month_shift_to_banking_day: true,
    })
  })
})

describe('FinancialMonthSettings', () => {
  it('shows no preview for the calendar month', () => {
    renderWithProviders(<FinancialMonthSettings value={DEFAULT_FORM} onChange={vi.fn()} today="2026-09-10" />)
    expect(screen.queryByText('Current and next two months')).toBeNull()
  })

  it('previews the current and next two spans for a fixed day', () => {
    renderWithProviders(
      <FinancialMonthSettings
        value={{ mode: 'fixed_day', day: 21, shiftToBankingDay: false }}
        onChange={vi.fn()}
        today="2026-09-10"
      />,
    )
    expect(screen.getByText('Current and next two months')).toBeTruthy()
    expect(screen.getAllByRole('listitem')).toHaveLength(3)
    expect(screen.getAllByRole('listitem')[0].textContent).toMatch(/21/)
  })

  it('clamps the day to 1-31', () => {
    const onChange = vi.fn()
    renderWithProviders(
      <FinancialMonthSettings
        value={{ mode: 'fixed_day', day: 5, shiftToBankingDay: false }}
        onChange={onChange}
        today="2026-09-10"
      />,
    )
    fireEvent.change(screen.getByLabelText('Starts on day'), { target: { value: '45' } })
    expect(onChange).toHaveBeenCalledWith({ mode: 'fixed_day', day: 31, shiftToBankingDay: false })
  })
})
