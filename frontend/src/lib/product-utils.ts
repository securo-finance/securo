import { amountText } from '@/lib/invoice-utils'
import type { InvoiceLineInput, Product, ProductPrice } from '@/types'

/**
 * Pure helpers for the catalog. The one rule they encode: a product
 * fills a line, it never owns it. `lineFromProduct` copies values in
 * and remembers where they came from; everything after that is the
 * line's own.
 */

/** The price to offer for a product in a currency: a live one in that
 *  currency, one-time before recurring, oldest first. Mirrors
 *  `product_service.price_for` on the server. */
export function priceFor(product: Product, currency: string): ProductPrice | null {
  const code = currency.toUpperCase()
  const candidates = product.prices
    .filter((p) => p.active && p.currency === code)
    .sort((a, b) => {
      if ((a.billing === 'one_time') !== (b.billing === 'one_time')) {
        return a.billing === 'one_time' ? -1 : 1
      }
      return a.created_at.localeCompare(b.created_at)
    })
  return candidates[0] ?? null
}

/** A line filled from a product. Keeps the row's quantity; a price in
 *  the invoice's currency fills the amount and the tax rate, and no
 *  price leaves them for the person to type. */
export function lineFromProduct(
  current: InvoiceLineInput,
  product: Product,
  price: ProductPrice | null,
  /** The notation the line editor reads, so "200.00" from the catalog
   *  shows as "200,00" under pt-BR and reads back as 200. */
  locale = 'en-US',
  /** Whether that notation is only a guess (see `amountText`). */
  guessed = true,
): InvoiceLineInput {
  const line: InvoiceLineInput = {
    ...current,
    description: product.name,
    unit: product.unit ?? current.unit ?? null,
    unit_price: price ? amountText(price.unit_price, locale, 2, 2, guessed) : current.unit_price,
    tax_rate: price ? (price.tax_rate ? amountText(price.tax_rate, locale, 0, 4, guessed) : price.tax_rate) : current.tax_rate,
    product_id: product.id,
    price_id: price?.id ?? null,
  }
  // Omitted, not copied or nulled: the server fills an omitted field from
  // the product, and an agreement term keeps inheriting whatever refs the
  // product has at each emission. Null on a term reads as an explicit clear.
  delete line.fiscal_refs
  delete line.fiscal_document_type
  return line
}

/** Which actions a product offers. A product an invoice names is
 *  archived, never deleted; the server refuses the delete either way,
 *  so the button is not offered. */
export function productActions(product: Pick<Product, 'active' | 'invoice_count'>): {
  canArchive: boolean
  canRestore: boolean
  canDelete: boolean
} {
  return {
    canArchive: product.active,
    canRestore: !product.active,
    canDelete: product.invoice_count === 0,
  }
}
