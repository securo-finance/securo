import { useEffect, useRef, useState } from 'react'
import { useLocation, useNavigate, useSearchParams } from 'react-router-dom'
import { useTranslation } from 'react-i18next'
import { useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'
import axios from 'axios'

import { Button } from '@/components/ui/button'
import { plugins as pluginsApi } from '@/lib/api'
import { invalidateSyncedRecords } from '@/lib/invalidate-queries'
import { pluginPath } from '@/lib/plugin-format'
import {
  claimPluginOAuthStateForCallback,
  clearPluginOAuthStateIfMatches,
} from '@/lib/plugin-oauth'

type CallbackConnection = Awaited<ReturnType<typeof pluginsApi.oauthCallback>>

type CallbackOutcome =
  | { ok: true; connection: CallbackConnection }
  | { ok: false; retryable: boolean; detail: string | null }

/**
 * In-flight callback requests keyed by OAuth state.
 *
 * StrictMode mounts twice and the state is single use, so a request already in
 * flight is shared rather than duplicated; if the user leaves while a request
 * is pending and returns before it settles, the new mount attaches to the same
 * promise and still observes success, Retry, or failure without hanging on the
 * spinner.
 */
const inFlight = new Map<string, Promise<CallbackOutcome>>()

function isRetryableCallbackError(err: unknown): boolean {
  if (!axios.isAxiosError(err)) return false
  const status = err.response?.status
  // Only offer Retry when the server guaranteed it rejected BEFORE consuming
  // the single-use OAuth state (409 sync lock busy, 429 rate-limited). A lost
  // response cannot tell whether the server already consumed the state.
  return status === 409 || status === 429
}

function callbackReturnId(params: URLSearchParams): string | null {
  // Accept only contract-defined single-use attempt identifiers (never a
  // generic reusable session_id) when binding a codeless redirect return.
  for (const key of ['link_session_id', 'oauth_state_id']) {
    const value = params.get(key)?.trim()
    if (value) return `${key}:${value}`
  }
  return null
}

/** Where a service sends the browser back after signing in to a plugin's integration. */
export default function PluginOAuthCallbackPage() {
  const { t } = useTranslation()
  const location = useLocation()
  const [params] = useSearchParams()
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const code = params.get('code')
  const urlState = params.get('state')?.trim() || null
  const error = params.get('error_description') || params.get('error')
  const returnId = callbackReturnId(params)
  const [storedState] = useState<string | null>(() =>
    urlState || error ? null : claimPluginOAuthStateForCallback(location.key, returnId),
  )
  const state = urlState ?? storedState
  const queryString = params.toString()
  const [retryError, setRetryError] = useState<string | null>(null)
  const [attempt, setAttempt] = useState(0)
  const invalidHandledRef = useRef(false)

  useEffect(() => {
    if (retryError) return
    if (error || !state) {
      if (invalidHandledRef.current) return
      invalidHandledRef.current = true
      // Only clear saved state when the URL explicitly identifies that attempt;
      // a stateless provider error or stale history revisit must never wipe a
      // newer hosted sign-in attempt's saved state.
      clearPluginOAuthStateIfMatches(urlState)
      toast.error(error ? t('plugins.oauth.serviceError', { message: error }) : t('plugins.oauth.missing'))
      navigate('/plugins', { replace: true })
      return
    }

    let active = true
    let pending = inFlight.get(state)
    if (!pending) {
      const callbackParams: Record<string, string> = {}
      for (const [key, value] of new URLSearchParams(queryString).entries()) {
        if (key && key !== 'state' && !(code && key === 'code')) callbackParams[key] = value
      }
      pending = pluginsApi
        .oauthCallback(code, state, callbackParams)
        .then(
          async (connection): Promise<CallbackOutcome> => {
            try {
              await queryClient.invalidateQueries({ queryKey: ['plugin-connections'] })
              invalidateSyncedRecords(queryClient)
            } finally {
              clearPluginOAuthStateIfMatches(state)
            }
            return { ok: true, connection }
          },
          (err): CallbackOutcome => {
            const retryable = isRetryableCallbackError(err)
            if (!retryable) {
              clearPluginOAuthStateIfMatches(state)
            }
            return {
              ok: false,
              retryable,
              detail:
                axios.isAxiosError(err) && typeof err.response?.data?.detail === 'string'
                  ? err.response.data.detail
                  : null,
            }
          },
        )
        .finally(() => {
          inFlight.delete(state)
        })
      inFlight.set(state, pending)
    }

    void pending.then((outcome) => {
      if (!active) return
      if (outcome.ok) {
        toast.success(t('plugins.oauth.connected', { name: outcome.connection.name }))
        navigate(`${pluginPath(outcome.connection.plugin_id)}?tab=connections`, { replace: true })
        return
      }
      const message = outcome.detail ?? t('plugins.oauth.failed')
      toast.error(message)
      if (outcome.retryable) {
        setRetryError(message)
        return
      }
      navigate('/plugins', { replace: true })
    })

    return () => {
      active = false
    }
  }, [code, state, urlState, error, queryString, retryError, attempt, navigate, queryClient, t])

  if (retryError) {
    return (
      <div className="flex min-h-[60vh] flex-col items-center justify-center gap-5 px-4 text-center">
        <div className="max-w-md space-y-1.5">
          <p className="text-base font-medium">{t('plugins.oauth.title')}</p>
          <p className="text-sm text-muted-foreground">{retryError}</p>
        </div>
        <div className="flex items-center gap-2">
          <Button
            onClick={() => {
              setRetryError(null)
              setAttempt((current) => current + 1)
            }}
          >
            {t('common.retry')}
          </Button>
          <Button
            variant="ghost"
            onClick={() => {
              clearPluginOAuthStateIfMatches(state)
              navigate('/plugins', { replace: true })
            }}
          >
            {t('common.cancel')}
          </Button>
        </div>
      </div>
    )
  }

  return (
    <div className="flex min-h-[60vh] flex-col items-center justify-center gap-5 px-4 text-center">
      <div className="h-8 w-8 animate-spin rounded-full border-2 border-primary border-t-transparent" />
      <div className="max-w-md space-y-1.5">
        <p className="text-base font-medium">{t('plugins.oauth.title')}</p>
        <p className="text-sm text-muted-foreground">{t('plugins.oauth.wait')}</p>
      </div>
    </div>
  )
}
