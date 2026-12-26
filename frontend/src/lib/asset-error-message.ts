// The app configures the default i18next instance (see lib/i18n.ts); reading
// it here avoids importing that module and its browser-only setup.
import i18n from 'i18next'
import { extractApiError } from '@/lib/api-errors'

/** The asset fields the API bounds by the value column, and the label each one shows. */
const VALUE_FIELD_LABELS: Record<string, string> = {
  amount: 'assets.amount',
  current_value: 'assets.currentValue',
  purchase_price: 'assets.purchasePrice',
  sell_price: 'assets.sellPrice',
}

// "Value error, current_value must be at most 9999999999999.99": the ceiling
// stays a slot, so the message keeps working when the column changes.
const TOO_LARGE = /^(?:Value error, )?(\w+) must be at most (\d+)(?:\.\d+)?$/

/**
 * The ceiling as the user reads it. Only the whole part is shown: the
 * ceilings carry up to 19 digits, past what a float holds, and "at most
 * 9,999,999,999,999" says the same as the cents would.
 */
function formatCeiling(whole: string): string {
  try {
    return BigInt(whole).toLocaleString(i18n.language || 'en-US')
  } catch {
    return whole
  }
}

function tooLargeMessage(msg: unknown): string | null {
  if (typeof msg !== 'string' || !i18n.isInitialized) return null
  const match = TOO_LARGE.exec(msg)
  const label = match && VALUE_FIELD_LABELS[match[1]]
  if (!match || !label || !i18n.exists('assets.valueTooLarge')) return null
  return i18n.t('assets.valueTooLarge', { field: i18n.t(label), max: formatCeiling(match[2]) })
}

/**
 * The message an asset request that failed should show.
 *
 * A value past the column's ceiling comes back as a 422 whose `detail` is
 * FastAPI's list of field errors (or, from a service, the bare sentence).
 * Those name the field and the most it can hold, in the user's language;
 * anything else goes through the shared API error reader, and a response with
 * nothing readable keeps its status next to the fallback.
 */
export function assetErrorMessage(e: unknown, fallback: string): string {
  const resp = (e as { response?: { data?: { detail?: unknown }; status?: number } })?.response
  const detail = resp?.data?.detail
  const known = typeof detail === 'string' ? tooLargeMessage(detail) : null
  if (known) return known
  if (Array.isArray(detail)) {
    const parts = detail.map((d: { msg?: unknown }) =>
      tooLargeMessage(d?.msg) ?? extractApiError({ response: { data: { detail: [d] } } }, ''),
    )
    const message = [...new Set(parts.filter(Boolean))].join(' ')
    if (message) return message
  }
  const message = extractApiError(e, '')
  if (message.trim()) return message
  return resp?.status ? `${fallback} (${resp.status})` : fallback
}
