import { screen, waitFor } from '@testing-library/react'
import { Route, Routes } from 'react-router-dom'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import InvitationPage from '@/pages/invitation'
import { pendingInvitation } from '@/lib/pending-invitation'
import { renderWithProviders, t } from '@/test/utils'
import type { InvitationPreview } from '@/types'

const api = vi.hoisted(() => ({
  invitations: {
    preview: vi.fn(),
    accept: vi.fn(),
    acceptWithNewAccount: vi.fn(),
  },
}))
vi.mock('@/lib/api', () => api)

const session = vi.hoisted(() => ({
  token: null as string | null,
  user: null as { id: string; email: string } | null,
  loginWithToken: vi.fn(),
  logout: vi.fn(),
}))
vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ ...session, isLoading: false }),
}))

const workspace = vi.hoisted(() => ({ refresh: vi.fn(), switchWorkspace: vi.fn() }))
vi.mock('@/contexts/workspace-context', () => ({ useWorkspace: () => workspace }))
vi.mock('@/hooks/use-local-auth', () => ({ useLocalAuthEnabled: () => true }))

const preview: InvitationPreview = {
  workspace_name: 'Family',
  invited_by: 'Ana',
  email: 'bruno@example.com',
  role: 'editor',
  expires_at: '2026-12-07T00:00:00Z',
}

function renderPage(route = '/invitation?token=tok-1') {
  return renderWithProviders(
    <Routes>
      <Route path="/invitation" element={<InvitationPage />} />
      <Route path="/" element={<p>Home screen</p>} />
      <Route path="/login" element={<p>Sign-in screen</p>} />
    </Routes>,
    { route },
  )
}

describe('InvitationPage', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    sessionStorage.clear()
    session.token = null
    session.user = null
    api.invitations.preview.mockResolvedValue(preview)
  })

  it('says a link without a token is incomplete', async () => {
    renderPage('/invitation')
    expect(await screen.findByText(t('invitation.missing'))).toBeInTheDocument()
    expect(api.invitations.preview).not.toHaveBeenCalled()
  })

  it('says a spent or unknown link is no longer valid', async () => {
    api.invitations.preview.mockRejectedValue({ response: { status: 404 } })
    renderPage()
    expect(await screen.findByText(t('invitation.gone'))).toBeInTheDocument()
  })

  it('lets the invited account accept it', async () => {
    session.token = 'jwt'
    session.user = { id: 'user-bruno', email: 'Bruno@Example.com' }
    api.invitations.accept.mockResolvedValue({ id: 'ws-1', name: 'Family' })
    const { user } = renderPage()

    await user.click(await screen.findByRole('button', { name: t('invitation.accept') }))

    await waitFor(() => expect(api.invitations.accept).toHaveBeenCalledWith('tok-1'))
    await waitFor(() => expect(workspace.switchWorkspace).toHaveBeenCalledWith('ws-1'))
    expect(await screen.findByText('Home screen')).toBeInTheDocument()
  })

  it('does not offer accepting to another signed-in account', async () => {
    session.token = 'jwt'
    session.user = { id: 'user-carla', email: 'carla@example.com' }
    renderPage()

    expect(
      await screen.findByText(
        t('invitation.otherAccount', { current: 'carla@example.com', email: preview.email }),
      ),
    ).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: t('invitation.accept') })).not.toBeInTheDocument()
  })

  it('keeps the link while the person signs in', async () => {
    const { user } = renderPage()

    await user.click(await screen.findByRole('button', { name: t('invitation.signInToAccept') }))

    expect(pendingInvitation()).toBe('tok-1')
    expect(await screen.findByText('Sign-in screen')).toBeInTheDocument()
  })

  it('keeps the link when the person signs in from the footer link too', async () => {
    const { user } = renderPage()

    await user.click(await screen.findByRole('link', { name: t('auth.login') }))

    expect(pendingInvitation()).toBe('tok-1')
    expect(await screen.findByText('Sign-in screen')).toBeInTheDocument()
  })

  it('creates the account with the password the invitee chose', async () => {
    api.invitations.acceptWithNewAccount.mockResolvedValue({ access_token: 'new-jwt', token_type: 'bearer' })
    const { user } = renderPage()

    await user.type(await screen.findByLabelText(t('auth.password')), 'chosen-by-me-1')
    await user.type(screen.getByLabelText(t('auth.confirmPassword')), 'chosen-by-me-1')
    await user.click(screen.getByRole('button', { name: t('invitation.createAccount') }))

    await waitFor(() =>
      expect(api.invitations.acceptWithNewAccount).toHaveBeenCalledWith(
        'tok-1',
        'chosen-by-me-1',
        expect.any(String),
      ),
    )
    expect(session.loginWithToken).toHaveBeenCalledWith('new-jwt')
    expect(await screen.findByText('Home screen')).toBeInTheDocument()
  })

  it('sends an address that already has an account to sign in', async () => {
    api.invitations.acceptWithNewAccount.mockRejectedValue({ response: { status: 409 } })
    const { user } = renderPage()

    await user.type(await screen.findByLabelText(t('auth.password')), 'chosen-by-me-1')
    await user.type(screen.getByLabelText(t('auth.confirmPassword')), 'chosen-by-me-1')
    await user.click(screen.getByRole('button', { name: t('invitation.createAccount') }))

    expect(await screen.findByText(t('invitation.accountExists'))).toBeInTheDocument()
    expect(session.loginWithToken).not.toHaveBeenCalled()
  })
})
