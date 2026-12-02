import { screen } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import WorkspaceSettingsPage from '@/pages/workspace-settings'
import { renderWithProviders, t } from '@/test/utils'
import type { WorkspaceMember } from '@/types'

const api = vi.hoisted(() => ({
  workspaces: {
    listMembers: vi.fn(),
    stats: vi.fn(),
    update: vi.fn(),
    archive: vi.fn(),
    invite: vi.fn(),
    listInvitations: vi.fn().mockResolvedValue([]),
    revokeInvitation: vi.fn(),
    removeMember: vi.fn(),
    changeRole: vi.fn(),
  },
  fiscal: { jurisdictions: vi.fn() },
  currencies: { list: vi.fn() },
  auth: { me: vi.fn() },
}))

vi.mock('@/lib/api', () => api)

const workspace = vi.hoisted(() => ({
  status: 'active' as 'active' | 'suspended',
  canWrite: true,
}))

vi.mock('@/contexts/workspace-context', () => ({
  useWorkspace: () => ({
    current: {
      id: 'ws-1',
      name: 'Family',
      kind: 'personal',
      default_currency: 'USD',
      created_by_user_id: 'user-ana',
      managed_by_user_id: null,
      status: workspace.status,
    },
    canManage: true,
    canWrite: workspace.canWrite,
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
vi.mock('@/hooks/use-local-auth', () => ({ useLocalAuthEnabled: () => true }))
vi.mock('@/hooks/use-feature-flags', () => ({
  useFeatureFlags: () => ({ pluginsEnabled: false, documentAiEnabled: false }),
}))
vi.mock('@/hooks/use-display-locale', () => ({ useDateLocale: () => 'en-US' }))

const bruno: WorkspaceMember = {
  id: 'm-bruno',
  user_id: 'user-bruno',
  email: 'bruno@example.com',
  display_name: null,
  role: 'editor',
  joined_at: '2026-11-01T00:00:00Z',
}

async function renderPage() {
  renderWithProviders(<WorkspaceSettingsPage />)
  await screen.findByText(bruno.email)
}

describe('WorkspaceSettingsPage without write access', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    workspace.status = 'active'
    workspace.canWrite = true
    api.workspaces.listMembers.mockResolvedValue([bruno])
    api.workspaces.stats.mockResolvedValue({ members: 1, accounts: 0, transactions: 0 })
    api.fiscal.jurisdictions.mockResolvedValue([])
    api.currencies.list.mockResolvedValue([])
  })

  it('offers saving, inviting and role changes to an owner who can write', async () => {
    await renderPage()

    expect(screen.getByRole('button', { name: t('common.save') })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: t('workspace.addMember') })).toBeInTheDocument()
    expect(screen.getByRole('combobox', { name: '' })).toBeInTheDocument()
    expect(screen.getByLabelText(t('workspace.name'))).toBeEnabled()
  })

  it('hides saving, inviting and role changes in a suspended workspace', async () => {
    workspace.status = 'suspended'
    workspace.canWrite = false
    await renderPage()

    expect(screen.queryByRole('button', { name: t('common.save') })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: t('workspace.addMember') })).not.toBeInTheDocument()
    expect(screen.getByLabelText(t('workspace.name'))).toBeDisabled()
    // The role shows as a badge instead of a select the server would refuse.
    expect(screen.queryByRole('combobox', { name: '' })).not.toBeInTheDocument()
    expect(screen.getByText(t('workspace.roleEditor'))).toBeInTheDocument()
    // Removing a member and archiving stay: the server still allows them.
    expect(screen.getByTitle(t('workspace.remove'))).toBeInTheDocument()
    expect(screen.getByRole('button', { name: t('workspace.archive') })).toBeInTheDocument()
  })

  it('hides saving and inviting for an account being closed but keeps role changes', async () => {
    // A closing account (ADR 0059) can't write in an active workspace, yet may
    // still hand the workspace over to another owner.
    workspace.canWrite = false
    await renderPage()

    expect(screen.queryByRole('button', { name: t('common.save') })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: t('workspace.addMember') })).not.toBeInTheDocument()
    expect(screen.getByLabelText(t('workspace.name'))).toBeDisabled()
    expect(screen.getByRole('combobox', { name: '' })).toBeInTheDocument()
    expect(screen.getByTitle(t('workspace.remove'))).toBeInTheDocument()
  })
})
