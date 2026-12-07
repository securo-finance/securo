import { describe, expect, it } from 'vitest'

import { getAssetProfit } from '@/lib/asset-profit'

const baseAsset = {
  average_price: null,
  gain_loss: null,
  purchase_price: null,
  realized_gain: null,
  is_sold: false,
  sell_price: null,
  total_invested: null,
  value_count: 0,
}

describe('getAssetProfit', () => {
  it('uses the purchase price for a manually valued asset', () => {
    expect(getAssetProfit({
      ...baseAsset,
      gain_loss: 446.45,
      purchase_price: 3679,
      value_count: 1,
    })).toEqual({
      amount: 446.45,
      percentage: (446.45 / 3679) * 100,
    })
  })

  it('uses the ledger cost basis for a held market asset', () => {
    expect(getAssetProfit({
      ...baseAsset,
      gain_loss: -50,
      purchase_price: 950,
      total_invested: 1000,
      value_count: 1,
    })).toEqual({ amount: -50, percentage: -5 })
  })

  it('adds realized and unrealized gains against the full cost of a partially sold holding', () => {
    expect(getAssetProfit({
      ...baseAsset,
      gain_loss: 100,
      purchase_price: 2000,
      realized_gain: 100,
      sold_cost: 2000,
      total_invested: 2000,
      value_count: 1,
    })).toEqual({ amount: 200, percentage: 5 })
  })

  it('keeps a quote-derived ledger gain without valuation history', () => {
    expect(getAssetProfit({
      ...baseAsset,
      average_price: 100,
      gain_loss: 300,
      purchase_price: 600,
      realized_gain: 80,
      sold_cost: 400,
      total_invested: 600,
    })).toEqual({ amount: 380, percentage: 38 })
  })

  it('hides fallback zero profit until a manual valuation exists', () => {
    expect(getAssetProfit({
      ...baseAsset,
      gain_loss: 0,
      purchase_price: 1000,
    })).toBeNull()
  })

  it('shows the cumulative realized gain for a sold ledger asset', () => {
    expect(getAssetProfit({
      ...baseAsset,
      realized_gain: 249.48,
      is_sold: true,
    })).toEqual({ amount: 249.48, percentage: null })
  })

  it('derives profit for a manually sold asset', () => {
    expect(getAssetProfit({
      ...baseAsset,
      purchase_price: 1000,
      is_sold: true,
      sell_price: 1250,
    })).toEqual({ amount: 250, percentage: 25 })
  })

  it('uses the sold cost for a sold ledger asset without a held cost basis', () => {
    expect(getAssetProfit({
      ...baseAsset,
      realized_gain: 250,
      is_sold: true,
      sold_cost: 1000,
    })).toEqual({ amount: 250, percentage: 25 })
  })
})
