import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'

import { ChangePasswordDialog } from '@/components/change-password-dialog'
import { AuthProvider } from '@/contexts/auth-provider'
import { OIDC_SESSION_KEY } from '@/lib/oidc-session'
import { renderWithProviders, t } from '@/test/utils'

const mocks = vi.hoisted(() => ({
  login: vi.fn(),
  changePassword: vi.fn(),
  me: vi.fn(),
}))

vi.mock('@/lib/api', () => ({
  auth: { login: mocks.login, changePassword: mocks.changePassword, me: mocks.me },
}))
vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }))

async function submit() {
  const user = userEvent.setup()
  renderWithProviders(
    <AuthProvider>
      <ChangePasswordDialog open onClose={() => {}} />
    </AuthProvider>,
  )
  // The dialog checks the current password against the signed-in address.
  await waitFor(() => expect(mocks.me).toHaveBeenCalled())
  await user.type(screen.getByLabelText(t('auth.currentPassword')), 'oldpassword1')
  await user.type(screen.getByLabelText(t('auth.newPassword')), 'newpassword1')
  await user.type(screen.getByLabelText(t('setup.confirmPassword')), 'newpassword1')
  await user.click(screen.getByRole('button', { name: t('common.save') }))
  await waitFor(() => expect(mocks.changePassword).toHaveBeenCalledWith('newpassword1'))
}

describe('ChangePasswordDialog', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    localStorage.clear()
    localStorage.setItem('token', 'old-session')
    mocks.me.mockResolvedValue({ email: 'person@example.com' })
    mocks.login.mockResolvedValue({ access_token: 'checked' })
  })

  it('keeps this browser signed in with the session the new password hands back', async () => {
    mocks.changePassword.mockResolvedValue({ user: {}, sessionToken: 'new-session' })
    await submit()
    await waitFor(() => expect(localStorage.getItem('token')).toBe('new-session'))
    expect(localStorage.getItem(OIDC_SESSION_KEY)).toBeNull()
  })

  it('keeps an OIDC session marked as OIDC, so signing out still ends the provider session', async () => {
    localStorage.setItem(OIDC_SESSION_KEY, '1')
    mocks.changePassword.mockResolvedValue({ user: {}, sessionToken: 'new-session' })
    await submit()
    await waitFor(() => expect(localStorage.getItem('token')).toBe('new-session'))
    expect(localStorage.getItem(OIDC_SESSION_KEY)).toBe('1')
  })

  it('does not replace the session when none is handed back', async () => {
    mocks.changePassword.mockResolvedValue({ user: {}, sessionToken: null })
    await submit()
    expect(localStorage.getItem('token')).toBe('old-session')
  })
})
