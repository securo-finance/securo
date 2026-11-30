/**
 * The first access confirms the language and theme before the tour: light is
 * preselected, both preview as they change, and continuing keeps the language
 * on the account (so the next browser opens in it too).
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor } from '@testing-library/react'

import { FirstAccessPreferences } from '@/components/first-access-preferences'
import i18n from '@/lib/i18n'
import { LANGUAGE_CHOSEN_KEY } from '@/lib/account-language'
import { renderWithProviders } from '@/test/utils'
import type { User } from '@/types'

const theme = vi.hoisted(() => ({ theme: undefined as string | undefined, setTheme: vi.fn() }))
vi.mock('next-themes', () => ({ useTheme: () => theme }))

const api = vi.hoisted(() => ({ auth: { updateMe: vi.fn() } }))
vi.mock('@/lib/api', () => api)

const ACCOUNT: User = {
  id: '1',
  email: 'ana@example.com',
  is_active: true,
  is_superuser: false,
  is_verified: true,
  is_2fa_enabled: false,
  preferences: { language: 'pt-BR', currency_display: 'BRL' },
}
const updateUser = vi.fn()
vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: ACCOUNT, updateUser }),
}))

beforeEach(async () => {
  vi.clearAllMocks()
  localStorage.clear()
  theme.theme = undefined
  api.auth.updateMe.mockImplementation(async (body: Partial<User>) => ({ ...ACCOUNT, ...body }))
  await i18n.changeLanguage('en')
})

afterEach(async () => {
  await i18n.changeLanguage('en')
})

describe('FirstAccessPreferences', () => {
  it('preselects light and keeps the confirmed language on the account', async () => {
    const onDone = vi.fn()
    const { user } = renderWithProviders(<FirstAccessPreferences onDone={onDone} />)

    expect(screen.getByRole('radio', { name: 'Light' })).toHaveAttribute('aria-checked', 'true')
    expect(screen.getByRole('radio', { name: 'Dark' })).toHaveAttribute('aria-checked', 'false')

    await user.click(screen.getByRole('button', { name: 'Continue' }))

    await waitFor(() => expect(onDone).toHaveBeenCalled())
    expect(theme.setTheme).toHaveBeenCalledWith('light')
    expect(api.auth.updateMe).toHaveBeenCalledWith({
      preferences: {
        language: 'en',
        currency_display: 'BRL',
        first_access_confirmed: true,
      },
    })
    expect(updateUser).toHaveBeenCalled()
    expect(localStorage.getItem(LANGUAGE_CHOSEN_KEY)).toBe('1')
  })

  it('previews a theme as soon as it is picked', async () => {
    const { user } = renderWithProviders(<FirstAccessPreferences onDone={vi.fn()} />)

    await user.click(screen.getByRole('radio', { name: 'Dark' }))

    expect(theme.setTheme).toHaveBeenCalledWith('dark')
  })

  it('still moves on when the account cannot be saved', async () => {
    api.auth.updateMe.mockRejectedValue(new Error('offline'))
    const onDone = vi.fn()
    const { user } = renderWithProviders(<FirstAccessPreferences onDone={onDone} />)

    await user.click(screen.getByRole('button', { name: 'Continue' }))

    await waitFor(() => expect(onDone).toHaveBeenCalled())
    expect(updateUser).not.toHaveBeenCalled()
  })
})
