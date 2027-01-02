/**
 * The phone header's buttons are 44 px touch targets (issue #2044): the icons keep
 * their size, and the header keeps its height. Below 768 px the search is a field.
 */
import { screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { AppLayout } from './app-layout'
import { renderWithProviders, t } from '@/test/utils'

const workspace = vi.hoisted(() => ({ id: 'synthetic', name: 'Synthetic workspace', kind: 'personal', role: 'owner' }))
const state = vi.hoisted(() => ({
  agentsEnabled: true,
  runs: [] as { run_id: string; activity: string; started_at: number }[],
  unread: [] as { conversation_id: string; agent_id: string; title: string; answered_at: string }[],
  chat: null as null | { open: boolean; returnFocusRef?: { current: HTMLElement | null } },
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
  useFeatureFlags: () => ({ isLoading: false, agentsEnabled: state.agentsEnabled, managedInstance: false }),
}))
vi.mock('@/lib/api', () => ({
  agents: {
    runs: { mine: async () => state.runs },
    conversations: { unread: async () => ({ items: state.unread }) },
  },
  auth: { oidcConfig: async () => ({ enabled: false, local_auth_enabled: true }) },
  admin: {
    defaultColors: async () => ({ light: null, dark: null }),
    numberFormat: async () => ({ format: 'auto' }),
  },
  accounts: { list: async () => [] },
  quotas: { mine: async () => ({ enforced: false, info_url: null, counters: [] }) },
  workspaces: { create: vi.fn() },
  info: { get: async () => ({ features: { agents: true, managed: false } }) },
  notifications: { list: async () => ({ items: [], total: 0, unread_count: 2 }) },
  // A plugin's notification shows its icon from the catalog.
  plugins: { catalog: async () => [] },
}))
vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }))
vi.mock('@/components/collection-selector', () => ({ CollectionSelector: () => null }))
vi.mock('@/components/global-chat-panel', () => ({
  GlobalChatPanel: (props: NonNullable<typeof state.chat>) => {
    state.chat = props
    return null
  },
}))
vi.mock('@/components/update-available-banner', () => ({ UpdateAvailableBanner: () => null }))
vi.mock('@/components/update-available-dialog', () => ({ UpdateAvailableDialog: () => null }))
vi.mock('@/components/backup-dialog', () => ({ BackupDialog: () => null }))

const BELL = t('notifications.unreadLabel', { number: 2 })

beforeEach(() => {
  state.agentsEnabled = true
  state.runs = []
  state.unread = []
  state.chat = null
})

afterEach(() => {
  vi.restoreAllMocks()
})

/** jsdom matches no media query: this makes the screen narrower than `md`. */
function onAPhone() {
  const matchMedia = window.matchMedia
  vi.spyOn(window, 'matchMedia').mockImplementation((query) => ({
    ...matchMedia(query),
    matches: query === '(width < 48rem)',
  }))
}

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
    await header.findByRole('button', { name: BELL }),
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

it('keeps the header height and pins the unread count to the bell icon', async () => {
  const header = mobileHeader()
  const badge = within(await header.findByRole('button', { name: BELL })).getByTestId('notification-unread-count')
  expect(badge.parentElement?.tagName).toBe('SPAN')
  expect(badge).toHaveClass('-end-2', '-top-2')
  const banner = screen.getAllByRole('banner').find((el) => el.classList.contains('lg:hidden'))
  expect(banner).toHaveClass('h-14')
})

it('puts a search field where the logo was, on a phone', async () => {
  onAPhone()
  const user = userEvent.setup()
  const header = mobileHeader()
  expect(header.queryByRole('link', { name: t('app.name') })).not.toBeInTheDocument()

  const search = header.getByRole('button', { name: t('cmdk.searchSecuro') })
  expect(search).toHaveClass('h-11')
  await user.click(search)
  await screen.findByRole('dialog', { name: t('cmdk.title') })
  await user.keyboard('{Escape}')

  await waitFor(() => expect(search).toHaveFocus())
})

it("gives the menu's search the same name on a phone", async () => {
  onAPhone()
  const user = userEvent.setup()
  const header = mobileHeader()
  await user.click(header.getByRole('button', { name: t('app.toggleMenu') }))

  const inMenu = within(screen.getByRole('complementary')).getByRole('button', { name: t('cmdk.searchSecuro') })
  expect(inMenu).toHaveTextContent(t('cmdk.searchSecuro'))
})

it('opens the chat from the menu, not the header, on a phone', async () => {
  onAPhone()
  const user = userEvent.setup()
  const header = mobileHeader()
  const title = t('agents.globalChat.title')
  expect(header.queryByRole('button', { name: new RegExp(t('agents.globalChat.openHint'), 'i') })).not.toBeInTheDocument()
  const menu = header.getByRole('button', { name: t('app.toggleMenu') })
  expect(header.queryByTestId('menu-agent-dot')).not.toBeInTheDocument()

  await user.click(menu)
  await user.click(within(screen.getByRole('complementary')).getByRole('button', { name: title }))

  expect(state.chat?.open).toBe(true)
  expect(menu).toHaveAttribute('aria-expanded', 'false')
  expect(state.chat?.returnFocusRef?.current).toBe(menu)
})

it("tells about what the agent has pending on the menu's button and on its item", async () => {
  onAPhone()
  state.runs = [{ run_id: 'r1', activity: 'writing', started_at: 0 }]
  state.unread = [{ conversation_id: 'c1', agent_id: 'a1', title: 'Synthetic question', answered_at: new Date().toISOString() }]
  const user = userEvent.setup()
  const header = mobileHeader()
  const status = `${t('agents.working.buttonBusy', { count: 1 })} · ${t('agents.unread.count', { count: 1 })}`

  const menu = await header.findByRole('button', { name: `${t('app.toggleMenu')} · ${status}` })
  expect(within(menu).getByTestId('menu-agent-dot')).toBeInTheDocument()
  await user.click(menu)

  const sidebar = within(screen.getByRole('complementary'))
  const item = sidebar.getByRole('button', { name: `${t('agents.globalChat.title')} · ${status}` })
  expect(within(item).getByTestId('agent-unread-count')).toHaveTextContent('1')
  // The number only: no list of the conversations, not even in a card on hover.
  await user.hover(item)
  expect(screen.queryByText('Synthetic question')).not.toBeInTheDocument()
})

it.each([
  { screenName: 'a phone without agents', phone: true, agentsEnabled: false },
  { screenName: 'a screen wider than a phone', phone: false, agentsEnabled: true },
])('has no agent item or dot in the menu on $screenName', async ({ phone, agentsEnabled }) => {
  if (phone) onAPhone()
  state.agentsEnabled = agentsEnabled
  state.unread = [{ conversation_id: 'c1', agent_id: 'a1', title: 'Synthetic question', answered_at: new Date().toISOString() }]
  const user = userEvent.setup()
  const header = mobileHeader()
  // The header's own agent button shows the answer has loaded.
  if (agentsEnabled) await header.findByTestId('agent-unread-count')

  expect(header.queryByTestId('menu-agent-dot')).not.toBeInTheDocument()
  await user.click(header.getByRole('button', { name: t('app.toggleMenu') }))

  const name = new RegExp(`^${t('agents.globalChat.title')}( ·|$)`)
  expect(within(screen.getByRole('complementary')).queryByRole('button', { name })).not.toBeInTheDocument()
})
