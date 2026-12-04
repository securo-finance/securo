import { beforeEach, describe, expect, it } from 'vitest'

import { markOnboardingDoneHere, onboardingDoneHere } from './onboarding-done'

describe('onboarding done on this browser', () => {
  beforeEach(() => {
    const store = new Map<string, string>()
    globalThis.localStorage = {
      getItem: (k: string) => store.get(k) ?? null,
      setItem: (k: string, v: string) => void store.set(k, v),
      removeItem: (k: string) => void store.delete(k),
      clear: () => store.clear(),
      key: () => null,
      length: 0,
    } as Storage
  })

  it('is kept per account, so the next person still gets theirs', () => {
    markOnboardingDoneHere('ana')

    expect(onboardingDoneHere('ana')).toBe(true)
    expect(onboardingDoneHere('bruno')).toBe(false)
  })

  it('ignores the old note that was shared by every account', () => {
    localStorage.setItem('onboarding_completed', 'true')

    expect(onboardingDoneHere('carla')).toBe(false)
  })
})
