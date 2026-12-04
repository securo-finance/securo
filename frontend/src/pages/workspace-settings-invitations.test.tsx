import { screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import WorkspaceSettingsPage from '@/pages/workspace-settings'
import { renderWithProviders, t } from '@/test/utils'
import type { WorkspaceInvitation, WorkspaceMember } from '@/types'

const api = vi.hoisted(() => ({
  workspaces: {
    listMembers: vi.fn(),
    listInvitations: vi.fn(),
    revokeInvitation: vi.fn(),
    stats: vi.fn(),
    update: vi.fn(),
    archive: vi.fn(),
    invite: vi.fn(),
    removeMember: vi.fn(),
    changeRole: vi.fn(),
  },
  fiscal: { jurisdictions: vi.fn() },
  currencies: { list: vi.fn() },
  auth: { me: vi.fn() },
}))

vi.mock('@/lib/api', () => api)

vi.mock('@/contexts/workspace-context', () => ({
  useWorkspace: () => ({
    current: {
      id: 'ws-1',
      name: 'Family',
      kind: 'personal',
      default_currency: 'USD',
      created_by_user_id: 'user-ana',
      managed_by_user_id: null,
      status: 'active',
    },
    canManage: true,
    canWrite: true,
    workspaces: [],
    refresh: vi.fn(),
    switchWorkspace: vi.fn(),
  }),
}))

vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { id: 'user-ana' }, updateUser: vi.fn() }),
}))

vi.mock('@/hooks/use-quota', () => ({
  MY_QUOTAS_KEY: ['my-quotas'],
  useQuotaNotice: () => ({ quotas: undefined, handle: () => false, show: vi.fn() }),
}))
vi.mock('@/hooks/use-timezone', () => ({ useTimezones: () => ({ data: [] }) }))
vi.mock('@/hooks/use-feature-flags', () => ({
  useFeatureFlags: () => ({ pluginsEnabled: false, documentAiEnabled: false }),
}))
vi.mock('@/hooks/use-display-locale', () => ({ useDateLocale: () => 'en-US' }))

const ana: WorkspaceMember = {
  id: 'm-ana',
  user_id: 'user-ana',
  email: 'ana@example.com',
  display_name: null,
  role: 'owner',
  joined_at: '2026-11-01T00:00:00Z',
}

function invitation(overrides: Partial<WorkspaceInvitation> = {}): WorkspaceInvitation {
  return {
    id: 'inv-1',
    email: 'bruno@example.com',
    role: 'editor',
    created_at: '2026-11-30T00:00:00Z',
    expires_at: '2026-12-07T00:00:00Z',
    link: null,
    ...overrides,
  }
}

async function renderPage() {
  const view = renderWithProviders(<WorkspaceSettingsPage />)
  await screen.findByText(ana.email)
  return view
}

async function sendInvite(user: Awaited<ReturnType<typeof renderPage>>['user'], email: string) {
  await user.click(screen.getByRole('button', { name: t('workspace.addMember') }))
  await user.type(screen.getByLabelText(t('admin.users.email')), email)
  await user.click(screen.getByRole('button', { name: t('workspace.sendInvitation') }))
}

describe('WorkspaceSettingsPage invitations', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    api.workspaces.listMembers.mockResolvedValue([ana])
    api.workspaces.listInvitations.mockResolvedValue([])
    api.workspaces.stats.mockResolvedValue({ members: 1, accounts: 0, transactions: 0 })
    api.fiscal.jurisdictions.mockResolvedValue([])
    api.currencies.list.mockResolvedValue([])
  })

  it('invites by address alone, with no password for someone else', async () => {
    api.workspaces.invite.mockResolvedValue(invitation())
    const { user } = await renderPage()

    await user.click(screen.getByRole('button', { name: t('workspace.addMember') }))
    expect(screen.queryByLabelText(/password/i)).not.toBeInTheDocument()
    await user.type(screen.getByLabelText(t('admin.users.email')), 'bruno@example.com')
    await user.click(screen.getByRole('button', { name: t('workspace.sendInvitation') }))

    await waitFor(() =>
      expect(api.workspaces.invite).toHaveBeenCalledWith('ws-1', {
        email: 'bruno@example.com',
        role: 'editor',
      }),
    )
    await waitFor(() =>
      expect(screen.queryByRole('button', { name: t('workspace.sendInvitation') })).not.toBeInTheDocument(),
    )
  })

  it('shows the link to pass on when the server cannot send email', async () => {
    const link = 'https://securo.example/invitation?token=abc'
    api.workspaces.invite.mockResolvedValue(invitation({ link }))
    const { user } = await renderPage()

    await sendInvite(user, 'bruno@example.com')

    expect(await screen.findByDisplayValue(link)).toBeInTheDocument()
    expect(
      screen.getByText(t('workspace.invitationLinkHint', { email: 'bruno@example.com' })),
    ).toBeInTheDocument()
  })

  it('lists pending invitations and revokes one', async () => {
    api.workspaces.listInvitations.mockResolvedValueOnce([invitation()]).mockResolvedValue([])
    api.workspaces.revokeInvitation.mockResolvedValue(undefined)
    const { user } = await renderPage()

    expect(await screen.findByText('bruno@example.com')).toBeInTheDocument()
    expect(screen.getByText(t('workspace.pendingInvitations'))).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: t('workspace.revokeInvitation') }))

    await waitFor(() =>
      expect(api.workspaces.revokeInvitation).toHaveBeenCalledWith('ws-1', 'inv-1'),
    )
    // The list is read again and the revoked address leaves it.
    await waitFor(() => expect(screen.queryByText('bruno@example.com')).not.toBeInTheDocument())
    expect(api.workspaces.listInvitations).toHaveBeenCalledTimes(2)
  })
})
