import { describe, expect, it, vi } from 'vitest'
import { screen } from '@testing-library/react'

import { HolidayCalendarPicker } from '@/components/holiday-calendar-picker'
import { renderWithProviders, t } from '@/test/utils'

vi.mock('@/lib/api', () => ({ financialMonths: { holidayCalendars: () => Promise.resolve([]) } }))

describe('HolidayCalendarPicker', () => {
  it('says that Brazilian calendars also skip the days banks do not clear', () => {
    renderWithProviders(<HolidayCalendarPicker value="BR" onChange={() => {}} idPrefix="rule" />)
    expect(screen.getByText(t('recurring.holidayCalendarBRHelp'))).toBeInTheDocument()
  })

  it('says nothing about it for another country', () => {
    renderWithProviders(<HolidayCalendarPicker value="FI" onChange={() => {}} idPrefix="rule" />)
    expect(screen.queryByText(t('recurring.holidayCalendarBRHelp'))).not.toBeInTheDocument()
  })
})
