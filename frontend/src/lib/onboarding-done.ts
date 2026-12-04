/**
 * The browser's own note that an account finished its first-run onboarding,
 * for when saving that on the account failed. Kept per account: a note left
 * by one person must not hide the onboarding from the next one who signs in
 * on the same browser.
 */
const key = (userId: string) => `onboarding_completed:${userId}`

export function onboardingDoneHere(userId: string): boolean {
  return localStorage.getItem(key(userId)) === 'true'
}

export function markOnboardingDoneHere(userId: string): void {
  localStorage.setItem(key(userId), 'true')
}
