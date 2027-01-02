/** Marks a session that came from the OIDC provider (issue #1623). */
export const OIDC_SESSION_KEY = 'oidc_session'

/** Whether the session in this browser came from the OIDC provider. */
export function isOidcSession(): boolean {
  return localStorage.getItem(OIDC_SESSION_KEY) === '1'
}
