/**
 * An invitation link opened before signing in (ADR 0062). The invitation
 * page keeps its token here while the person goes through the sign-in
 * screens (password, 2FA, passkey or the identity provider), and the first
 * protected route they reach sends them back to accept it.
 */
const KEY = 'securo.pendingInvitation'

export function rememberPendingInvitation(token: string): void {
  try {
    sessionStorage.setItem(KEY, token)
  } catch {
    // Storage blocked: the person opens the link again after signing in.
  }
}

export function pendingInvitation(): string | null {
  try {
    return sessionStorage.getItem(KEY)
  } catch {
    return null
  }
}

export function forgetPendingInvitation(): void {
  try {
    sessionStorage.removeItem(KEY)
  } catch {
    // Nothing stored.
  }
}

export function invitationPath(token: string): string {
  return `/invitation?token=${encodeURIComponent(token)}`
}
