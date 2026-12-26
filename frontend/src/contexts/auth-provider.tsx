import { useState, useEffect, useCallback, useRef, type ReactNode } from 'react'
import { isAxiosError } from 'axios'
import { useQueryClient } from '@tanstack/react-query'
import { auth } from '@/lib/api'
import type { User } from '@/types'
import i18n from '@/lib/i18n'
import { accountLanguageToApply, markLanguageFromAccount } from '@/lib/account-language'

import { AuthContext, type LoginResult } from '@/contexts/auth-context'
import { endProviderSession } from '@/lib/provider-logout'
import { reconnectDelay } from '@/lib/reconnect-delay'
import { OIDC_SESSION_KEY, isOidcSession } from '@/lib/oidc-session'

export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<User | null>(null)
  const [token, setToken] = useState<string | null>(() => localStorage.getItem('token'))
  const [isLoading, setIsLoading] = useState(true)
  // The stored token is still good; we just could not ask the server. Kept
  // apart from `user === null` so the shell can tell "signed out" and "could
  // not load" apart (issue #292).
  const [sessionUnreachable, setSessionUnreachable] = useState(false)
  const [retryCount, setRetryCount] = useState(0)
  // Failed checks in a row while unreachable; paces the automatic retries.
  const [failedChecks, setFailedChecks] = useState(0)
  const queryClient = useQueryClient()
  // Bumped by every sign-in: a provider logout that resolves after a new
  // session started must not redirect and end it (#1623).
  const signInGeneration = useRef(0)
  // Bumped by every session check: only the latest one may set the user or
  // the unreachable flag, so a slow, superseded check cannot undo a newer one.
  const checkGeneration = useRef(0)

  if (!token && (user !== null || isLoading || sessionUnreachable || failedChecks !== 0)) {
    setUser(null)
    setIsLoading(false)
    setSessionUnreachable(false)
    setFailedChecks(0)
  }

  useEffect(() => {
    if (!token) return
    let cancelled = false
    const check = ++checkGeneration.current
    const superseded = () => cancelled || check !== checkGeneration.current
    // Ask again when the connection is back or the tab becomes visible. Listening
    // from the start covers an event that fires while the request is in flight:
    // that one is held until the request settles and asked again only if it
    // failed. Restarting it at once sent a second request and left the shell
    // waiting a whole round trip for an answer the first one already had.
    let inFlight = true
    let retryWhenSettled = false
    const retry = () => {
      if (document.visibilityState === 'hidden') return
      if (inFlight) {
        retryWhenSettled = true
        return
      }
      setRetryCount((n) => n + 1)
    }
    window.addEventListener('online', retry)
    document.addEventListener('visibilitychange', retry)
    const stopRetrying = () => {
      window.removeEventListener('online', retry)
      document.removeEventListener('visibilitychange', retry)
    }
    auth.me()
      .finally(() => { inFlight = false })
      .then((me) => {
        if (superseded()) return
        stopRetrying()
        setSessionUnreachable(false)
        setFailedChecks(0)
        setUser(me)
      })
      .catch((error) => {
        if (superseded()) return
        // Only a token the server rejects ends the session. No response (offline,
        // server restarting) or a 5xx says nothing about the token, so keep it and
        // drop any user loaded for a previous token; the listeners retry.
        if (isAxiosError(error) && error.response?.status === 401) {
          stopRetrying()
          localStorage.removeItem('token')
          localStorage.removeItem(OIDC_SESSION_KEY)
          setSessionUnreachable(false)
          setToken(null)
          return
        }
        setSessionUnreachable(true)
        setFailedChecks((n) => n + 1)
        setUser(null)
        if (retryWhenSettled) setRetryCount((n) => n + 1)
      })
      .finally(() => { if (!cancelled) setIsLoading(false) })
    return () => {
      cancelled = true
      stopRetrying()
    }
  }, [token, retryCount])

  // A server that restarts while the browser stays online and the tab visible
  // fires no event to retry on, so ask again on a timer: 2 s, doubling up to
  // 30 s. Each failed check schedules the next; recovery, sign-out or unmount
  // clears it. A hidden tab waits for visibilitychange instead (issue #292).
  useEffect(() => {
    if (!sessionUnreachable || !token || failedChecks === 0) return
    const timer = window.setTimeout(() => {
      if (document.visibilityState === 'hidden') return
      setRetryCount((n) => n + 1)
    }, reconnectDelay(failedChecks))
    return () => window.clearTimeout(timer)
  }, [sessionUnreachable, token, failedChecks])

  // The offline screen's "Try again": go back to the spinner while the check
  // runs, so the person sees the click was taken.
  const retrySession = useCallback(() => {
    if (!localStorage.getItem('token')) return
    setIsLoading(true)
    setRetryCount((n) => n + 1)
  }, [])

  // Sync token across tabs via storage events
  useEffect(() => {
    const handleStorage = (e: StorageEvent) => {
      if (e.key === 'token') {
        setToken(e.newValue)
      }
    }
    window.addEventListener('storage', handleStorage)
    return () => window.removeEventListener('storage', handleStorage)
  }, [])

  const login = useCallback(async (email: string, password: string): Promise<LoginResult> => {
    const data = await auth.login(email, password)

    if (data.requires_2fa) {
      return { requires_2fa: true, temp_token: data.temp_token, available_methods: data.available_methods }
    }

    const accessToken = data.access_token
    localStorage.setItem('token', accessToken)
    localStorage.removeItem(OIDC_SESSION_KEY)
    signInGeneration.current += 1
    setToken(accessToken)
    const me = await auth.me()
    setUser(me)
    return { requires_2fa: false }
  }, [])

  const verify2fa = useCallback(async (tempToken: string, code: string) => {
    const data = await auth.verify2fa(tempToken, code)
    localStorage.setItem('token', data.access_token)
    localStorage.removeItem(OIDC_SESSION_KEY)
    signInGeneration.current += 1
    setToken(data.access_token)
    const me = await auth.me()
    setUser(me)
  }, [])

  const loginWithToken = useCallback((accessToken: string, viaOidc = false) => {
    localStorage.setItem('token', accessToken)
    if (viaOidc) localStorage.setItem(OIDC_SESSION_KEY, '1')
    else localStorage.removeItem(OIDC_SESSION_KEY)
    signInGeneration.current += 1
    setToken(accessToken)
    // A new token also starts the effect's check, which supersedes this one;
    // this one still settles a token that did not change.
    const check = ++checkGeneration.current
    auth.me()
      .then((me) => {
        if (check !== checkGeneration.current) return
        setSessionUnreachable(false)
        setFailedChecks(0)
        setUser(me)
      })
      .catch((error) => {
        if (check !== checkGeneration.current) return
        if (!(isAxiosError(error) && error.response?.status === 401)) {
          setSessionUnreachable(true)
          setFailedChecks((n) => n + 1)
        }
      })
  }, [])

  // With no language picked in this browser, open in the account's: an
  // account opened elsewhere (a landing page, an operator) already has one.
  const accountLanguage = user?.preferences?.language
  useEffect(() => {
    const language = accountLanguageToApply(accountLanguage, i18n.resolvedLanguage ?? i18n.language)
    if (!language) return
    markLanguageFromAccount(language)
    void i18n.changeLanguage(language)
  }, [accountLanguage])

  const updateUser = useCallback((updatedUser: User) => {
    setUser(updatedUser)
  }, [])

  const register = useCallback(async (email: string, password: string, preferences?: Record<string, string>) => {
    await auth.register(email, password, preferences)
    await login(email, password)
  }, [login])

  const logout = useCallback(() => {
    const signedInWithOidc = isOidcSession()
    const generationAtSignOut = signInGeneration.current
    localStorage.removeItem('token')
    localStorage.removeItem(OIDC_SESSION_KEY)
    setToken(null)
    setUser(null)
    queryClient.clear()
    // Dropping the local token leaves the provider's SSO session alive, so the
    // next sign-in returns as the same user. Only an OIDC session has one to
    // end; a password or passkey sign-in never touches the provider.
    if (signedInWithOidc) {
      void endProviderSession({
        // The config request can take seconds: a sign-in that finished in the
        // meantime (here or in another tab) owns the browser now, and sending
        // it to the provider logout would end the session it just created.
        shouldRedirect: () =>
          signInGeneration.current === generationAtSignOut &&
          localStorage.getItem('token') === null,
      })
    }
  }, [queryClient])

  return (
    <AuthContext.Provider value={{ user, token, isLoading, sessionUnreachable, retrySession, login, verify2fa, loginWithToken, register, updateUser, logout }}>
      {children}
    </AuthContext.Provider>
  )
}
