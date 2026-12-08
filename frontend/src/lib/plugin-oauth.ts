/**
 * Browser-side handoff for plugin redirect sign-in flows whose external service
 * does not echo Securo's single-use `state` parameter back on the completion
 * redirect (ADR 0058).
 *
 * A codeless return can claim a saved `oauth_state` only when the plugin
 * pre-bound a per-attempt `(param, value)` matcher via `oauth_url`'s
 * `callback_match` BEFORE the browser was redirected. Unassociated query
 * parameters (or bare `?status=success` returns) are never dynamically bound to
 * whatever attempt happened to start most recently.
 */
const PLUGIN_OAUTH_STATE_KEY = 'securo:pluginOAuthState'
const PLUGIN_OAUTH_BINDINGS_KEY = 'securo:pluginOAuthBindings'
const HISTORY_OAUTH_STATE_FIELD = '__securoPluginOAuthState'
const MAX_STORED_BINDINGS = 20
const CALLBACK_PATHNAME = '/plugins/oauth/callback'

export type PluginOAuthCallbackMatch = {
  param: string
  value: string
}

function hasControlOrWhitespace(value: string): boolean {
  for (let i = 0; i < value.length; i += 1) {
    const code = value.charCodeAt(i)
    if (code <= 0x20 || code === 0x7f) return true
  }
  return false
}

/**
 * Defense-in-depth check before redirecting the browser to a sign-in URL
 * returned by a plugin: require an unambiguous `https:` URL with a hostname
 * and no embedded credentials or control/whitespace characters.
 */
export function isSafeAuthorizeUrl(url: string): boolean {
  if (!url || hasControlOrWhitespace(url)) return false
  try {
    const parsed = new URL(url)
    return (
      parsed.protocol === 'https:' &&
      Boolean(parsed.hostname) &&
      parsed.username === '' &&
      parsed.password === ''
    )
  } catch {
    return false
  }
}

function callbackMatchKey(match: PluginOAuthCallbackMatch): string | null {
  const param = match.param.trim()
  const value = match.value.trim()
  if (!param || !value || param === 'state' || param === 'code') return null
  return `match:${encodeURIComponent(param)}=${encodeURIComponent(value)}`
}

function readBindings(): Record<string, string> {
  try {
    const raw = sessionStorage.getItem(PLUGIN_OAUTH_BINDINGS_KEY)
    if (!raw) return {}
    const parsed: unknown = JSON.parse(raw)
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return {}
    const clean: Record<string, string> = {}
    for (const [key, value] of Object.entries(parsed)) {
      if (typeof value === 'string' && value) clean[key] = value
    }
    return clean
  } catch {
    return {}
  }
}

function writeBindingsStrict(bindings: Record<string, string>): void {
  const entries = Object.entries(bindings)
  const trimmed =
    entries.length > MAX_STORED_BINDINGS
      ? Object.fromEntries(entries.slice(entries.length - MAX_STORED_BINDINGS))
      : bindings
  if (Object.keys(trimmed).length === 0) {
    sessionStorage.removeItem(PLUGIN_OAUTH_BINDINGS_KEY)
    return
  }
  sessionStorage.setItem(PLUGIN_OAUTH_BINDINGS_KEY, JSON.stringify(trimmed))
}

function readHistoryBoundState(): string | null {
  if (typeof window === 'undefined' || window.location.pathname !== CALLBACK_PATHNAME) {
    return null
  }
  try {
    const histState = window.history.state as Record<string, unknown> | null
    const val = histState?.[HISTORY_OAUTH_STATE_FIELD]
    return typeof val === 'string' && val ? val : null
  } catch {
    return null
  }
}

function writeHistoryBoundState(state: string | null): void {
  if (typeof window === 'undefined' || window.location.pathname !== CALLBACK_PATHNAME) {
    return
  }
  try {
    const current =
      window.history.state && typeof window.history.state === 'object'
        ? (window.history.state as Record<string, unknown>)
        : {}
    const next = { ...current }
    if (state) next[HISTORY_OAUTH_STATE_FIELD] = state
    else delete next[HISTORY_OAUTH_STATE_FIELD]
    window.history.replaceState(next, '')
  } catch {
    // Ignore restricted history APIs.
  }
}

export function rememberPluginOAuthState(
  state: string | null | undefined,
  callbackMatch?: PluginOAuthCallbackMatch | null,
): boolean {
  try {
    if (state) {
      sessionStorage.setItem(PLUGIN_OAUTH_STATE_KEY, state)
      if (callbackMatch) {
        const matchKey = callbackMatchKey(callbackMatch)
        if (matchKey) {
          const bindings = readBindings()
          bindings[matchKey] = state
          writeBindingsStrict(bindings)
        }
      }
    } else {
      sessionStorage.removeItem(PLUGIN_OAUTH_STATE_KEY)
    }
    return true
  } catch {
    clearPluginOAuthState()
    return false
  }
}

export function peekPluginOAuthState(): string | null {
  try {
    return sessionStorage.getItem(PLUGIN_OAUTH_STATE_KEY)
  } catch {
    return null
  }
}

export function clearPluginOAuthState(): void {
  try {
    sessionStorage.removeItem(PLUGIN_OAUTH_STATE_KEY)
    sessionStorage.removeItem(PLUGIN_OAUTH_BINDINGS_KEY)
  } catch {
    // Ignore unavailable storage.
  }
  writeHistoryBoundState(null)
}

/**
 * Resolve a codeless callback visit (no `state` query param) to the current
 * pending sign-in attempt ONLY when the callback URL carries a `(param, value)`
 * pair that Securo pre-bound to that exact attempt before redirecting.
 *
 * Unassociated parameters (including bare `?status=success` or a unique ID from
 * an earlier attempt that never reached the callback) cannot claim another
 * attempt's saved state and return `null`.
 */
export function claimPluginOAuthStateForCallback(params: URLSearchParams): string | null {
  const currentPending = peekPluginOAuthState()
  if (!currentPending) {
    return null
  }

  const historyBound = readHistoryBoundState()
  if (historyBound && historyBound !== currentPending) {
    return null
  }

  const bindings = readBindings()
  for (const [param, rawValue] of params.entries()) {
    const key = callbackMatchKey({ param, value: rawValue })
    if (!key) continue
    const boundState = bindings[key]
    if (boundState) {
      if (boundState !== currentPending) return null
      writeHistoryBoundState(boundState)
      return boundState
    }
  }

  return null
}

/**
 * Clear saved hosted-flow state and any pre-bound matchers owned by
 * `expectedState`, so revisiting an older expired callback URL cannot wipe a
 * newer sign-in attempt's saved state.
 */
export function clearPluginOAuthStateIfMatches(expectedState: string | null | undefined): void {
  if (!expectedState) return
  try {
    if (peekPluginOAuthState() === expectedState) {
      sessionStorage.removeItem(PLUGIN_OAUTH_STATE_KEY)
    }
    const bindings = readBindings()
    let changed = false
    for (const [key, value] of Object.entries(bindings)) {
      if (value === expectedState) {
        delete bindings[key]
        changed = true
      }
    }
    if (changed) {
      writeBindingsStrict(bindings)
    }
  } catch {
    // Ignore unavailable storage.
  }
  if (readHistoryBoundState() === expectedState) {
    writeHistoryBoundState(null)
  }
}
