/**
 * The browser's own note that an account finished its first-run onboarding,
 * for when saving that on the account failed. Kept per account: a note left
 * by one person must not hide the onboarding from the next one who signs in
 * on the same browser.
 */
const key = (userId: string) => `onboarding_completed:${userId}`

export function onboardingDoneHere(userId: string): boolean {
  try {
    return localStorage.getItem(key(userId)) === 'true'
  } catch {
    return false
  }
}

/** Best effort: the account keeps the real answer, so a browser that refuses
 *  the write (a full quota, private mode) must not stop anything. */
export function markOnboardingDoneHere(userId: string): void {
  try {
    localStorage.setItem(key(userId), 'true')
  } catch {
    // The account save that follows records it.
  }
}
