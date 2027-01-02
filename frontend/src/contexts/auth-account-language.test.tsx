/**
 * An account opened elsewhere (a landing page, an operator) already has a
 * language: after sign-in the app opens in it unless this browser picked one.
 */
import type { ReactNode } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { renderHook, waitFor } from '@testing-library/react'
import { QueryClientProvider } from '@tanstack/react-query'

import { AuthProvider } from '@/contexts/auth-provider'
import { useAuth } from '@/contexts/auth-context'
import i18n from '@/lib/i18n'
import { LANGUAGE_CHOSEN_KEY } from '@/lib/account-language'
import type { User } from '@/types'
import { createTestQueryClient } from '@/test/utils'

const auth = vi.hoisted(() => ({ me: vi.fn() }))
vi.mock('@/lib/api', () => ({ auth }))

function user(language?: string): User {
  return {
    id: '1',
    email: 'ana@example.com',
    is_active: true,
    is_superuser: false,
    is_verified: true,
    is_2fa_enabled: false,
    preferences: language ? { language } : {},
  }
}

function wrapper({ children }: { children: ReactNode }) {
  return (
    <QueryClientProvider client={createTestQueryClient()}>
      <AuthProvider>{children}</AuthProvider>
    </QueryClientProvider>
  )
}

async function signIn(me: User) {
  localStorage.setItem('token', 'jwt')
  auth.me.mockResolvedValue(me)
  const { result } = renderHook(() => useAuth(), { wrapper })
  await waitFor(() => expect(result.current.user).toEqual(me))
}

beforeEach(async () => {
  vi.clearAllMocks()
  localStorage.clear()
  await i18n.changeLanguage('en')
})

afterEach(async () => {
  localStorage.clear()
  await i18n.changeLanguage('en')
})

describe('the account language after sign-in', () => {
  it('opens in the account language when the browser has no choice', async () => {
    await signIn(user('pt-BR'))
    await waitFor(() => expect(i18n.language).toBe('pt-BR'))
  })

  it('keeps a language picked in this browser', async () => {
    localStorage.setItem(LANGUAGE_CHOSEN_KEY, '1')
    await signIn(user('pt-BR'))
    expect(i18n.language).toBe('en')
  })

  it('stays as it is for an account with no language', async () => {
    await signIn(user())
    expect(i18n.language).toBe('en')
  })
})
