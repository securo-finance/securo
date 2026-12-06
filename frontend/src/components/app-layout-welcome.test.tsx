/**
 * The first sign-in: an empty page with the conversation alone, then the app,
 * where the person chose to go, with the assistant's opening if it spoke.
 */
import { useEffect } from 'react'
import { screen } from '@testing-library/react'
import { Route, Routes, useLocation, useSearchParams } from 'react-router-dom'
import { beforeEach, expect, it, vi } from 'vitest'
import { AppLayout } from './app-layout'
import { renderWithProviders } from '@/test/utils'
import type { User } from '@/types'

const workspace = {
  id: 'synthetic', name: 'Synthetic workspace', kind: 'personal', role: 'owner',
  default_currency: 'USD', is_archived: false, created_by_user_id: 'u-1',
}
const state = vi.hoisted(() => ({ user: null as unknown as User }))
const updateUser = vi.hoisted(() => vi.fn())
const updateMe = vi.hoisted(() => vi.fn())

vi.mock('@/contexts/auth-context', async () => {
  const { useSyncExternalStore } = await import('react')
  const listeners = new Set<() => void>()
  const subscribe = (fn: () => void) => { listeners.add(fn); return () => listeners.delete(fn) }
  const setUser = (next: User) => { updateUser(next); state.user = next; listeners.forEach((fn) => fn()) }
  return {
    // One user for every caller that re-renders them all when saved, like the real context.
    useAuth: () => ({
      user: useSyncExternalStore(subscribe, () => state.user),
      logout: vi.fn(),
      updateUser: setUser,
    }),
  }
})
const loading = vi.hoisted(() => ({ value: false }))
vi.mock('@/contexts/workspace-context', () => ({
  useWorkspace: () => ({
    isLoading: loading.value,
    current: workspace,
    workspaces: [workspace],
    switchWorkspace: vi.fn(),
    refresh: vi.fn(),
    hasModule: () => false,
    canWrite: true,
  }),
}))
vi.mock('@/contexts/collection-filter-context', () => ({
  useCollectionFilter: () => ({ activeAccountIds: null }),
}))
vi.mock('@/lib/api', () => ({
  auth: { oidcConfig: async () => ({ enabled: false, local_auth_enabled: true }), updateMe },
  admin: {
    defaultColors: async () => ({ light: null, dark: null }),
    numberFormat: async () => ({ format: 'auto' }),
  },
  accounts: { list: async () => [] },
  quotas: { mine: async () => ({ enforced: false, info_url: null, counters: [] }) },
  workspaces: { create: vi.fn() },
  info: { get: async () => ({ features: {} }) },
}))
vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }))
vi.mock('@/components/collection-selector', () => ({ CollectionSelector: () => null }))
vi.mock('@/components/command-palette', () => ({ CommandPalette: () => null }))
vi.mock('@/components/notification-bell', () => ({ NotificationBell: () => null }))
vi.mock('@/components/global-chat-panel', () => ({ GlobalChatPanel: () => null }))
vi.mock('@/components/update-available-banner', () => ({ UpdateAvailableBanner: () => null }))
vi.mock('@/components/update-available-dialog', () => ({ UpdateAvailableDialog: () => null }))
vi.mock('@/components/backup-dialog', () => ({ BackupDialog: () => null }))
// The conversation is covered on its own; here it only ends.
vi.mock('@/components/onboarding-conversation', async () => {
  const { useAuth } = await import('@/contexts/auth-context')
  return {
    OnboardingConversation: ({ onLeaving, onDone }: { onLeaving: (r: unknown) => void; onDone: (r: unknown) => void }) => {
      const { user, updateUser } = useAuth()
      return (
        <div role="dialog" aria-label="First-run conversation">
          {/* Like the real one: the account is saved as done before the last requests. */}
          <button onClick={() => updateUser({ ...user!, preferences: { ...user!.preferences, first_access_confirmed: true, onboarding_completed: true } })}>
            Save
          </button>
          <button onClick={() => onLeaving({ destination: 'import' })}>Leave</button>
          <button onClick={() => { onLeaving({ destination: 'import' }); onDone({ destination: 'import' }) }}>Finish</button>
          <button onClick={() => onLeaving({ destination: 'accounts' })}>Leave for the bank</button>
          <button onClick={() => { onLeaving({ destination: 'accounts' }); onDone({ destination: 'accounts' }) }}>Finish at the bank</button>
        </div>
      )
    },
  }
})

beforeEach(() => {
  vi.clearAllMocks()
  loading.value = false
  localStorage.clear()
  localStorage.setItem('token', 'jwt')
  state.user = {
    id: 'u-1', email: 'synthetic@example.com', is_active: true, is_superuser: false,
    is_verified: true, is_2fa_enabled: false, preferences: { language: 'en' },
  }
  updateMe.mockImplementation(async (body: Partial<User>) => ({ ...state.user, ...body }))
})

function renderShell() {
  return renderWithProviders(
    <Routes>
      <Route element={<AppLayout />}>
        <Route path="/" element={<p>Dashboard page</p>} />
        <Route path="/import" element={<p>Import page</p>} />
      </Route>
    </Routes>,
    { route: '/' },
  )
}

it('starts on an empty page with the conversation, then opens the app where the person chose', async () => {
  const { user } = renderShell()

  expect(await screen.findByRole('dialog', { name: 'First-run conversation' })).toBeInTheDocument()
  // Nothing of the app behind it: no sidebar, no page.
  expect(screen.queryByText('Dashboard page')).not.toBeInTheDocument()
  expect(screen.queryByRole('button', { name: /Synthetic workspace/ })).not.toBeInTheDocument()

  await user.click(screen.getByRole('button', { name: 'Finish' }))

  expect(await screen.findByText('Import page')).toBeInTheDocument()
  expect(screen.queryByRole('dialog', { name: 'First-run conversation' })).not.toBeInTheDocument()
})

/** Like the dashboard: keeps its filters in the address as soon as it mounts. */
function DashboardSyncingUrl() {
  const [, setSearchParams] = useSearchParams()
  useEffect(() => setSearchParams({}, { replace: true }), [setSearchParams])
  return <p>Dashboard page</p>
}

function AccountsPage() {
  const connectBank = (useLocation().state as { connectBank?: boolean } | null)?.connectBank
  return <p>{connectBank ? 'Accounts page, connecting a bank' : 'Accounts page'}</p>
}

it.each(['Leave for the bank', 'Finish at the bank'])(
  'opens the bank connection on the accounts page, not the dashboard behind the conversation (%s)',
  async (button) => {
    const { user } = renderWithProviders(
      <Routes>
        <Route element={<AppLayout />}>
          <Route path="/" element={<DashboardSyncingUrl />} />
          <Route path="/accounts" element={<AccountsPage />} />
        </Route>
      </Routes>,
      { route: '/' },
    )

    await user.click(await screen.findByRole('button', { name: button }))

    expect(await screen.findByText('Accounts page, connecting a bank')).toBeInTheDocument()
    expect(screen.queryByText('Dashboard page')).not.toBeInTheDocument()
  },
)

it('keeps the tour for an account that confirmed its first access before the conversation existed', async () => {
  state.user = { ...state.user, preferences: { language: 'en', first_access_confirmed: true } }
  renderShell()

  expect(await screen.findByRole('button', { name: 'Skip tour' })).toBeInTheDocument()
  expect(screen.queryByRole('dialog', { name: 'First-run conversation' })).not.toBeInTheDocument()
})

it('keeps the conversation on screen after the account is saved as done, until it calls back', async () => {
  const { user } = renderShell()

  await user.click(await screen.findByRole('button', { name: 'Save' }))

  expect(screen.getByRole('dialog', { name: 'First-run conversation' })).toBeInTheDocument()
  expect(screen.queryByText('Dashboard page')).not.toBeInTheDocument()
  await user.click(screen.getByRole('button', { name: 'Finish' }))
  expect(await screen.findByText('Import page')).toBeInTheDocument()
})

it('shows the app behind the conversation while it hands over, without remounting it', async () => {
  const { user } = renderShell()

  const before = await screen.findByRole('dialog', { name: 'First-run conversation' })
  await user.click(screen.getByRole('button', { name: 'Leave' }))

  expect(await screen.findByText('Import page')).toBeInTheDocument()
  // The same conversation, still on top while it moves.
  expect(screen.getByRole('dialog', { name: 'First-run conversation' })).toBe(before)
})

it('still opens for a new account on a browser where someone else already went through it', async () => {
  localStorage.setItem('onboarding_completed', 'true')
  localStorage.setItem('onboarding_completed:someone-else', 'true')
  renderShell()

  expect(await screen.findByRole('dialog', { name: 'First-run conversation' })).toBeInTheDocument()
})

it('waits for the workspace list before the conversation starts', async () => {
  loading.value = true
  const { rerender } = renderShell()

  expect(screen.queryByRole('dialog', { name: 'First-run conversation' })).not.toBeInTheDocument()
  expect(screen.queryByText('Dashboard page')).not.toBeInTheDocument()
  loading.value = false
  rerender(
    <Routes>
      <Route element={<AppLayout />}>
        <Route path="/" element={<p>Dashboard page</p>} />
      </Route>
    </Routes>,
  )
  expect(await screen.findByRole('dialog', { name: 'First-run conversation' })).toBeInTheDocument()
})

it('keeps the same conversation when the workspace list reloads after it started', async () => {
  const shell = () => (
    <Routes>
      <Route element={<AppLayout />}>
        <Route path="/" element={<p>Dashboard page</p>} />
      </Route>
    </Routes>
  )
  const { rerender } = renderShell()
  const started = await screen.findByRole('dialog', { name: 'First-run conversation' })

  // A business opened by the answers reloads the list.
  loading.value = true
  rerender(shell())
  expect(screen.getByRole('dialog', { name: 'First-run conversation' })).toBe(started)
  loading.value = false
  rerender(shell())
  expect(screen.getByRole('dialog', { name: 'First-run conversation' })).toBe(started)
})
