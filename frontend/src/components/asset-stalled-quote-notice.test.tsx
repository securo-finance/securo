import { describe, expect, it } from 'vitest'
import { screen } from '@testing-library/react'

import { StalledQuoteNotice } from '@/components/asset-stalled-quote-notice'
import { renderWithProviders, t } from '@/test/utils'
import type { Asset } from '@/types'

const stalled = { price: 62.04, since: '2026-07-06', value_date: '2026-12-24' }

function renderNotice(stalled_quote: Asset['stalled_quote'], mask = (value: string) => value) {
  return renderWithProviders(
    <StalledQuoteNotice
      asset={{ id: 'asset-1', currency: 'BRL', ticker: 'XPIN11.SA', stalled_quote } as Asset}
      locale="en-US"
      dateLocale="en-US"
      mask={mask}
    />,
  )
}

describe('StalledQuoteNotice', () => {
  it('says since when the quote stopped and which day the value is from', () => {
    renderNotice(stalled)
    expect(screen.getByText(t('assets.stalledQuote.title', { date: 'Dec 24, 2026' }))).toBeInTheDocument()
    expect(
      screen.getByText(
        t('assets.stalledQuote.body', { ticker: 'XPIN11.SA', price: 'R$62.04', since: 'Jul 6, 2026' }),
      ),
    ).toBeInTheDocument()
  })

  it('hides the quote in privacy mode', () => {
    renderNotice(stalled, () => '••••')
    expect(screen.getByTestId('stalled-quote')).not.toHaveTextContent('62.04')
    expect(screen.getByTestId('stalled-quote')).toHaveTextContent('••••')
  })

  it.each([null, undefined])('shows nothing while the market price is in use (%s)', (value) => {
    renderNotice(value)
    expect(screen.queryByTestId('stalled-quote')).not.toBeInTheDocument()
  })
})
