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
  | 'payout_total'
>

/**
 * A holding's profit and the cost it is measured against, in the holding's
 * currency: realized plus unrealized gain, plus what it paid out (before tax),
 * over what was paid for the units held and sold. null when there is no gain to show; `cost` is null when
 * nothing says what was paid.
 */
export function getAssetProfitAndCost(
  asset: ProfitAsset,
): { amount: number; cost: number | null } | null {
  const payouts = asset.payout_total ?? 0
  if (asset.is_sold) {
    const amount = asset.realized_gain ?? (
      asset.sell_price != null && asset.purchase_price != null
        ? asset.sell_price - asset.purchase_price
        : null
    )
    if (amount == null) return null
    return { amount: amount + payouts, cost: asset.sold_cost ?? asset.purchase_price ?? null }
  }

  const gainIsAvailable =
    asset.value_count > 0 ||
    asset.average_price != null ||
    asset.total_invested != null
  const unrealized = gainIsAvailable ? asset.gain_loss : null
  if (unrealized == null && asset.realized_gain == null) return null

  const amount = (unrealized ?? 0) + (asset.realized_gain ?? 0) + payouts
  const heldCost = asset.total_invested ?? asset.purchase_price
  const cost = heldCost != null
    ? heldCost + (asset.sold_cost ?? 0)
    : asset.sold_cost
  return { amount, cost: cost ?? null }
}

/** A holding's profit, and that profit as a percentage of its cost (return on cost). */
export function getAssetProfit(asset: ProfitAsset) {
  const profit = getAssetProfitAndCost(asset)
  if (profit == null) return null
  return {
    amount: profit.amount,
    percentage: profit.cost ? (profit.amount / profit.cost) * 100 : null,
  }
}

/**
 * Return on cost of a set of holdings, one figure per currency and never
 * converted: each currency's profit over its cost, as a percentage. Holdings
 * with no gain or no known cost are left out. Currencies in code order.
 */
export function getReturnOnCostByCurrency(
  holdings: (ProfitAsset & Pick<Asset, 'currency'>)[],
): { currency: string; percentage: number }[] {
  const sums = new Map<string, { amount: number; cost: number }>()
  for (const holding of holdings) {
    const profit = getAssetProfitAndCost(holding)
    if (!profit?.cost) continue
    const sum = sums.get(holding.currency) ?? { amount: 0, cost: 0 }
    sum.amount += profit.amount
    sum.cost += profit.cost
    sums.set(holding.currency, sum)
  }
  return [...sums.entries()]
    .filter(([, sum]) => sum.cost !== 0)
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([currency, sum]) => ({ currency, percentage: (sum.amount / sum.cost) * 100 }))
}
