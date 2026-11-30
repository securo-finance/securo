import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'

import { ChangePasswordDialog } from '@/components/change-password-dialog'
import { renderWithProviders, t } from '@/test/utils'

const mocks = vi.hoisted(() => ({
  login: vi.fn(),
  changePassword: vi.fn(),
  loginWithToken: vi.fn(),
}))

vi.mock('@/lib/api', () => ({ auth: { login: mocks.login, changePassword: mocks.changePassword } }))
vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { email: 'person@example.com' }, loginWithToken: mocks.loginWithToken }),
}))
vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }))

async function submit() {
  const user = userEvent.setup()
  renderWithProviders(<ChangePasswordDialog open onClose={() => {}} />)
  await user.type(screen.getByLabelText(t('auth.currentPassword')), 'oldpassword1')
  await user.type(screen.getByLabelText(t('auth.newPassword')), 'newpassword1')
  await user.type(screen.getByLabelText(t('setup.confirmPassword')), 'newpassword1')
  await user.click(screen.getByRole('button', { name: t('common.save') }))
}

describe('ChangePasswordDialog', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    mocks.login.mockResolvedValue({ access_token: 'checked' })
  })

  it('keeps this browser signed in with the session the new password hands back', async () => {
    mocks.changePassword.mockResolvedValue({ user: {}, sessionToken: 'new-session' })
    await submit()
    await waitFor(() => expect(mocks.loginWithToken).toHaveBeenCalledWith('new-session'))
    expect(mocks.changePassword).toHaveBeenCalledWith('newpassword1')
  })

  it('does not replace the session when none is handed back', async () => {
    mocks.changePassword.mockResolvedValue({ user: {}, sessionToken: null })
    await submit()
    await waitFor(() => expect(mocks.changePassword).toHaveBeenCalled())
    expect(mocks.loginWithToken).not.toHaveBeenCalled()
  })
})
