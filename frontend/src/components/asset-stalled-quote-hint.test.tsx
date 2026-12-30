import { describe, expect, it, vi } from 'vitest'
import { screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'

import { StalledQuoteHint } from '@/components/asset-stalled-quote-hint'
import { renderWithProviders, t } from '@/test/utils'
import type { Asset } from '@/types'

const stalled = { price: 62.04, since: '2026-07-06', value_date: '2026-12-24' }
const title = t('assets.stalledQuote.title', { date: 'Dec 24, 2026' })
const body = t('assets.stalledQuote.body', { ticker: 'XPIN11.SA', price: 'R$62.04', since: 'Jul 6, 2026' })

function renderHint(stalled_quote: Asset['stalled_quote'], mask = (value: string) => value) {
  const onRowClick = vi.fn()
  renderWithProviders(
    // Like the holdings' row: a click a control inside already used isn't its own.
    <div onClick={(e) => { if (!e.defaultPrevented) onRowClick() }}>
      <StalledQuoteHint
        asset={{ id: 'asset-1', currency: 'BRL', ticker: 'XPIN11.SA', stalled_quote } as Asset}
        locale="en-US"
        dateLocale="en-US"
        mask={mask}
      />
    </div>,
  )
  return { user: userEvent.setup(), onRowClick }
}

describe('StalledQuoteHint', () => {
  it('shows only an icon until someone asks', () => {
    renderHint(stalled)
    expect(screen.getByRole('button', { name: title })).toBeInTheDocument()
    expect(screen.queryByText(title)).not.toBeInTheDocument()
    expect(screen.queryByText(body)).not.toBeInTheDocument()
  })

  it('says on a tap since when the quote stopped and which day the value is from', async () => {
    const { user } = renderHint(stalled)
    await user.pointer([{ keys: '[TouchA]', target: screen.getByRole('button', { name: title }) }])
    const text = await screen.findByRole('dialog')
    expect(text).toHaveTextContent(title)
    expect(text).toHaveTextContent(body)
  })

  it('leaves the row alone when the icon or its text is clicked', async () => {
    const { user, onRowClick } = renderHint(stalled)
    await user.click(screen.getByRole('button', { name: title }))
    await user.click(await screen.findByText(body))
    expect(onRowClick).not.toHaveBeenCalled()
  })

  it('closes on a tap on the icon of another holding', async () => {
    const other = { ...stalled, value_date: '2026-12-23' }
    renderWithProviders(
      <>
        {[stalled, other].map((stalled_quote) => (
          <StalledQuoteHint
            key={stalled_quote.value_date}
            asset={{ id: stalled_quote.value_date, currency: 'BRL', ticker: 'XPIN11.SA', stalled_quote } as Asset}
            locale="en-US"
            dateLocale="en-US"
            mask={(value) => value}
          />
        ))}
      </>,
    )
    const user = userEvent.setup()
    const otherTitle = t('assets.stalledQuote.title', { date: 'Dec 23, 2026' })
    await user.pointer([{ keys: '[TouchA]', target: screen.getByRole('button', { name: title }) }])
    expect(await screen.findByRole('dialog')).toHaveTextContent(title)
    await user.pointer([{ keys: '[TouchA]', target: screen.getByRole('button', { name: otherTitle }) }])
    await waitFor(() => expect(screen.getAllByRole('dialog')).toHaveLength(1))
    expect(screen.getByRole('dialog')).toHaveTextContent(otherTitle)
  })

  it('hides the quote in privacy mode', async () => {
    const { user } = renderHint(stalled, () => '••••')
    await user.click(screen.getByRole('button', { name: title }))
    const text = await screen.findByRole('dialog')
    expect(text).not.toHaveTextContent('62.04')
    expect(text).toHaveTextContent('••••')
  })

  it.each([null, undefined])('shows nothing while the market price is in use (%s)', (value) => {
    renderHint(value)
    expect(screen.queryByRole('button')).not.toBeInTheDocument()
  })
})
