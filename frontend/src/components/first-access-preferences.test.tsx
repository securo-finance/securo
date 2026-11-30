/**
 * The first access confirms the language and theme before the tour: light is
 * preselected, both preview as they change, and continuing keeps the language
 * on the account (so the next browser opens in it too).
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor } from '@testing-library/react'

import { FirstAccessPreferences } from '@/components/first-access-preferences'
import { ThemeProvider } from '@/components/theme-provider'
import i18n from '@/lib/i18n'
import { LANGUAGE_CHOSEN_KEY } from '@/lib/account-language'
import { renderWithProviders } from '@/test/utils'
import type { User } from '@/types'

const api = vi.hoisted(() => ({ auth: { updateMe: vi.fn() } }))
vi.mock('@/lib/api', () => api)

const toast = vi.hoisted(() => ({ error: vi.fn() }))
vi.mock('sonner', () => ({ toast }))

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

/** The app's own theme provider, so a pick changes the real theme. */
function renderPreferences(onDone: () => void) {
  return renderWithProviders(
    <ThemeProvider>
      <FirstAccessPreferences onDone={onDone} />
    </ThemeProvider>,
  )
}

function appliedTheme() {
  const root = document.documentElement
  if (root.classList.contains('dark')) return 'dark'
  if (root.classList.contains('light')) return 'light'
  return undefined
}

beforeEach(async () => {
  vi.clearAllMocks()
  localStorage.clear()
  document.documentElement.classList.remove('light', 'dark')
  localStorage.setItem('token', 'jwt')
  api.auth.updateMe.mockImplementation(async (body: Partial<User>) => ({ ...ACCOUNT, ...body }))
  await i18n.changeLanguage('en')
})

afterEach(async () => {
  await i18n.changeLanguage('en')
})

describe('FirstAccessPreferences', () => {
  it('preselects light and keeps the confirmed language on the account', async () => {
    const onDone = vi.fn()
    const { user } = renderPreferences(onDone)

    expect(screen.getByRole('radio', { name: 'Light' })).toHaveAttribute('aria-checked', 'true')
    expect(screen.getByRole('radio', { name: 'Dark' })).toHaveAttribute('aria-checked', 'false')
    await waitFor(() => expect(appliedTheme()).toBe('light'))

    await user.click(screen.getByRole('button', { name: 'Continue' }))

    await waitFor(() => expect(onDone).toHaveBeenCalled())
    expect(localStorage.getItem('theme')).toBe('light')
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
    const { user } = renderPreferences(vi.fn())

    await user.click(screen.getByRole('radio', { name: 'Dark' }))

    await waitFor(() => expect(appliedTheme()).toBe('dark'))
    expect(screen.getByRole('radio', { name: 'Dark' })).toHaveAttribute('aria-checked', 'true')
    expect(screen.getByRole('radio', { name: 'Light' })).toHaveAttribute('aria-checked', 'false')
    expect(localStorage.getItem('theme')).toBe('dark')
  })

  it('still moves on when the account cannot be saved, and says so', async () => {
    api.auth.updateMe.mockRejectedValue(new Error('offline'))
    const onDone = vi.fn()
    const { user } = renderPreferences(onDone)

    await user.click(screen.getByRole('button', { name: 'Continue' }))

    await waitFor(() => expect(onDone).toHaveBeenCalled())
    expect(updateUser).not.toHaveBeenCalled()
    expect(toast.error).toHaveBeenCalledTimes(1)
  })

  it('drops a save that answers after the session changed', async () => {
    let answer: (value: User) => void = () => {}
    api.auth.updateMe.mockImplementation(
      () => new Promise<User>((resolve) => { answer = resolve }),
    )
    const onDone = vi.fn()
    const { user } = renderPreferences(onDone)

    await user.click(screen.getByRole('button', { name: 'Continue' }))
    await waitFor(() => expect(api.auth.updateMe).toHaveBeenCalled())
    // Ana signs out and Bruno signs in before her save answers.
    localStorage.setItem('token', 'another-jwt')
    answer({ ...ACCOUNT, preferences: { language: 'en' } })

    await waitFor(() => expect(onDone).toHaveBeenCalled())
    expect(updateUser).not.toHaveBeenCalled()
    expect(toast.error).not.toHaveBeenCalled()
  })
})
