import { screen, within } from '@testing-library/react'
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

vi.mock('@/contexts/workspace-context', () => ({
  useWorkspace: () => ({
    current: {
      id: 'ws-1',
      name: 'Family',
      kind: 'personal',
      default_currency: 'USD',
      created_by_user_id: 'user-ana',
      managed_by_user_id: null,
    },
    canManage: true,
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
  email: 'seed-v1-bruno@example.com',
  display_name: null,
  role: 'editor',
  joined_at: '2026-11-01T00:00:00Z',
}

const carla: WorkspaceMember = {
  id: 'm-carla',
  user_id: 'user-carla',
  email: 'seed-v1-carla@example.com',
  display_name: 'Carla Souza',
  role: 'viewer',
  joined_at: '2026-11-01T00:00:00Z',
}

describe('WorkspaceSettingsPage members list', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    api.workspaces.listMembers.mockResolvedValue([bruno, carla])
    api.workspaces.stats.mockResolvedValue({ members: 2, accounts: 0, transactions: 0 })
    api.fiscal.jurisdictions.mockResolvedValue([])
    api.currencies.list.mockResolvedValue([])
  })

  // jsdom does no layout, so the phone width is read from the classes: the
  // member's text is cut only from `sm` up, and the role select and remove
  // button sit in a group that takes a whole line below that width.
  it('keeps the name and email readable on a phone and the controls on their own line', async () => {
    renderWithProviders(<WorkspaceSettingsPage />)

    await screen.findByText(bruno.email)
    for (const text of [bruno.email, carla.display_name!, carla.email]) {
      const classes = screen.getByText(text).className.split(/\s+/)
      expect(classes).not.toContain('truncate')
      expect(classes).toContain('sm:truncate')
    }

    const rows = screen.getAllByTestId('workspace-member')
    expect(rows).toHaveLength(2)

    for (const row of rows) {
      expect(row.className.split(/\s+/)).toEqual(expect.arrayContaining(['flex-wrap', 'sm:flex-nowrap']))
      const actions = within(row).getByTestId('workspace-member-actions')
      expect(actions.className.split(/\s+/)).toEqual(expect.arrayContaining(['w-full', 'sm:w-auto']))
      expect(within(actions).getByRole('combobox')).toBeInTheDocument()
      expect(within(actions).getByTitle(t('workspace.remove'))).toBeInTheDocument()
    }
  })
})
