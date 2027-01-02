import axios from 'axios'
import type { SyncFailureCode } from '@/types'

/** What the user can do about a failed sync. */
export type SyncFailureAction = 'sync' | 'reconnect' | 'wait'

/** Translation key of the message for each failure code. */
export const SYNC_FAILURE_MESSAGE_KEY: Record<SyncFailureCode, string> = {
  psu_present_required: 'accounts.syncFailure.psu_present_required',
  consent_expired: 'accounts.syncFailure.consent_expired',
  reauthorize_at_provider: 'accounts.syncFailure.reauthorize_at_provider',
  rate_limited: 'accounts.syncRateLimited',
  provider_error: 'accounts.syncFailure.provider_error',
  partial_sync: 'accounts.syncFailure.partial_sync',
}

const ACTIONS: Record<SyncFailureCode, SyncFailureAction> = {
  // The bank serves this data only while the user is there: a manual sync
  // sends their presence.
  psu_present_required: 'sync',
  consent_expired: 'reconnect',
  // Fixed at the SimpleFIN Bridge, not here: once done, a sync picks it up.
  reauthorize_at_provider: 'sync',
  // The bank's quota resets by itself; the scheduler retries.
  rate_limited: 'wait',
  provider_error: 'sync',
  // The bank held part of the data back (its monthly Open Finance limit):
  // a later sync may bring it, nothing to do now.
  partial_sync: 'wait',
}

export function syncFailureAction(code: SyncFailureCode): SyncFailureAction {
  return ACTIONS[code]
}

// Provider user-action codes that only a new authorization fixes; the
// backend files them under consent_expired on the connection too.
const RECONNECT_CODES = new Set(['credentials_invalid', 'setup_token_used', 'no_accounts_linked'])

/**
 * Whether a manual sync failed with HTTP 504 (gateway timeout). The proxy
 * stopped waiting for a response while the backend may still finish the sync
 * in the background, not an error returned by the bank (issue #2016).
 */
export function isSyncGatewayTimeout(err: unknown): boolean {
  return axios.isAxiosError(err) && err.response?.status === 504
}

export function isConnectionBusy(err: unknown): boolean {
  if (!axios.isAxiosError(err) || err.response?.status !== 409) return false
  const detail = err.response.data?.detail
  return detail?.code === 'connection_busy'
}

/**
 * The failure code of a manual sync that failed, from its HTTP status and
 * `detail`, matching what the backend stores on the connection. Null when
 * it is not a bank failure: the message is for the operator (a provider the
 * server is not configured for), a proxy timed out (504), the connection was
 * disconnected, or no HTTP response arrived.
 */
export function syncFailureCodeFromResponse(
  status: number | undefined,
  detail: unknown,
): SyncFailureCode | null {
  if (status === undefined || status === 503 || status === 504) return null
  if (status === 410) return 'consent_expired'
  if (status === 409) {
    const code =
      detail && typeof detail === 'object' && 'code' in detail
        ? (detail as { code?: unknown }).code
        : undefined
    // A 409 without a code is the connection disconnected meanwhile, and
    // `connection_reconnected` means another request reconnected it mid-sync:
    // neither is a bank refusal, so the caller picks the matching toast. The
    // same goes for `connection_busy`: a plugin's routine or sync is running,
    // for `plugin_off`: its plugin was turned off, and for
    // `connection_account_lost`: the member's own client is gone.
    if (typeof code !== 'string') return null
    if (code === 'connection_reconnected' || code === 'connection_account_lost' || code === 'connection_busy' || code === 'plugin_off') return null
    if (code === 'psu_present_required') return 'psu_present_required'
    if (RECONNECT_CODES.has(code)) return 'consent_expired'
    return 'provider_error'
  }
  return 'provider_error'
}
