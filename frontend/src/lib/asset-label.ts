import type { Asset } from '@/types'

type LabelledAsset = Pick<Asset, 'name' | 'display_name' | 'ticker' | 'type' | 'isin'>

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

export function getAssetDisplayName(asset: Pick<Asset, 'name' | 'display_name'>): string {
  return asset.display_name || asset.name
}

// Stocks, ETFs and crypto keep the ticker first so a row stays easy to scan
// by symbol. Funds and opaque provider symbols lead with the name, with the
// ISIN (or the ticker) underneath.
export function getAssetLabel(asset: LabelledAsset): AssetLabel {
  const name = getAssetDisplayName(asset)
  const ticker = asset.ticker
  if (!ticker) return { primary: name, secondary: null }

  if (ticker.startsWith(TESOURO_PREFIX)) {
    return name.trim()
      ? { primary: name, secondary: 'Tesouro Direto' }
      : { primary: ticker, secondary: 'Tesouro Direto' }
  }
  if ((asset.type === 'fund' || hasOpaqueTicker(ticker)) && name.trim()) {
    return { primary: name, secondary: asset.isin || ticker }
  }
  return { primary: ticker, secondary: name }
}

/** Current holdings by name, then the archived and sold ones. */
export function sortHoldings<T extends Parameters<typeof getAssetLabel>[0] & { is_archived: boolean }>(holdings: T[]): T[] {
  return [...holdings].sort(
    (a, b) =>
      Number(a.is_archived) - Number(b.is_archived) ||
      getAssetLabel(a).primary.localeCompare(getAssetLabel(b).primary),
  )
}
