import { useEffect, useRef, useState } from 'react'
import { useNavigate, useSearchParams } from 'react-router-dom'
import { useTranslation } from 'react-i18next'
import { useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'
import axios from 'axios'

import { Button } from '@/components/ui/button'
import { plugins as pluginsApi } from '@/lib/api'
import { invalidateSyncedRecords } from '@/lib/invalidate-queries'
import { pluginPath } from '@/lib/plugin-format'
import { clearPluginOAuthState, peekPluginOAuthState } from '@/lib/plugin-oauth'

/**
 * States already sent from this page load. StrictMode mounts twice, and the
 * state is single use, so it is sent once; kept in memory rather than in
 * storage, so a reload after a crash still finishes the sign-in.
 */
const submitted = new Set<string>()

function isRetryableCallbackError(err: unknown): boolean {
  if (!axios.isAxiosError(err)) return false
  const status = err.response?.status
  return !err.response || status === 409 || status === 429
}

/** Where a service sends the browser back after signing in to a plugin's integration. */
export default function PluginOAuthCallbackPage() {
  const { t } = useTranslation()
  const [params] = useSearchParams()
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const code = params.get('code')
  const urlState = params.get('state')?.trim() || null
  const [storedState] = useState<string | null>(() => (urlState ? null : peekPluginOAuthState()))
  const state = urlState ?? storedState
  const error = params.get('error_description') || params.get('error')
  const queryString = params.toString()
  const [retryError, setRetryError] = useState<string | null>(null)
  const [attempt, setAttempt] = useState(0)
  const invalidHandledRef = useRef(false)
  const mountedRef = useRef(true)
  const retryPendingRef = useRef<string | null>(null)

  useEffect(() => {
    mountedRef.current = true
    return () => {
      mountedRef.current = false
      if (retryPendingRef.current) {
        submitted.delete(retryPendingRef.current)
        retryPendingRef.current = null
      }
    }
  }, [])

  useEffect(() => {
    if (error || !state) {
      if (invalidHandledRef.current) return
      invalidHandledRef.current = true
      clearPluginOAuthState()
      toast.error(error ? t('plugins.oauth.serviceError', { message: error }) : t('plugins.oauth.missing'))
      navigate('/plugins', { replace: true })
      return
    }
    if (submitted.has(state)) return
    submitted.add(state)
    const callbackParams: Record<string, string> = {}
    for (const [key, value] of new URLSearchParams(queryString).entries()) {
      if (key && key !== 'state' && !(code && key === 'code')) callbackParams[key] = value
    }
    ;(async () => {
      try {
        const connection = await pluginsApi.oauthCallback(code, state, callbackParams)
        retryPendingRef.current = null
        clearPluginOAuthState()
        await queryClient.invalidateQueries({ queryKey: ['plugin-connections'] })
        invalidateSyncedRecords(queryClient)
        toast.success(t('plugins.oauth.connected', { name: connection.name }))
        navigate(`${pluginPath(connection.plugin_id)}?tab=connections`, { replace: true })
      } catch (err) {
        const detail = axios.isAxiosError(err) ? err.response?.data?.detail : null
        const message = typeof detail === 'string' ? detail : t('plugins.oauth.failed')
        toast.error(message)
        if (isRetryableCallbackError(err)) {
          // The server preserved the single-use OAuth state (e.g. sync lock busy):
          // keep state in `submitted` and sessionStorage while the retry screen is shown
          // so effect dep updates (like lazy locale loading) don't auto-resubmit, but
          // release `submitted` if this component unmounts (e.g. back/forward navigation).
          if (!mountedRef.current) {
            submitted.delete(state)
            return
          }
          retryPendingRef.current = state
          setRetryError(message)
          return
        }
        retryPendingRef.current = null
        submitted.delete(state)
        clearPluginOAuthState()
        navigate('/plugins', { replace: true })
      }
    })()
  }, [code, state, error, queryString, attempt, navigate, queryClient, t])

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
              retryPendingRef.current = null
              if (state) submitted.delete(state)
              setRetryError(null)
              setAttempt((current) => current + 1)
            }}
          >
            {t('common.retry')}
          </Button>
          <Button
            variant="ghost"
            onClick={() => {
              retryPendingRef.current = null
              if (state) submitted.delete(state)
              clearPluginOAuthState()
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
