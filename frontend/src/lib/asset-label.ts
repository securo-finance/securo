import type { Asset } from '@/types'

type LabelledAsset = Pick<Asset, 'name' | 'ticker' | 'type' | 'isin'>

// Yahoo Finance prices European mutual funds by Morningstar Performance ID
// plus an exchange suffix (0P0001XF40.F). The code says nothing to the
// reader, so the fund's name leads instead (issue #2341).
const MORNINGSTAR_ID = /^0P[0-9A-Z]{8}(\.[A-Z]+)?$/i

// Tesouro Direto bonds carry an internal TD:* symbol.
const TESOURO_PREFIX = 'TD:'

export interface AssetLabel {
  primary: string
  // null when the row should fall back to its asset type label.
  secondary: string | null
}

export function hasOpaqueTicker(ticker: string): boolean {
  return ticker.startsWith(TESOURO_PREFIX) || MORNINGSTAR_ID.test(ticker)
}

// Stocks, ETFs and crypto keep the ticker first so a row stays easy to scan
// by symbol. Funds and opaque provider symbols lead with the name, with the
// ISIN (or the ticker) underneath.
export function getAssetLabel(asset: LabelledAsset): AssetLabel {
  const ticker = asset.ticker
  if (!ticker) return { primary: asset.name, secondary: null }

  if (ticker.startsWith(TESOURO_PREFIX)) {
    return asset.name.trim()
      ? { primary: asset.name, secondary: 'Tesouro Direto' }
      : { primary: ticker, secondary: 'Tesouro Direto' }
  }
  if ((asset.type === 'fund' || hasOpaqueTicker(ticker)) && asset.name.trim()) {
    return { primary: asset.name, secondary: asset.isin || ticker }
  }
  return { primary: ticker, secondary: asset.name }
}
