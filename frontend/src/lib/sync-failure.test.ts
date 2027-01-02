import { AxiosError, AxiosHeaders } from 'axios'
import { describe, expect, it } from 'vitest'
import { isSyncGatewayTimeout, syncFailureCodeFromResponse } from './sync-failure'

function axiosError(status?: number, data: unknown = {}): AxiosError {
  const config = { headers: new AxiosHeaders() }
  return new AxiosError(
    'Request failed',
    undefined,
    config,
    undefined,
    status === undefined ? undefined : { status, statusText: '', headers: {}, config, data },
  )
}

describe('isSyncGatewayTimeout', () => {
  it('returns true for HTTP 504 responses regardless of payload format', () => {
    expect(isSyncGatewayTimeout(axiosError(504, '<html>504 Gateway Time-out</html>'))).toBe(true)
    expect(isSyncGatewayTimeout(axiosError(504, ''))).toBe(true)
    expect(isSyncGatewayTimeout(axiosError(504, { detail: 'timeout' }))).toBe(true)
  })

  it('returns false for other HTTP statuses, network drops, and non-Axios errors', () => {
    expect(isSyncGatewayTimeout(axiosError(500, { detail: 'Sync failed' }))).toBe(false)
    expect(isSyncGatewayTimeout(axiosError(502, '<html>502 Bad Gateway</html>'))).toBe(false)
    expect(isSyncGatewayTimeout(axiosError(503, { detail: 'Not configured' }))).toBe(false)
    expect(isSyncGatewayTimeout(axiosError(409, { detail: 'Disconnected' }))).toBe(false)
    expect(isSyncGatewayTimeout(axiosError())).toBe(false)
    expect(isSyncGatewayTimeout(new Error('boom'))).toBe(false)
  })
})

describe('syncFailureCodeFromResponse', () => {
  it('returns null for 504 gateway timeouts so they are not blamed on the bank', () => {
    expect(syncFailureCodeFromResponse(504, undefined)).toBeNull()
    expect(syncFailureCodeFromResponse(504, '<html>504 Gateway Time-out</html>')).toBeNull()
  })

  it('returns null for 503 operator errors and missing HTTP responses', () => {
    expect(syncFailureCodeFromResponse(503, "Provider 'x' is not configured.")).toBeNull()
    expect(syncFailureCodeFromResponse(undefined, undefined)).toBeNull()
  })

  it('maps backend bank-failure statuses to their SyncFailureCode', () => {
    expect(syncFailureCodeFromResponse(410, 'Session expired')).toBe('consent_expired')
    expect(syncFailureCodeFromResponse(409, { code: 'psu_present_required' })).toBe('psu_present_required')
    expect(syncFailureCodeFromResponse(409, { code: 'credentials_invalid' })).toBe('consent_expired')
    expect(syncFailureCodeFromResponse(409, { code: 'setup_token_used' })).toBe('consent_expired')
    expect(syncFailureCodeFromResponse(409, { code: 'no_accounts_linked' })).toBe('consent_expired')
    expect(syncFailureCodeFromResponse(409, { code: 'unknown_code' })).toBe('provider_error')
    expect(syncFailureCodeFromResponse(409, 'Connection was disconnected')).toBeNull()
    expect(syncFailureCodeFromResponse(500, 'Sync failed')).toBe('provider_error')
  })
})
