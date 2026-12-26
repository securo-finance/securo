/**
 * On a managed instance the agents pages send home asking for the chat
 * (ADR 0064): the layout opens it with the workspace's assistant, once.
 */
import { screen } from '@testing-library/react'
import { Route, Routes } from 'react-router-dom'
import { beforeEach, expect, it, vi } from 'vitest'
import { AgentsRoute } from './agents-route'
import { AppLayout } from './app-layout'
import { renderWithProviders } from '@/test/utils'

const state = vi.hoisted(() => ({
  canWrite: true,
  workspace: { id: 'synthetic', name: 'Synthetic workspace', kind: 'personal', role: 'owner' },
}))

vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({
    user: { email: 'synthetic@example.com', is_superuser: false, preferences: { onboarding_completed: true } },
    logout: vi.fn(),
    updateUser: vi.fn(),
  }),
}))
vi.mock('@/contexts/workspace-context', () => ({
  useWorkspace: () => ({
    current: state.workspace,
    workspaces: [state.workspace],
    switchWorkspace: vi.fn(),
    refresh: vi.fn(),
    hasModule: () => false,
    canWrite: state.canWrite,
    isLoading: false,
  }),
}))
vi.mock('@/contexts/collection-filter-context', () => ({
  useCollectionFilter: () => ({ activeAccountIds: null }),
}))
vi.mock('@/hooks/use-feature-flags', () => ({
  useFeatureFlags: () => ({ isLoading: false, agentsEnabled: true, managedInstance: true }),
}))
vi.mock('@/lib/api', () => ({
  auth: { oidcConfig: async () => ({ enabled: false, local_auth_enabled: true }) },
  admin: {
    defaultColors: async () => ({ light: null, dark: null }),
    numberFormat: async () => ({ format: 'auto' }),
  },
  accounts: { list: async () => [] },
  quotas: { mine: async () => ({ enforced: false, info_url: null, counters: [] }) },
  workspaces: { create: vi.fn() },
  info: { get: async () => ({ features: { agents: true, managed: true } }) },
}))
vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }))
vi.mock('@/components/collection-selector', () => ({ CollectionSelector: () => null }))
vi.mock('@/components/command-palette', () => ({ CommandPalette: () => null }))
vi.mock('@/components/notification-bell', () => ({ NotificationBell: () => null }))
vi.mock('@/components/global-chat-panel', () => ({
  GlobalChatPanel: ({ open }: { open: boolean }) => (open ? <div>assistant chat</div> : null),
}))
vi.mock('@/components/update-available-banner', () => ({ UpdateAvailableBanner: () => null }))
vi.mock('@/components/update-available-dialog', () => ({ UpdateAvailableDialog: () => null }))
vi.mock('@/components/backup-dialog', () => ({ BackupDialog: () => null }))

function renderFromAgentsPage() {
  return renderWithProviders(
    <Routes>
      <Route path="/" element={<AppLayout />}>
        <Route index element={<h1>Dashboard content</h1>} />
      </Route>
      <Route path="/agents" element={<AgentsRoute><div>agents page</div></AgentsRoute>} />
    </Routes>,
    { route: '/agents' },
  )
}

beforeEach(() => {
  state.canWrite = true
})

it('opens the chat with the assistant when the agents page is asked for', async () => {
  renderFromAgentsPage()

  expect(await screen.findByText('assistant chat')).toBeInTheDocument()
  expect(screen.queryByText('agents page')).not.toBeInTheDocument()
})

it('lands home without the chat for someone who cannot use it', async () => {
  state.canWrite = false
  renderFromAgentsPage()

  expect(await screen.findByRole('heading', { name: 'Dashboard content' })).toBeInTheDocument()
  expect(screen.queryByText('assistant chat')).not.toBeInTheDocument()
  expect(screen.queryByText('agents page')).not.toBeInTheDocument()
})
