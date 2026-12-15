import { describe, expect, it, vi } from 'vitest'
import { screen, waitFor, within } from '@testing-library/react'
import { Calendar } from '@/components/ui/calendar'
import { MonthPicker } from '@/components/ui/monthpicker'
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover'
import { renderWithProviders } from '@/test/utils'

describe('picker initial focus', () => {
  it.each(['calendar', 'month', 'month with disabled previous'] as const)(
    '%s closes on the first Escape without opening a focus hint',
    async (kind) => {
      const onSelect = vi.fn()
      const selected = new Date(2026, 5, 1)
      const { user } = renderWithProviders(
        <Popover>
          <PopoverTrigger>Choose date</PopoverTrigger>
          <PopoverContent>
            {kind === 'calendar' ? (
              <Calendar selected={selected} onSelect={onSelect} />
            ) : (
              <MonthPicker
                selectedMonth={selected}
                minDate={kind === 'month with disabled previous' ? selected : undefined}
                onMonthSelect={onSelect}
              />
            )}
          </PopoverContent>
        </Popover>,
      )
      const trigger = screen.getByRole('button', { name: 'Choose date' })
      await user.click(trigger)
      const popup = await screen.findByRole('dialog')
      const navigation = within(popup).getByRole('button', {
        name: kind === 'month with disabled previous' ? 'Next' : 'Previous',
      })
      await waitFor(() => expect(navigation).toHaveFocus())
      expect(screen.queryByRole('tooltip')).not.toBeInTheDocument()

      await user.keyboard('{Escape}')

      await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
      expect(trigger).toHaveFocus()
      expect(onSelect).not.toHaveBeenCalled()

      // Suppressing a focus hint must leave the pointer explanation available.
      await user.click(trigger)
      const reopened = await screen.findByRole('dialog')
      await user.hover(within(reopened).getByRole('button', { name: 'Next' }))
      expect(await screen.findByRole('tooltip')).toHaveTextContent('Next')
    },
  )
})
