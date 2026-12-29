import { describe, expect, it } from 'vitest'

import { getAssetDisplayName, getAssetLabel, hasOpaqueTicker } from '@/lib/asset-label'

const base = { name: 'Some Name', ticker: null, type: 'stock', isin: null }

describe('getAssetLabel', () => {
  it('keeps the ticker first for stocks, ETFs and crypto', () => {
    expect(getAssetLabel({ ...base, name: 'Apple Inc.', ticker: 'AAPL' })).toEqual({
      primary: 'AAPL',
      secondary: 'Apple Inc.',
    })
    expect(getAssetLabel({ ...base, type: 'etf', name: 'Vanguard FTSE All-World', ticker: 'VWCE.DE' }).primary).toBe('VWCE.DE')
    expect(getAssetLabel({ ...base, type: 'crypto', name: 'Bitcoin', ticker: 'BTC-USD' }).primary).toBe('BTC-USD')
  })

  it('leads with the name for a Yahoo Morningstar id', () => {
    expect(
      getAssetLabel({ ...base, name: 'Amundi MSCI World', ticker: '0P0001XF40.F' }),
    ).toEqual({ primary: 'Amundi MSCI World', secondary: '0P0001XF40.F' })
  })

  it('leads with the name for any fund and prefers the ISIN underneath', () => {
    expect(
      getAssetLabel({ ...base, type: 'fund', name: 'Vanguard 500 Index', ticker: 'VFIAX' }),
    ).toEqual({ primary: 'Vanguard 500 Index', secondary: 'VFIAX' })
    expect(
      getAssetLabel({ ...base, type: 'fund', name: 'Vanguard 500 Index', ticker: 'VFIAX', isin: 'US9229087286' }).secondary,
    ).toBe('US9229087286')
  })

  it('keeps the Tesouro Direto label for TD:* bonds', () => {
    expect(
      getAssetLabel({ ...base, type: 'bond', name: 'Tesouro IPCA+ 2035', ticker: 'TD:IPCA2035' }),
    ).toEqual({ primary: 'Tesouro IPCA+ 2035', secondary: 'Tesouro Direto' })
  })

  it('shows the name alone, for the type label to follow, when there is no ticker', () => {
    expect(getAssetLabel({ ...base, type: 'real_estate', name: 'Flat' })).toEqual({
      primary: 'Flat',
      secondary: null,
    })
  })

  it('uses the user display name while keeping the provider name underneath a ticker', () => {
    expect(getAssetDisplayName({
      ...base,
      name: 'CDB - BANCO BTG PACTUAL S.A.',
      display_name: 'Reserve until 2028',
    })).toBe('Reserve until 2028')
    expect(getAssetLabel({
      ...base,
      name: 'Apple Inc.',
      display_name: 'Long-term tech',
      ticker: 'AAPL',
    })).toEqual({ primary: 'AAPL', secondary: 'Long-term tech' })
  })

  it('falls back to the ticker when a Tesouro Direto bond has a blank name', () => {
    expect(getAssetLabel({ ...base, type: 'bond', name: '  ', ticker: 'TD:IPCA2035' })).toEqual({
      primary: 'TD:IPCA2035',
      secondary: 'Tesouro Direto',
    })
  })

  it('falls back to the ticker when a fund has a blank name', () => {
    expect(getAssetLabel({ ...base, type: 'fund', name: ' ', ticker: 'VFIAX' }).primary).toBe('VFIAX')
  })
})

describe('hasOpaqueTicker', () => {
  it('matches Morningstar ids and TD:* symbols only', () => {
    expect(hasOpaqueTicker('0P0000XR9M.F')).toBe(true)
    expect(hasOpaqueTicker('0P0001AN9H')).toBe(true)
    expect(hasOpaqueTicker('TD:SELIC2029')).toBe(true)
    expect(hasOpaqueTicker('AAPL')).toBe(false)
    expect(hasOpaqueTicker('0700.HK')).toBe(false)
  })
})
