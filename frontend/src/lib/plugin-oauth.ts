/**
 * Browser-side handoff for plugin redirect sign-in flows whose external service
 * does not echo Securo's single-use `state` parameter back on the completion
 * redirect (for example Plaid Hosted Link, ADR 0058).
 */
const PLUGIN_OAUTH_STATE_KEY = 'securo:pluginOAuthState'
const PLUGIN_OAUTH_BINDINGS_KEY = 'securo:pluginOAuthBindings'
const HISTORY_OAUTH_STATE_FIELD = '__securoPluginOAuthState'
const MAX_STORED_BINDINGS = 20
const CALLBACK_PATHNAME = '/plugins/oauth/callback'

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

function writeBindings(bindings: Record<string, string>): void {
  try {
    const entries = Object.entries(bindings)
    const trimmed =
      entries.length > MAX_STORED_BINDINGS
        ? Object.fromEntries(entries.slice(entries.length - MAX_STORED_BINDINGS))
        : bindings
    sessionStorage.setItem(PLUGIN_OAUTH_BINDINGS_KEY, JSON.stringify(trimmed))
  } catch {
    // Ignore unavailable storage.
  }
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

export function rememberPluginOAuthState(state: string | null | undefined): boolean {
  try {
    if (state) sessionStorage.setItem(PLUGIN_OAUTH_STATE_KEY, state)
    else sessionStorage.removeItem(PLUGIN_OAUTH_STATE_KEY)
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
 * Bind a codeless callback visit (no `state` query param) to the exact
 * sign-in attempt that opened it, keyed by an attempt-specific return
 * identifier recognized by the callback page (and recorded on the browser
 * history entry).
 *
 * A codeless return without an attempt-specific identifier cannot be tied to a
 * pending sign-in attempt and returns `null` rather than consuming another
 * attempt's saved state. Returning to an older callback history entry (for
 * example after a 409) once a newer attempt has saved its own state also
 * returns `null`.
 */
export function claimPluginOAuthStateForCallback(
  entryKey: string | null | undefined,
  returnId: string | null | undefined,
): string | null {
  const currentPending = peekPluginOAuthState()
  const bindings = readBindings()
  const entryBindingKey = entryKey && entryKey !== 'default' ? `entry:${entryKey}` : null
  const returnBindingKey = returnId ? `ret:${returnId}` : null

  if (!returnBindingKey) {
    return null
  }

  const existingBound =
    readHistoryBoundState() ??
    (entryBindingKey ? bindings[entryBindingKey] : null) ??
    bindings[returnBindingKey] ??
    null

  if (existingBound) {
    return existingBound === currentPending ? existingBound : null
  }

  if (!currentPending) {
    return null
  }

  // Do not let an unrelated fresh callback entry claim a state that another
  // callback visit has already claimed.
  if (Object.values(bindings).includes(currentPending)) {
    return null
  }

  if (entryBindingKey) bindings[entryBindingKey] = currentPending
  bindings[returnBindingKey] = currentPending
  writeBindings(bindings)
  writeHistoryBoundState(currentPending)
  return currentPending
}

/**
 * Clear saved hosted-flow state only if sessionStorage still holds the state
 * owned by this callback attempt, so revisiting an older expired callback URL
 * cannot wipe a newer sign-in attempt's saved state.
 */
export function clearPluginOAuthStateIfMatches(expectedState: string | null | undefined): void {
  if (!expectedState) return
  if (peekPluginOAuthState() === expectedState) {
    try {
      sessionStorage.removeItem(PLUGIN_OAUTH_STATE_KEY)
    } catch {
      // Ignore unavailable storage.
    }
  }
}
