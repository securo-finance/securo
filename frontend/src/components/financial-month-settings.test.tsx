import { fireEvent, screen } from '@testing-library/react'
import { useState } from 'react'
import { describe, expect, it, vi } from 'vitest'

import { FinancialMonthSettings } from '@/components/financial-month-settings'
import { DEFAULT_FORM, formFromWorkspace, payloadFromForm, type FinancialMonthForm } from '@/lib/financial-month-form'
import { renderWithProviders } from '@/test/utils'

const api = vi.hoisted(() => ({
  holidayCalendars: vi.fn(),
  window: vi.fn(),
}))
vi.mock('@/lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api')>()),
  financialMonths: { window: api.window, holidayCalendars: api.holidayCalendars },
}))

describe('financial month form', () => {
  it('maps a workspace with no rule to the calendar month and back to all null', () => {
    expect(formFromWorkspace({ financial_month_mode: null })).toEqual(DEFAULT_FORM)
    expect(payloadFromForm(DEFAULT_FORM)).toEqual({
      financial_month_mode: null,
      financial_month_day: null,
      financial_month_shift_to_banking_day: null,
      financial_month_holiday_calendar: null,
    })
  })

  it('sends the day and shift of a fixed day', () => {
    expect(payloadFromForm({ mode: 'fixed_day', day: 21, shiftToBankingDay: true, holidayCalendar: 'FI' })).toEqual({
      financial_month_mode: 'fixed_day',
      financial_month_day: 21,
      financial_month_shift_to_banking_day: true,
      financial_month_holiday_calendar: 'FI',
    })
  })

  it('sends a working day mode with its calendar and no day or shift', () => {
    expect(
      payloadFromForm({ mode: 'last_working_day', day: 21, shiftToBankingDay: true, holidayCalendar: 'BR-SP' }),
    ).toEqual({
      financial_month_mode: 'last_working_day',
      financial_month_day: null,
      financial_month_shift_to_banking_day: null,
      financial_month_holiday_calendar: 'BR-SP',
    })
  })

  it('drops the holiday calendar when nothing shifts, so no setting is left doing nothing', () => {
    expect(
      payloadFromForm({ mode: 'fixed_day', day: 21, shiftToBankingDay: false, holidayCalendar: 'FI' })
        .financial_month_holiday_calendar,
    ).toBeNull()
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
        value={{ mode: 'fixed_day', day: 21, shiftToBankingDay: false, holidayCalendar: null }}
        onChange={vi.fn()}
        today="2026-09-10"
      />,
    )
    expect(screen.getByText('Current and next two months')).toBeTruthy()
    expect(screen.getAllByRole('listitem')).toHaveLength(3)
    expect(screen.getAllByRole('listitem')[0].textContent).toMatch(/21/)
  })

  it('clamps the day to 1-31', () => {
    function Form() {
      const [value, setValue] = useState<FinancialMonthForm>({ mode: 'fixed_day', day: 5, shiftToBankingDay: false, holidayCalendar: null })
      return <FinancialMonthSettings value={value} onChange={setValue} today="2026-09-10" />
    }
    renderWithProviders(<Form />)
    const input = screen.getByLabelText<HTMLInputElement>('Starts on day')
    fireEvent.change(input, { target: { value: '45' } })
    fireEvent.blur(input)

    expect(input.value).toBe('31')
    expect(screen.getAllByRole('listitem')[0].textContent).toMatch(/31/)
  })

  it('lets the day be cleared while another is typed, and restores it if none is', () => {
    const onChange = vi.fn()
    renderWithProviders(
      <FinancialMonthSettings
        value={{ mode: 'fixed_day', day: 5, shiftToBankingDay: false, holidayCalendar: null }}
        onChange={onChange}
        today="2026-09-10"
      />,
    )
    const input = screen.getByLabelText<HTMLInputElement>('Starts on day')
    fireEvent.change(input, { target: { value: '' } })
    expect(input.value).toBe('')
    expect(onChange).not.toHaveBeenCalled()
    fireEvent.blur(input)
    expect(input.value).toBe('5')
  })

  it('offers the holiday calendars once a shift is on, and previews what the server answers', async () => {
    api.holidayCalendars.mockResolvedValue([{ country: 'FI', subdivisions: [] }])
    // The 25th shifted off Christmas: the spans come from the server, not the browser.
    api.window.mockResolvedValue({
      first_key: '2026-12',
      starts: ['2026-11-25', '2026-12-23', '2027-01-25', '2027-02-25', '2027-03-25'],
    })
    const onChange = vi.fn()
    renderWithProviders(
      <FinancialMonthSettings
        value={{ mode: 'fixed_day', day: 25, shiftToBankingDay: true, holidayCalendar: 'FI' }}
        onChange={onChange}
        today="2026-12-10"
      />,
    )
    expect(screen.getByLabelText('Holidays')).toBeTruthy()
    const items = await screen.findAllByRole('listitem')
    expect(items).toHaveLength(3)
    expect(items[0].textContent).toBe('Nov 25 – Dec 22')
    expect(api.window).toHaveBeenCalledWith(
      expect.objectContaining({ day: 25, shiftToBankingDay: true, holidayCalendar: 'FI' }),
      1900,
      2036,
    )
  })

  it('offers the holiday calendars for the last working day, which has no shift to switch on', () => {
    api.holidayCalendars.mockResolvedValue([])
    api.window.mockResolvedValue({ first_key: '2026-01', starts: ['2025-12-31', '2026-01-30'] })
    renderWithProviders(
      <FinancialMonthSettings
        value={{ mode: 'last_working_day', day: 1, shiftToBankingDay: false, holidayCalendar: null }}
        onChange={vi.fn()}
        today="2026-01-10"
      />,
    )
    expect(screen.getByLabelText('Holidays')).toBeTruthy()
  })

  it('hides the calendar picker while nothing shifts', () => {
    renderWithProviders(
      <FinancialMonthSettings
        value={{ mode: 'fixed_day', day: 21, shiftToBankingDay: false, holidayCalendar: null }}
        onChange={vi.fn()}
        today="2026-09-10"
      />,
    )
    expect(screen.queryByLabelText('Holidays')).toBeNull()
  })
})
