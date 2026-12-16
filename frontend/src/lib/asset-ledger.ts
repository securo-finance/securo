import { LOAN_COLLATERAL_TYPES } from '@/lib/property-equity'
import type { Asset } from '@/types'

/** A holding whose trades and prices the user records (ADR 0095). */
export function isHandTracked(
  holding: Pick<Asset, 'valuation_method' | 'connection_id' | 'source'>,
): boolean {
  return holding.valuation_method === 'manual' && !holding.connection_id && holding.source === 'manual'
}

/** Its first trade: the purchase it was added with has no unit count yet. */
export function needsOpeningQuantity(
  holding: Pick<Asset, 'valuation_method' | 'connection_id' | 'source' | 'transaction_count' | 'purchase_price'>,
): boolean {
  return isHandTracked(holding) && !holding.transaction_count && holding.purchase_price != null
}

/** Whether the screens offer a trade on a hand-kept holding: a property or a
 * vehicle only once it has one, and a sold one only if its ledger says so. */
export function offersHandTrades(
  holding: Pick<Asset, 'valuation_method' | 'connection_id' | 'source' | 'transaction_count' | 'type' | 'is_sold'>,
): boolean {
  if (!isHandTracked(holding)) return false
  return holding.transaction_count > 0 || (!holding.is_sold && !LOAN_COLLATERAL_TYPES.includes(holding.type))
}
