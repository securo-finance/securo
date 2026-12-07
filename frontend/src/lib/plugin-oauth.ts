/**
 * Browser-side handoff for plugin redirect sign-in flows whose external service
 * does not echo Securo's single-use `state` parameter back on the completion
 * redirect (for example Plaid Hosted Link, ADR 0058).
 */
const PLUGIN_OAUTH_STATE_KEY = 'securo:pluginOAuthState'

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
  } catch {
    // Ignore unavailable storage.
  }
}

/**
 * Clear saved hosted-flow state only if sessionStorage still holds the state
 * owned by this callback attempt, so revisiting an older expired callback URL
 * cannot wipe a newer sign-in attempt's saved state.
 */
export function clearPluginOAuthStateIfMatches(expectedState: string | null | undefined): void {
  if (!expectedState) return
  if (peekPluginOAuthState() === expectedState) {
    clearPluginOAuthState()
  }
}
