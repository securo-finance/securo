import { useState } from 'react'
import { describe, expect, it, vi } from 'vitest'
import { screen } from '@testing-library/react'

import { CurrencySelect } from '@/components/currency-select'
import { CURRENCIES } from '@/lib/currencies'
import { renderWithProviders, t } from '@/test/utils'

describe('CURRENCIES', () => {
  it('has no duplicate codes', () => {
    const codes = CURRENCIES.map((c) => c.code)
    expect(new Set(codes).size).toBe(codes.length)
  })

  it('gives every entry a flag and a symbol', () => {
    // A blank cell in the dropdown is how a half-added currency shows up.
    for (const { code, flag, symbol } of CURRENCIES) {
      expect(code, `${code} code`).toMatch(/^[A-Z]{3}$/)
      expect(flag, `${code} flag`).not.toBe('')
      expect(symbol, `${code} symbol`).not.toBe('')
    }
  })

  it('includes the two currencies the product treats as first class', () => {
    const codes = CURRENCIES.map((c) => c.code)
    expect(codes).toContain('USD')
    expect(codes).toContain('BRL')
  })

  it('formats every listed currency without throwing', () => {
    // Intl rejects a code it does not know, and this list feeds the setup
    // screen where a throw would block the whole first-run flow.
    for (const { code } of CURRENCIES) {
      expect(() =>
        new Intl.NumberFormat('en-US', {
          style: 'currency',
          currency: code,
        }).format(1),
      ).not.toThrow()
    }
  })
})

describe('CurrencySelect', () => {
  it.each(['ArrowDown', 'ArrowUp'])('opens and focuses search with %s', async (key) => {
    const { user } = renderWithProviders(<CurrencySelect value="USD" onChange={vi.fn()} />)
    screen.getByRole('combobox').focus()
    await user.keyboard(`{${key}}`)
    expect(screen.getByPlaceholderText(t('common.searchCurrency'))).toHaveFocus()
    expect(screen.getAllByRole('option')).toHaveLength(CURRENCIES.length)
  })

  it('preserves configured names and supports codes outside Intl currency syntax', async () => {
    const { user } = renderWithProviders(<CurrencySelect value="USDT" onChange={vi.fn()} options={[
      { code: 'USD', name: 'US Dollar' },
      { code: 'USDT', name: 'Tether' },
    ]} />)
    expect(screen.getByRole('combobox')).toHaveTextContent('USDT — Tether')
    await user.click(screen.getByRole('combobox'))
    expect(screen.getByRole('option', { name: 'USD — US Dollar' })).toBeInTheDocument()
    expect(screen.getByRole('option', { name: 'USDT — Tether' })).toBeInTheDocument()
  })

  it('retains a saved nonstandard code missing from the catalogue', async () => {
    const { user } = renderWithProviders(<CurrencySelect value="USDT" onChange={vi.fn()} options={[]} />)
    expect(screen.getByRole('combobox')).toHaveTextContent('USDT')
    await user.click(screen.getByRole('combobox'))
    expect(screen.getByRole('option', { name: 'USDT' })).toBeInTheDocument()
  })

  it('shows the current selection', () => {
    renderWithProviders(<CurrencySelect value="BRL" onChange={vi.fn()} />)

    expect(screen.getByRole('combobox')).toHaveTextContent('BRL')
  })

  it('lists every supported currency when opened', async () => {
    const { user } = renderWithProviders(
      <CurrencySelect value="USD" onChange={vi.fn()} />,
    )

    await user.click(screen.getByRole('combobox'))

    const options = await screen.findAllByRole('option')
    expect(options).toHaveLength(CURRENCIES.length)
  })

  it('reports the chosen code', async () => {
    const onChange = vi.fn()
    const { user } = renderWithProviders(
      <CurrencySelect value="USD" onChange={onChange} />,
    )

    await user.click(screen.getByRole('combobox'))
    await user.click(await screen.findByRole('option', { name: /BRL/ }))

    expect(onChange).toHaveBeenCalledWith('BRL')
  })

  it('shows the new currency once the parent commits it', async () => {
    // The callback firing is only half of it. A select that reports BRL and
    // keeps displaying USD looks broken to the user, and asserting on the
    // mock alone would not notice.
    function Controlled() {
      const [value, setValue] = useState('USD')
      return <CurrencySelect value={value} onChange={setValue} />
    }

    const { user } = renderWithProviders(<Controlled />)
    expect(screen.getByRole('combobox')).toHaveTextContent('USD')

    await user.click(screen.getByRole('combobox'))
    await user.click(await screen.findByRole('option', { name: /BRL/ }))

    expect(screen.getByRole('combobox')).toHaveTextContent('BRL')
  })

  it.each(['sd', 'ÓLAR', 'meric'])('filters by partial code or name (%s) without changing the value until selection', async (query) => {
    const onChange = vi.fn()
    const { user } = renderWithProviders(
      <CurrencySelect value="EUR" onChange={onChange} options={[
        { code: 'USD', name: 'Dólar americano' },
        { code: 'BRL', name: 'Real brasileiro' },
        { code: 'EUR', name: 'Euro' },
      ]} />,
    )
    const trigger = screen.getByRole('combobox')
    await user.click(trigger)
    const all = await screen.findAllByRole('option')
    expect(all.map((option) => option.textContent?.slice(0, 3))).toEqual(['BRL', 'EUR', 'USD'])

    await user.type(screen.getByPlaceholderText(t('common.searchCurrency')), query)
    const matches = screen.getAllByRole('option')
    expect(matches).toHaveLength(1)
    expect(matches[0]).toHaveTextContent('USD — Dólar americano')
    expect(trigger).toHaveTextContent('EUR')
    expect(onChange).not.toHaveBeenCalled()
    await user.keyboard('{Enter}')
    expect(onChange).toHaveBeenCalledWith('USD')
  })

  it('shows an empty result, restores the list when cleared and resets the query on close', async () => {
    const { user } = renderWithProviders(<CurrencySelect value="EUR" onChange={vi.fn()} />)
    const trigger = screen.getByRole('combobox')
    await user.click(trigger)
    const search = screen.getByPlaceholderText(t('common.searchCurrency'))
    await user.type(search, 'no such currency')
    expect(screen.getByText(t('common.noResults'))).toBeInTheDocument()
    expect(screen.queryAllByRole('option')).toHaveLength(0)
    await user.clear(search)
    expect(screen.getAllByRole('option')).toHaveLength(CURRENCIES.length)
    await user.type(search, 'sd')
    await user.keyboard('{Escape}')
    expect(trigger).toHaveFocus()
    await user.click(trigger)
    expect(screen.getByPlaceholderText(t('common.searchCurrency'))).toHaveValue('')
    expect(screen.getAllByRole('option')).toHaveLength(CURRENCIES.length)
  })

  it('shows only the code on a compact trigger and keeps the name as a hint', async () => {
    const { user } = renderWithProviders(<CurrencySelect value="BRL" onChange={vi.fn()} compact options={[
      { code: 'BRL', name: 'Real brasileiro', flag: '🇧🇷' },
      { code: 'USD', name: 'US Dollar' },
    ]} />)
    const trigger = screen.getByRole('combobox')
    expect(trigger).toHaveTextContent(/^BRL$/)
    expect(trigger).not.toHaveAttribute('title')
    await user.tab()
    expect(trigger).toHaveFocus()
    expect(await screen.findByRole('tooltip')).toHaveTextContent('BRL — Real brasileiro')
    await user.click(trigger)
    // The list still names each currency.
    expect(screen.getByRole('option', { name: 'BRL — Real brasileiro' })).toBeInTheDocument()
  })

  it('opens a list wide enough for the names, whatever the trigger width', async () => {
    // A narrow trigger (an amount's currency) used to give the list its own
    // 112 px, so names broke mid-word into rows of up to 132 px.
    const { user } = renderWithProviders(<CurrencySelect value="USD" onChange={vi.fn()} compact className="w-28" />)
    await user.click(screen.getByRole('combobox'))
    const panel = screen.getByRole('listbox').closest('[data-radix-popper-content-wrapper] > *') as HTMLElement
    expect(panel.className).toContain('min-w-[min(16rem,calc(100vw-2rem))]')
    const name = screen.getByRole('option', { name: /^USD/ }).querySelector('span.flex-1') as HTMLElement
    expect(name.className).toContain('break-words')
    expect(name.className).not.toContain('overflow-wrap:anywhere')
  })

  it('takes an id so a label can point at it', () => {
    renderWithProviders(
      <>
        <label htmlFor="currency">Currency</label>
        <CurrencySelect id="currency" value="USD" onChange={vi.fn()} />
      </>,
    )

    expect(screen.getByLabelText('Currency')).toBeInTheDocument()
  })

  it('does not open while disabled', async () => {
    const { user } = renderWithProviders(
      <CurrencySelect value="USD" onChange={vi.fn()} disabled />,
    )

    const trigger = screen.getByRole('combobox')
    expect(trigger).toBeDisabled()
    await user.click(trigger)
    expect(screen.queryByPlaceholderText(t('common.searchCurrency'))).not.toBeInTheDocument()
  })
})
