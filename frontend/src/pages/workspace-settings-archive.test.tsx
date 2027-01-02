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
    removeMember: vi.fn(),
    changeRole: vi.fn(),
  },
  fiscal: { jurisdictions: vi.fn() },
  currencies: { list: vi.fn() },
  auth: { me: vi.fn() },
}))

vi.mock('@/lib/api', () => api)

const state = vi.hoisted(() => ({
  status: 'active' as 'active' | 'suspended',
  closingOn: null as string | null,
  monthDay: null as number | null,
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
      status: state.status,
      financial_month_mode: state.monthDay === null ? null : 'fixed_day',
      financial_month_day: state.monthDay,
    },
    canManage: true,
    canWrite: state.status !== 'suspended' && !state.closingOn,
    workspaces: [],
    refresh: vi.fn(),
    switchWorkspace: vi.fn(),
  }),
}))

vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { id: 'user-ana', closing_on: state.closingOn }, updateUser: vi.fn() }),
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

describe('WorkspaceSettingsPage archive action', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    state.status = 'active'
    state.closingOn = null
    api.workspaces.listMembers.mockResolvedValue([bruno])
    api.workspaces.stats.mockResolvedValue({ members: 1, accounts: 0, transactions: 0 })
    api.fiscal.jurisdictions.mockResolvedValue([])
    api.currencies.list.mockResolvedValue([])
  })

  it('offers archiving to an owner', async () => {
    await renderPage()

    expect(screen.getByRole('button', { name: t('workspace.archive') })).toBeInTheDocument()
  })

  it('keeps archiving in a suspended workspace, which the server allows', async () => {
    state.status = 'suspended'
    await renderPage()

    expect(screen.getByRole('button', { name: t('workspace.archive') })).toBeInTheDocument()
  })

  it('hides archiving while the account is being closed, which the server refuses', async () => {
    state.closingOn = '2026-12-31'
    await renderPage()

    expect(screen.queryByRole('button', { name: t('workspace.archive') })).not.toBeInTheDocument()
    // Removing a member stays: it is how the person settles a workspace.
    expect(screen.getByTitle(t('workspace.remove'))).toBeInTheDocument()
  })
})

describe('WorkspaceSettingsPage with a rule saved elsewhere', () => {
  it('keeps what is being typed in the other fields', async () => {
    vi.clearAllMocks()
    state.status = 'active'
    state.closingOn = null
    state.monthDay = null
    api.workspaces.listMembers.mockResolvedValue([bruno])
    api.workspaces.stats.mockResolvedValue({ members: 1, accounts: 0, transactions: 0 })
    api.fiscal.jurisdictions.mockResolvedValue([])
    api.currencies.list.mockResolvedValue([])
    const { user, rerender } = renderWithProviders(<WorkspaceSettingsPage />)
    await screen.findByText(bruno.email)
    const name = screen.getByDisplayValue('Family')
    await user.type(name, ' budget')

    state.monthDay = 21
    rerender(<WorkspaceSettingsPage />)

    expect(name).toHaveValue('Family budget')
    state.monthDay = null
  })
})
