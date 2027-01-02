import { describe, expect, it } from 'vitest'
import { fireEvent, screen } from '@testing-library/react'

import { MobileSummaryStrip } from '@/components/mobile-summary-strip'
import { renderWithProviders } from '@/test/utils'

const summary = { income: 100, expense: 40, net: 60, excluded: 0, currency: 'BRL' }
const shown = (value: string) => value

function strip(over: Partial<Parameters<typeof MobileSummaryStrip>[0]> = {}) {
  return renderWithProviders(
    <MobileSummaryStrip summary={summary} count={3} mask={shown} locale="en-US" {...over} />,
  )
}

const button = () => screen.getByRole('button', { name: /^Income/ })

describe('MobileSummaryStrip', () => {
  it('shows income, expenses and net, and reads them in full', () => {
    strip()
    expect(button()).toHaveAccessibleName('Income +R$100.00, Expenses \u2212R$40.00, Net +R$60.00')
    expect(button()).toHaveTextContent('Income+R$100.00Expenses\u2212R$40.00Net+R$60.00')
  })

  it.each([
    { name: 'nothing', income: 0, expense: 0, net: 0, shows: 'Income R$0.00, Expenses R$0.00, Net R$0.00' },
    { name: 'a month of refunds', income: 0, expense: -5, net: -2, shows: 'Income R$0.00, Expenses +R$5.00, Net \u2212R$2.00' },
  ])('signs the values by where the money went: $name', ({ income, expense, net, shows }) => {
    strip({ summary: { ...summary, income, expense, net } })
    expect(button()).toHaveAccessibleName(shows)
  })

  it.each([
    { excluded: 0, listed: false },
    { excluded: 25, listed: true },
  ])('shows the count on tap, and an excluded total of $excluded only above zero', async ({ excluded, listed }) => {
    const { user } = strip({ summary: { ...summary, excluded } })
    await user.click(button())
    expect(screen.getByText('3 transactions')).toBeInTheDocument()
    expect(screen.queryByText('Excluded') !== null).toBe(listed)
    expect(screen.queryByText('R$25.00') !== null).toBe(listed)
    // A screen reader hears it too: focus stays on the strip.
    expect(button()).toHaveAccessibleDescription(listed ? /^3 transactions\s*Excluded\s*R\$25\.00$/ : '3 transactions')
  })

  it('hides every value when masked', async () => {
    const { user } = strip({ summary: { ...summary, excluded: 25 }, mask: () => '•••••' })
    await user.click(button())
    expect(screen.getByText('Excluded')).toBeInTheDocument()
    expect(document.body).not.toHaveTextContent(/R\$|\d{2}\.\d{2}/)
    expect(button()).toHaveAccessibleName('Income •••••, Expenses •••••, Net •••••')
  })

  it('is not there without transactions', () => {
    const { container } = strip({ count: 0 })
    expect(container).toBeEmptyDOMElement()
  })

  it('closes the box when the page scrolls', async () => {
    const { user } = strip()
    await user.click(button())
    fireEvent.scroll(window)
    expect(screen.queryByText('3 transactions')).not.toBeInTheDocument()
  })

  // Which element a tap lands on is the browser's job; here, the layer it hits.
  it('takes a tap outside on a layer of its own, which closes the box', async () => {
    const { user } = strip()
    await user.click(button())
    await user.click(screen.getByTestId('summary-backdrop'))
    expect(screen.queryByText('3 transactions')).not.toBeInTheDocument()
    expect(screen.queryByTestId('summary-backdrop')).not.toBeInTheDocument()
  })
})
