import type { Asset } from '@/types'
import { getAssetLabel } from '@/lib/asset-label'
import { getAssetProfit } from '@/lib/asset-profit'
import { getAssetValuePrimary, getPortfolioShare } from '@/lib/asset-portfolio-share'

/** The columns of the holdings tables, except the actions. */
export type HoldingSortKey =
  | 'asset'
  | 'quantity'
  | 'avgPrice'
  | 'currentPrice'
  | 'return'
  | 'balance'
  | 'portfolioPct'
  | 'dates'
  | 'avgBuy'
  | 'avgSell'
  | 'invested'
  | 'proceeds'
  | 'result'

export type HoldingSortDirection = 'asc' | 'desc'

/** `null` is the manual order. */
export type HoldingSort = { key: HoldingSortKey; direction: HoldingSortDirection } | null

/** Which table a sort belongs to: the wallets, ungrouped and archived rows share one. */
export type HoldingSortVariant = 'holding' | 'sold'

export const HOLDING_SORT_KEYS: Record<HoldingSortVariant, readonly HoldingSortKey[]> = {
  holding: ['asset', 'quantity', 'avgPrice', 'currentPrice', 'return', 'balance', 'portfolioPct'],
  sold: ['asset', 'dates', 'avgBuy', 'avgSell', 'invested', 'proceeds', 'result'],
}

export const HOLDING_SORT_STORAGE_KEY: Record<HoldingSortVariant, string> = {
  holding: 'securo:assets:holdingSort',
  sold: 'securo:assets:soldSort',
}

export function loadHoldingSort(variant: HoldingSortVariant): HoldingSort {
  try {
    const parsed = JSON.parse(localStorage.getItem(HOLDING_SORT_STORAGE_KEY[variant]) ?? 'null')
    if (
      parsed
      && (HOLDING_SORT_KEYS[variant] as readonly string[]).includes(parsed.key)
      && (parsed.direction === 'asc' || parsed.direction === 'desc')
    ) {
      return { key: parsed.key, direction: parsed.direction }
    }
  } catch {
    // Storage may be unavailable or hold something an older version wrote.
  }
  return null
}

export function saveHoldingSort(variant: HoldingSortVariant, sort: HoldingSort) {
  try {
    if (sort) localStorage.setItem(HOLDING_SORT_STORAGE_KEY[variant], JSON.stringify(sort))
    else localStorage.removeItem(HOLDING_SORT_STORAGE_KEY[variant])
  } catch {
    // A disabled or full storage must not stop the sort from applying now.
  }
}

/** Where a click on a header takes the sort: first direction, the opposite, then the manual order. */
export function nextHoldingSort(current: HoldingSort, key: HoldingSortKey): HoldingSort {
  const first: HoldingSortDirection = key === 'asset' ? 'asc' : 'desc'
  if (current?.key !== key) return { key, direction: first }
  if (current.direction === first) return { key, direction: first === 'asc' ? 'desc' : 'asc' }
  return null
}

/** The row's title as the table shows it, so the asset column sorts by what the reader sees. */
export function holdingTitle(asset: Pick<Asset, 'ticker' | 'name' | 'type' | 'isin'>): string {
  return getAssetLabel(asset).primary
}

type Money = { currency: string; amount: number }
type SortValue = string | number | Money

type SortContext = {
  /** The user's primary currency. */
  currency: string
  /** The portfolio total in the primary currency, the base of the share column. */
  totalPrimary: number
}

function finite(value: number | string | null | undefined): number | null {
  if (value == null || value === '') return null
  const number = Number(value)
  return Number.isFinite(number) ? number : null
}

function money(asset: Asset, value: number | string | null | undefined): Money | null {
  const amount = finite(value)
  return amount == null ? null : { currency: asset.currency, amount }
}

function sortValue(asset: Asset, key: HoldingSortKey, context: SortContext): SortValue | null {
  switch (key) {
    case 'asset':
      return holdingTitle(asset)
    case 'quantity':
      return finite(asset.units)
    case 'avgPrice':
      return money(asset, asset.average_price)
    case 'currentPrice':
      return money(asset, asset.last_price)
    case 'return':
    case 'result':
      return finite(getAssetProfit(asset)?.percentage)
    case 'balance':
      return getAssetValuePrimary(asset, context.currency)
    case 'portfolioPct':
      return asset.is_sold || asset.is_archived
        ? null
        : getPortfolioShare(asset, context.totalPrimary, context.currency)
    case 'dates': {
      const time = asset.sell_date ? Date.parse(asset.sell_date) : NaN
      return Number.isNaN(time) ? null : time
    }
    case 'avgBuy':
      return money(asset, asset.average_buy_price)
    case 'avgSell':
      return money(asset, asset.average_sell_price)
    case 'invested':
      return money(asset, asset.sold_cost)
    case 'proceeds':
      return money(asset, asset.sale_proceeds)
  }
}

/**
 * The rows ordered by one column. Rows with no value for it stay at the
 * bottom in both directions, and ties keep the order the rows came in (the
 * manual order). Amounts in different currencies cannot be compared, so
 * money columns group by currency (the primary one first, then alphabetical)
 * and the direction orders the amounts within each currency.
 */
export function sortHoldings(
  rows: Asset[],
  sort: HoldingSort,
  context: SortContext,
  locale: string,
): Asset[] {
  if (!sort) return rows
  const direction = sort.direction === 'asc' ? 1 : -1
  const collator = new Intl.Collator(locale, { sensitivity: 'base', numeric: true })
  const withValue: { row: Asset; value: SortValue }[] = []
  const withoutValue: Asset[] = []
  for (const row of rows) {
    const value = sortValue(row, sort.key, context)
    if (value == null) withoutValue.push(row)
    else withValue.push({ row, value })
  }

  const compare = (a: SortValue, b: SortValue): number => {
    if (typeof a === 'string' && typeof b === 'string') return direction * collator.compare(a, b)
    if (typeof a === 'number' && typeof b === 'number') return direction * (a - b)
    if (typeof a === 'object' && typeof b === 'object') {
      if (a.currency !== b.currency) {
        if (a.currency === context.currency) return -1
        if (b.currency === context.currency) return 1
        return a.currency < b.currency ? -1 : 1
      }
      return direction * (a.amount - b.amount)
    }
    return 0
  }

  // Array.prototype.sort is stable, so equal values keep their manual order.
  withValue.sort((a, b) => compare(a.value, b.value))
  return [...withValue.map(({ row }) => row), ...withoutValue]
}
