import { screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import { DOCS_URL, WorkspaceSwitcher } from '@/components/workspace-switcher'
import { AssistantContext } from '@/contexts/assistant-context'
import { renderWithProviders, t } from '@/test/utils'

const WORKSPACE = {
  id: 'ws-1',
  name: 'Personal',
  kind: 'personal',
  is_archived: false,
  icon: 'briefcase',
  color: '#6366F1',
  role: 'owner',
}

vi.mock('@/contexts/workspace-context', () => ({
  useWorkspace: () => ({
    current: WORKSPACE,
    workspaces: [WORKSPACE],
    switchWorkspace: vi.fn(),
    refresh: vi.fn(),
  }),
}))

const account = vi.hoisted(() => ({
  email: 'someone@example.com',
  isHolder: false,
  closingOn: null as string | null,
}))
vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({
    user: {
      id: 'user-1',
      email: account.email,
      is_superuser: false,
      is_2fa_enabled: false,
      is_account_holder: account.isHolder,
      closing_on: account.closingOn,
    },
    logout: vi.fn(),
  }),
}))

const flags = vi.hoisted(() => ({
  pluginsEnabled: false,
  managedInstance: false,
  accountManagementUrl: null as string | null,
}))
vi.mock('@/hooks/use-feature-flags', () => ({
  useFeatureFlags: () => ({
    isLoading: false,
    agentsEnabled: false,
    pluginsEnabled: flags.pluginsEnabled,
    managedInstance: flags.managedInstance,
    accountManagementUrl: flags.accountManagementUrl,
  }),
}))

const navigate = vi.hoisted(() => vi.fn())
vi.mock('react-router-dom', async (importOriginal) => ({
  ...(await importOriginal<typeof import('react-router-dom')>()),
  useNavigate: () => navigate,
}))

const api = vi.hoisted(() => ({ mine: vi.fn(), create: vi.fn(), toastError: vi.fn() }))
vi.mock('@/lib/api', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/api')>()),
  quotas: { mine: api.mine },
  workspaces: { create: api.create },
}))
vi.mock('sonner', () => ({ toast: { error: api.toastError, success: vi.fn() } }))

const NO_LIMITS = { enforced: false, info_url: null, counters: [] }

beforeEach(() => {
  api.mine.mockResolvedValue(NO_LIMITS)
})

afterEach(() => {
  vi.restoreAllMocks()
  vi.resetAllMocks()
  navigate.mockReset()
  flags.pluginsEnabled = false
  flags.managedInstance = false
  flags.accountManagementUrl = null
  account.email = 'someone@example.com'
  account.isHolder = false
  account.closingOn = null
})

function renderSwitcher(
  onUsageLimits = vi.fn(),
  handlers: { onBackup?: () => void; onAccessLog?: () => void; onAccessTokens?: () => void } = {},
) {
  return renderWithProviders(
    <WorkspaceSwitcher
      onChangePassword={vi.fn()}
      onTwoFactor={vi.fn()}
      onPasskeys={vi.fn()}
      onAccessTokens={handlers.onAccessTokens ?? vi.fn()}
      onBackup={handlers.onBackup ?? vi.fn()}
      onAccessLog={handlers.onAccessLog ?? vi.fn()}
      onUsageLimits={onUsageLimits}
      onUpdateAvailable={vi.fn()}
      agentsEnabled={false}
      localAuthEnabled
    />,
  )
}

async function openCreateDialog(user: ReturnType<typeof userEvent.setup>) {
  await user.click(screen.getByRole('button', { name: /Personal/ }))
  await user.click(await screen.findByRole('menuitem', { name: t('workspace.create') }))
  await user.type(await screen.findByLabelText(t('common.name')), 'Side project')
}

it('lists the usage limits in the account menu only when the account has some', async () => {
  const onUsageLimits = vi.fn()
  api.mine.mockResolvedValue({
    enforced: true,
    info_url: null,
    counters: [{ counter: 'max_bank_connections', current: 1, maximum: 3 }],
  })
  const user = userEvent.setup()
  renderSwitcher(onUsageLimits)

  await waitFor(() => expect(api.mine).toHaveBeenCalled())
  await user.click(screen.getByRole('button', { name: /Personal/ }))
  await user.click(await screen.findByRole('menuitem', { name: t('quota.menu') }))

  expect(onUsageLimits).toHaveBeenCalled()
})

it('leaves the usage limits out of the account menu without limits', async () => {
  const user = userEvent.setup()
  renderSwitcher()

  await waitFor(() => expect(api.mine).toHaveBeenCalled())
  await user.click(screen.getByRole('button', { name: /Personal/ }))
  await screen.findByRole('menuitem', { name: t('nav.documentation') })

  expect(screen.queryByRole('menuitem', { name: t('quota.menu') })).not.toBeInTheDocument()
})

it('says which limit filled when the new workspace is refused', async () => {
  api.create.mockRejectedValue({
    isAxiosError: true,
    response: {
      status: 403,
      data: { detail: { code: 'quota_exceeded', counter: 'max_business_workspaces', current: 1, maximum: 1, message: 'x' } },
    },
  })
  const user = userEvent.setup()
  renderSwitcher()

  await openCreateDialog(user)
  await user.click(screen.getByRole('button', { name: t('common.create') }))

  await waitFor(() =>
    expect(api.toastError).toHaveBeenCalledWith(
      t('quota.reached.max_business_workspaces', { maximum: 1, count: 1 }),
      undefined,
    ),
  )
})

it('stops before the attempt when the chosen kind is already full', async () => {
  api.mine.mockResolvedValue({
    enforced: true,
    info_url: null,
    counters: [{ counter: 'max_personal_workspaces', current: 1, maximum: 1 }],
  })
  const user = userEvent.setup()
  renderSwitcher()

  await waitFor(() => expect(api.mine).toHaveBeenCalled())
  await openCreateDialog(user)

  expect(await screen.findByRole('alert')).toHaveTextContent(
    t('quota.reached.max_personal_workspaces', { maximum: 1, count: 1 }),
  )
  expect(screen.queryByRole('link', { name: t('quota.learnMore') })).not.toBeInTheDocument()
  expect(screen.getByRole('button', { name: t('common.create') })).toBeDisabled()

  // The other kind still has room.
  await user.click(screen.getByRole('button', { name: t('workspace.kindBusiness') }))
  expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  expect(screen.getByRole('button', { name: t('common.create') })).toBeEnabled()
  expect(api.create).not.toHaveBeenCalled()
})

it('leaves New workspace out of the menu while the account is being closed', async () => {
  account.closingOn = '2026-12-31'
  const user = userEvent.setup()
  renderSwitcher()

  await user.click(screen.getByRole('button', { name: /Personal/ }))
  await screen.findByRole('menuitem', { name: t('workspace.settingsMenu') })

  expect(screen.queryByRole('menuitem', { name: t('workspace.create') })).not.toBeInTheDocument()
})

it('opens the help documentation in a new tab from the account menu', async () => {
  const open = vi.spyOn(window, 'open').mockImplementation(() => null)
  const user = userEvent.setup()
  renderSwitcher()

  await user.click(screen.getByRole('button', { name: /Personal/ }))
  await user.click(await screen.findByRole('menuitem', { name: t('nav.documentation') }))

  expect(open).toHaveBeenCalledWith(DOCS_URL, '_blank', 'noopener,noreferrer')
})

it('opens the plugin catalog from the account menu when plugins are on', async () => {
  flags.pluginsEnabled = true
  const user = userEvent.setup()
  renderSwitcher()

  await user.click(screen.getByRole('button', { name: /Personal/ }))
  await user.click(await screen.findByRole('menuitem', { name: t('plugins.title') }))

  expect(navigate).toHaveBeenCalledWith('/plugins')
})

it('leaves plugins out of the account menu when they are off', async () => {
  const user = userEvent.setup()
  renderSwitcher()

  await user.click(screen.getByRole('button', { name: /Personal/ }))
  await screen.findByRole('menuitem', { name: t('nav.documentation') })

  expect(screen.queryByRole('menuitem', { name: t('plugins.title') })).not.toBeInTheDocument()
})

it('keeps the self-hosted account menu flat, with updates and the documentation', async () => {
  const user = userEvent.setup()
  renderSwitcher()

  await user.click(screen.getByRole('button', { name: /Personal/ }))
  await screen.findByRole('menuitem', { name: t('nav.documentation') })

  for (const key of [
    'update.menuItem',
    'backup.button',
    'accessLog.title',
    'auth.changePassword',
    'auth.twoFactorTitle',
    'auth.passkeysTitle',
  ]) {
    expect(screen.getByRole('menuitem', { name: t(key) })).toBeInTheDocument()
  }
  expect(screen.queryByRole('menuitem', { name: t('auth.securityAndPrivacy') })).not.toBeInTheDocument()
  expect(screen.queryByRole('menuitem', { name: t('backup.exportMyData') })).not.toBeInTheDocument()
})

it('leaves updates and the server documentation out on a hosted instance', async () => {
  flags.managedInstance = true
  const user = userEvent.setup()
  renderSwitcher()

  await user.click(screen.getByRole('button', { name: /Personal/ }))
  await screen.findByRole('menuitem', { name: t('backup.exportMyData') })

  expect(screen.queryByRole('menuitem', { name: t('update.menuItem') })).not.toBeInTheDocument()
  expect(screen.queryByRole('menuitem', { name: t('nav.documentation') })).not.toBeInTheDocument()
  expect(screen.queryByRole('menuitem', { name: t('backup.button') })).not.toBeInTheDocument()
})

it('offers the backup as the customer data export on a hosted instance', async () => {
  flags.managedInstance = true
  const onBackup = vi.fn()
  const user = userEvent.setup()
  renderSwitcher(vi.fn(), { onBackup })

  await user.click(screen.getByRole('button', { name: /Personal/ }))
  await user.click(await screen.findByRole('menuitem', { name: t('backup.exportMyData') }))

  expect(onBackup).toHaveBeenCalled()
})

it('groups sign-in and the access log under security and privacy on a hosted instance', async () => {
  flags.managedInstance = true
  const onAccessLog = vi.fn()
  const user = userEvent.setup()
  renderSwitcher(vi.fn(), { onAccessLog })

  await user.click(screen.getByRole('button', { name: /Personal/ }))
  const security = await screen.findByRole('menuitem', { name: t('auth.securityAndPrivacy') })
  // Out of the main menu until the area opens.
  for (const key of ['accessLog.title', 'auth.changePassword', 'auth.twoFactorTitle', 'auth.passkeysTitle']) {
    expect(screen.queryByRole('menuitem', { name: t(key) })).not.toBeInTheDocument()
  }

  await user.click(security)
  for (const key of ['auth.changePassword', 'auth.twoFactorTitle', 'auth.passkeysTitle']) {
    expect(await screen.findByRole('menuitem', { name: t(key) })).toBeInTheDocument()
  }
  // jsdom has no layout, so the pointer leaving the trigger closes the
  // sub-menu before a click lands; pick the entry from the keyboard instead.
  screen.getByRole('menuitem', { name: t('accessLog.title') }).focus()
  await user.keyboard('{Enter}')

  expect(onAccessLog).toHaveBeenCalled()
})

it('opens the access tokens from the account menu', async () => {
  const onAccessTokens = vi.fn()
  const user = userEvent.setup()
  renderSwitcher(vi.fn(), { onAccessTokens })

  await user.click(screen.getByRole('button', { name: /Personal/ }))
  await user.click(await screen.findByRole('menuitem', { name: t('accessTokens.title') }))

  expect(onAccessTokens).toHaveBeenCalled()
})

it('lists the access tokens under security and privacy on a hosted instance', async () => {
  flags.managedInstance = true
  const onAccessTokens = vi.fn()
  const user = userEvent.setup()
  renderSwitcher(vi.fn(), { onAccessTokens })

  await user.click(screen.getByRole('button', { name: /Personal/ }))
  const security = await screen.findByRole('menuitem', { name: t('auth.securityAndPrivacy') })
  expect(screen.queryByRole('menuitem', { name: t('accessTokens.title') })).not.toBeInTheDocument()

  await user.click(security)
  // Picked from the keyboard for the same jsdom reason as the access log.
  ;(await screen.findByRole('menuitem', { name: t('accessTokens.title') })).focus()
  await user.keyboard('{Enter}')

  expect(onAccessTokens).toHaveBeenCalled()
})

async function openMenuOnExportItem() {
  const user = userEvent.setup()
  renderSwitcher()
  await user.click(screen.getByRole('button', { name: /Personal/ }))
  // The export entry is on every menu, so its presence says the menu is open.
  await screen.findByRole('menuitem', {
    name: t(flags.managedInstance ? 'backup.exportMyData' : 'backup.button'),
  })
}

it('links the account holder to their subscription with their email on a hosted instance', async () => {
  flags.managedInstance = true
  flags.accountManagementUrl = 'https://example.com/account'
  account.isHolder = true
  account.email = 'some+one@example.com'

  await openMenuOnExportItem()

  const link = screen.getByRole('menuitem', { name: t('nav.mySubscription') })
  expect(link).toHaveAttribute('href', 'https://example.com/account?email=some%2Bone%40example.com')
  expect(link).toHaveAttribute('target', '_blank')
  expect(link).toHaveAttribute('rel', 'noopener noreferrer')
})

it('keeps a query the operator put on the subscription page', async () => {
  flags.managedInstance = true
  flags.accountManagementUrl = 'https://example.com/account?lang=pt'
  account.isHolder = true

  await openMenuOnExportItem()

  expect(screen.getByRole('menuitem', { name: t('nav.mySubscription') })).toHaveAttribute(
    'href',
    'https://example.com/account?lang=pt&email=someone%40example.com',
  )
})

it('leaves the menu whole when the subscription page is not a valid address', async () => {
  flags.managedInstance = true
  flags.accountManagementUrl = 'https://[::1'
  account.isHolder = true

  await openMenuOnExportItem()

  expect(screen.queryByRole('menuitem', { name: t('nav.mySubscription') })).not.toBeInTheDocument()
  expect(screen.getByRole('menuitem', { name: t('auth.securityAndPrivacy') })).toBeInTheDocument()
})

it('shows no subscription link to a person only invited to a workspace', async () => {
  flags.managedInstance = true
  flags.accountManagementUrl = 'https://example.com/account'

  await openMenuOnExportItem()

  expect(screen.queryByRole('menuitem', { name: t('nav.mySubscription') })).not.toBeInTheDocument()
})

it('shows no subscription link when the operator set no page', async () => {
  flags.managedInstance = true
  account.isHolder = true

  await openMenuOnExportItem()

  expect(screen.queryByRole('menuitem', { name: t('nav.mySubscription') })).not.toBeInTheDocument()
})

it('never shows the subscription link on a self-hosted instance', async () => {
  flags.accountManagementUrl = 'https://example.com/account'
  account.isHolder = true

  await openMenuOnExportItem()

  expect(screen.queryByRole('menuitem', { name: t('nav.mySubscription') })).not.toBeInTheDocument()
})

function renderWithAssistant(assistant: { available: boolean; ask: () => void; open: () => void }) {
  return renderWithProviders(
    <AssistantContext.Provider value={assistant}>
      <WorkspaceSwitcher
        onChangePassword={vi.fn()}
        onTwoFactor={vi.fn()}
        onPasskeys={vi.fn()}
        onAccessTokens={vi.fn()}
        onBackup={vi.fn()}
        onAccessLog={vi.fn()}
        onUsageLimits={vi.fn()}
        onUpdateAvailable={vi.fn()}
        agentsEnabled
        localAuthEnabled
      />
    </AssistantContext.Provider>,
  )
}

it('opens the agents page from the account menu on a self-hosted instance', async () => {
  const assistant = { available: true, ask: vi.fn(), open: vi.fn() }
  const user = userEvent.setup()
  renderWithAssistant(assistant)

  await user.click(screen.getByRole('button', { name: /Personal/ }))
  await user.click(await screen.findByRole('menuitem', { name: t('nav.aiAgents') }))

  expect(navigate).toHaveBeenCalledWith('/agents')
  expect(assistant.open).not.toHaveBeenCalled()
})

it('opens the chat with the assistant instead of the agents page on a hosted instance', async () => {
  flags.managedInstance = true
  const assistant = { available: true, ask: vi.fn(), open: vi.fn() }
  const user = userEvent.setup()
  renderWithAssistant(assistant)

  await user.click(screen.getByRole('button', { name: /Personal/ }))
  await user.click(await screen.findByRole('menuitem', { name: t('nav.assistant') }))

  expect(assistant.open).toHaveBeenCalled()
  expect(navigate).not.toHaveBeenCalledWith('/agents')
  expect(screen.queryByRole('menuitem', { name: t('nav.aiAgents') })).not.toBeInTheDocument()
})

it('leaves the assistant out of the menu on a hosted instance when the chat cannot open', async () => {
  flags.managedInstance = true
  const user = userEvent.setup()
  renderWithAssistant({ available: false, ask: vi.fn(), open: vi.fn() })

  await user.click(screen.getByRole('button', { name: /Personal/ }))
  await screen.findByRole('menuitem', { name: t('backup.exportMyData') })

  expect(screen.queryByRole('menuitem', { name: t('nav.assistant') })).not.toBeInTheDocument()
})
