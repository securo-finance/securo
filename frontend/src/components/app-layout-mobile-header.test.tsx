/**
 * The phone header's buttons are 44 px touch targets (issue #2044): the icons keep
 * their size, and the header keeps its height.
 */
import { screen, within } from '@testing-library/react'
import { expect, it, vi } from 'vitest'
import { AppLayout } from './app-layout'
import { renderWithProviders, t } from '@/test/utils'

const workspace = vi.hoisted(() => ({ id: 'synthetic', name: 'Synthetic workspace', kind: 'personal', role: 'owner' }))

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
vi.mock('@/hooks/use-feature-flags', () => ({
  useFeatureFlags: () => ({ isLoading: false, agentsEnabled: true, managedInstance: false }),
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
  info: { get: async () => ({ features: { agents: true, managed: false } }) },
}))
vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }))
vi.mock('@/components/collection-selector', () => ({ CollectionSelector: () => null }))
vi.mock('@/components/command-palette', () => ({ CommandPalette: () => null }))
vi.mock('@/components/notification-bell', () => ({
  NotificationBell: ({ className, badgeOnIcon }: { className?: string; badgeOnIcon?: boolean }) => (
    <button type="button" aria-label="Notifications" className={className} data-badge-on-icon={String(!!badgeOnIcon)} />
  ),
}))
vi.mock('@/components/global-chat-panel', () => ({ GlobalChatPanel: () => null }))
vi.mock('@/components/update-available-banner', () => ({ UpdateAvailableBanner: () => null }))
vi.mock('@/components/update-available-dialog', () => ({ UpdateAvailableDialog: () => null }))
vi.mock('@/components/backup-dialog', () => ({ BackupDialog: () => null }))

function mobileHeader() {
  renderWithProviders(<AppLayout />)
  // The phone header is the banner hidden from the large breakpoint up.
  const header = screen.getAllByRole('banner').find((el) => el.classList.contains('lg:hidden'))
  if (!header) throw new Error('mobile header not rendered')
  return within(header)
}

it('gives every phone header button a 44 px touch target', async () => {
  const header = mobileHeader()
  const buttons = [
    header.getByRole('button', { name: t('app.toggleMenu') }),
    header.getByRole('button', { name: t('cmdk.triggerAria') }),
    header.getByRole('button', { name: 'Notifications' }),
    header.getByRole('button', { name: t('privacy.hide') }),
    await header.findByRole('button', { name: t('common.userMenu') }),
  ]
  for (const button of buttons) {
    expect(button).toHaveClass('size-11')
    expect(button).not.toHaveClass('p-1')
  }
})

it('keeps the icons at their size inside the larger targets', () => {
  const header = mobileHeader()
  const menuIcon = header.getByRole('button', { name: t('app.toggleMenu') }).querySelector('svg')
  const searchIcon = header.getByRole('button', { name: t('cmdk.triggerAria') }).querySelector('svg')
  expect(menuIcon).toHaveAttribute('width', '20')
  expect(searchIcon).toHaveAttribute('width', '18')
})

it('keeps the header height and pins the unread count to the bell icon', () => {
  const header = mobileHeader()
  expect(header.getByRole('button', { name: 'Notifications' })).toHaveAttribute('data-badge-on-icon', 'true')
  const banner = screen.getAllByRole('banner').find((el) => el.classList.contains('lg:hidden'))
  expect(banner).toHaveClass('h-14')
})

it("hides the app's name on a narrow phone when the assistant's button takes its room", () => {
  const header = mobileHeader()
  const home = header.getByRole('link', { name: t('app.name') })
  expect(within(home).getByText(t('app.name'))).toHaveClass('max-[24rem]:hidden')
})
