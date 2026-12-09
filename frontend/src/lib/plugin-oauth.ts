/**
 * Browser-side handoff for plugin redirect sign-in flows whose external service
 * does not echo Securo's single-use `state` parameter back on the completion
 * redirect (ADR 0080).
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

const RESERVED_MATCH_PARAMS = new Set([
  'state',
  'code',
  'error',
  'error_description',
  '__proto__',
  'constructor',
  'prototype',
])

function callbackMatchKey(match: PluginOAuthCallbackMatch): string | null {
  const { param, value } = match
  if (
    !param ||
    !value ||
    param !== param.trim() ||
    hasControlOrWhitespace(param) ||
    !value.trim() ||
    RESERVED_MATCH_PARAMS.has(param)
  ) {
    return null
  }
  return `match:${encodeURIComponent(param)}=${encodeURIComponent(value)}`
}

export type ParsedPluginOAuthCallbackParams = {
  /** Extra query parameters forwarded to `oauth_exchange` (excludes `state` and `code`). */
  forwardParams: Record<string, string>
  /** Parameter keys that appeared more than once in the callback query string. */
  duplicateKeys: ReadonlySet<string>
}

/**
 * Parse callback query parameters once so matcher resolution and forwarding to
 * `oauth_exchange` observe the exact same decoded values and duplicate keys.
 */
export function parsePluginOAuthCallbackParams(
  params: URLSearchParams,
): ParsedPluginOAuthCallbackParams {
  const forwardParams: Record<string, string> = {}
  const counts = new Map<string, number>()
  const duplicateKeys = new Set<string>()
  for (const [key, value] of params.entries()) {
    if (!key) continue
    const nextCount = (counts.get(key) ?? 0) + 1
    counts.set(key, nextCount)
    if (nextCount > 1) {
      duplicateKeys.add(key)
    }
    if (key !== 'state' && key !== 'code') {
      Object.defineProperty(forwardParams, key, {
        value,
        enumerable: true,
        writable: true,
        configurable: true,
      })
    }
  }
  return { forwardParams, duplicateKeys }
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
export function claimPluginOAuthStateForCallback(
  input: URLSearchParams | ParsedPluginOAuthCallbackParams,
): string | null {
  const currentPending = peekPluginOAuthState()
  if (!currentPending) {
    return null
  }

  const historyBound = readHistoryBoundState()
  if (historyBound && historyBound !== currentPending) {
    return null
  }

  const parsed =
    input instanceof URLSearchParams ? parsePluginOAuthCallbackParams(input) : input

  const bindings = readBindings()
  // Match strictly against the same decoded map forwarded to `oauth_exchange`,
  // and reject any callback that repeats a matched key (e.g. `id=current&id=other`
  // or `id=other&id=current`) so the exchanged value always matches the claim.
  let matchedState: string | null = null
  for (const [param, rawValue] of Object.entries(parsed.forwardParams)) {
    const key = callbackMatchKey({ param, value: rawValue })
    if (!key) continue
    const boundState = bindings[key]
    if (!boundState) continue
    if (parsed.duplicateKeys.has(param)) return null
    if (boundState !== currentPending) return null
    matchedState = boundState
  }

  if (!matchedState) {
    return null
  }
  writeHistoryBoundState(matchedState)
  return matchedState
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
