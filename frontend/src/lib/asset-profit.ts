import type { Asset } from '@/types'

type ProfitAsset = Pick<
  Asset,
  | 'gain_loss'
  | 'average_price'
  | 'purchase_price'
  | 'is_sold'
  | 'realized_gain'
  | 'sell_price'
  | 'sold_cost'
  | 'total_invested'
  | 'value_count'
>

export function getAssetProfit(asset: ProfitAsset) {
  if (asset.is_sold) {
    const amount = asset.realized_gain ?? (
      asset.sell_price != null && asset.purchase_price != null
        ? asset.sell_price - asset.purchase_price
        : null
    )
    if (amount == null) return null

    const cost = asset.sold_cost ?? asset.purchase_price
    return {
      amount,
      percentage: cost ? (amount / cost) * 100 : null,
    }
  }

  const gainIsAvailable =
    asset.value_count > 0 ||
    asset.average_price != null ||
    asset.total_invested != null
  const unrealized = gainIsAvailable ? asset.gain_loss : null
  if (unrealized == null && asset.realized_gain == null) return null

  const amount = (unrealized ?? 0) + (asset.realized_gain ?? 0)
  const heldCost = asset.total_invested ?? asset.purchase_price
  const cost = heldCost != null
    ? heldCost + (asset.sold_cost ?? 0)
    : asset.sold_cost

  return {
    amount,
    percentage: cost ? (amount / cost) * 100 : null,
  }
}
