/**
 * A page whose code is still loading waits inside the shell: the shell
 * mounts, and starts its own requests, without waiting for the page.
 */
import { lazy } from 'react'
import { screen, waitFor } from '@testing-library/react'
import { Route, Routes } from 'react-router-dom'
import { expect, it, vi } from 'vitest'
import { AppLayout } from './app-layout'
import { renderWithProviders, t } from '@/test/utils'

const api = vi.hoisted(() => ({
  infoGet: vi.fn(async () => ({ features: {} })),
}))

const workspace = { id: 'synthetic', name: 'Synthetic workspace', kind: 'personal', role: 'owner' }

vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({
    user: { email: 'synthetic@example.com', is_superuser: false, preferences: { onboarding_completed: true } },
    logout: vi.fn(),
    updateUser: vi.fn(),
  }),
}))
vi.mock('@/contexts/workspace-context', () => ({
  useWorkspace: () => ({
    current: workspace,
    workspaces: [workspace],
    switchWorkspace: vi.fn(),
    refresh: vi.fn(),
    hasModule: () => false,
    canWrite: true,
    isLoading: false,
  }),
}))
vi.mock('@/contexts/collection-filter-context', () => ({
  useCollectionFilter: () => ({ activeAccountIds: null }),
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
  info: { get: api.infoGet },
}))
vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }))
vi.mock('@/components/collection-selector', () => ({ CollectionSelector: () => null }))
vi.mock('@/components/command-palette', () => ({ CommandPalette: () => null }))
vi.mock('@/components/notification-bell', () => ({ NotificationBell: () => null }))
vi.mock('@/components/global-chat-panel', () => ({ GlobalChatPanel: () => null }))
vi.mock('@/components/update-available-banner', () => ({ UpdateAvailableBanner: () => null }))
vi.mock('@/components/update-available-dialog', () => ({ UpdateAvailableDialog: () => null }))
vi.mock('@/components/backup-dialog', () => ({ BackupDialog: () => null }))

it('mounts the shell and asks for its data while the page code is still loading', async () => {
  // A page whose code never arrives during the test.
  const NeverLoadedPage = lazy(() => new Promise<{ default: React.ComponentType }>(() => {}))

  renderWithProviders(
    <Routes>
      <Route element={<AppLayout />}>
        <Route path="/" element={<NeverLoadedPage />} />
      </Route>
    </Routes>,
    { route: '/' },
  )

  expect(await screen.findByRole('button', { name: t('app.toggleMenu') })).toBeInTheDocument()
  await waitFor(() => expect(api.infoGet).toHaveBeenCalled())
})
