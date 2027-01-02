import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { Navigate, Route, Routes } from 'react-router-dom'

import AccountsPage, { AccountDialog } from '@/pages/accounts'
import { renderWithProviders, t } from '@/test/utils'
import type { Account, BankConnection } from '@/types'

const api = vi.hoisted(() => ({
  accountsList: vi.fn(),
  reopen: vi.fn(),
  connectionsList: vi.fn(),
  sync: vi.fn(),
  update: vi.fn(),
  canWrite: true,
  deleteConnection: vi.fn(),
  resolveAccountLink: vi.fn(),
  pluginsInstalled: vi.fn(),
  pluginConnections: vi.fn(),
  pluginUpdateValues: vi.fn(),
  pluginCatalog: vi.fn(),
}))

const toast = vi.hoisted(() => ({
  success: vi.fn(),
  warning: vi.fn(),
  info: vi.fn(),
  error: vi.fn(),
}))

vi.mock('sonner', () => ({ toast }))

const NO_LIMITS = { enforced: false, info_url: null, counters: [] }
const quota = vi.hoisted(() => ({
  creator: 'me',
  mine: vi.fn(() => Promise.resolve({ enforced: false, info_url: null, counters: [] as unknown[] })),
}))

vi.mock('@/lib/api', () => ({
  accounts: { list: api.accountsList, update: api.update, reopen: api.reopen },
  assets: { list: vi.fn().mockResolvedValue([]) },
  connections: {
    list: api.connectionsList,
    getProviders: vi.fn().mockResolvedValue([]),
    sync: api.sync,
    delete: api.deleteConnection,
    resolveAccountLink: api.resolveAccountLink,
    getReauthUrl: vi.fn(),
  },
  currencies: { list: vi.fn().mockResolvedValue([]) },
  quotas: { mine: quota.mine },
  info: { get: vi.fn().mockResolvedValue({ features: { plugins: true } }) },
  plugins: {
    installed: api.pluginsInstalled,
    connections: api.pluginConnections,
    updateValues: api.pluginUpdateValues,
    catalog: api.pluginCatalog,
  },
}))

vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { id: 'me', preferences: { currency_display: 'USD' } } }),
}))

vi.mock('@/contexts/workspace-context', () => ({
  useWorkspace: () => ({ canWrite: api.canWrite, current: { id: 'ws-1', created_by_user_id: quota.creator } }),
  useHasModule: () => () => true,
}))

vi.mock('@/hooks/use-timezone', () => ({
  useEffectiveTimezone: () => 'UTC',
}))

vi.mock('@/contexts/collection-filter-context', () => ({
  useCollectionFilter: () => ({ activeAccountIds: null }),
}))

vi.mock('@/hooks/use-privacy-mode', () => ({
  usePrivacyMode: () => ({ privacyMode: false, mask: (value: string) => value, MASK: '••••' }),
}))

vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => 'en',
  useDisplayLocaleSettled: () => true,
  useDateLocale: () => 'en-US',
}))

vi.mock('@/components/bank-connect-dialog', () => ({
  BankConnectDialog: ({ open, reconnectConnectionId }: { open: boolean; reconnectConnectionId?: string }) =>
    open ? <div data-testid="reconnect-dialog" data-connection-id={reconnectConnectionId} /> : null,
}))
vi.mock('@/components/connector-select-dialog', () => ({
  ConnectorSelectDialog: ({ open }: { open: boolean }) => (open ? <div data-testid="connector-select" /> : null),
}))
vi.mock('@/components/oauth-connect-dialog', () => ({ OAuthConnectDialog: () => null }))
vi.mock('@/components/token-connect-dialog', () => ({ TokenConnectDialog: () => null }))
vi.mock('@/components/connection-settings-dialog', () => ({ ConnectionSettingsDialog: () => null }))
vi.mock('@/components/account-page-actions', () => ({
  AccountPageActions: ({ onConnectBank }: { onConnectBank: () => void }) => (
    <button type="button" onClick={onConnectBank}>connect bank</button>
  ),
}))
vi.mock('@/components/account-row-actions', () => ({ AccountRowActions: () => null }))

function makeConnection(overrides: Partial<BankConnection>): BankConnection {
  return {
    id: 'conn-1',
    user_id: 'user-1',
    provider: 'simplefin',
    institution_name: 'Institution B',
    display_name: null,
    logo_url: null,
    external_id: 'INST-B',
    status: 'active',
    settings: null,
    last_sync_at: null,
    created_at: '2026-10-01T00:00:00Z',
    institutions: [],
    ...overrides,
  }
}

function makeAccount(connectionId: string): Account {
  return {
    id: 'acc-1',
    user_id: 'user-1',
    connection_id: connectionId,
    external_id: 'acc-external-1',
    name: 'Healthy Checking',
    display_name: null,
    masked_number: null,
    institution_name: 'Institution B',
    institution_logo_url: null,
    type: 'checking',
    balance: 42,
    current_balance: 42,
    previous_balance: null,
    balance_primary: 42,
    currency: 'USD',
    credit_limit: null,
    available_credit: null,
    statement_close_day: null,
    payment_due_day: null,
    is_closed: false,
    exclude_from_reports: false,
  } as unknown as Account
}

describe('AccountsPage connection row actions', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    api.accountsList.mockImplementation((includeClosed: boolean) =>
      Promise.resolve(includeClosed ? [] : [makeAccount('conn-1')]),
    )
    api.connectionsList.mockResolvedValue([])
    api.sync.mockResolvedValue({ sync_outcome: 'success', merged_count: 0 })
    api.pluginsInstalled.mockResolvedValue([])
    api.pluginConnections.mockResolvedValue([])
  })

  it('offers a retry next to reconnect for a connection in the error state', async () => {
    api.connectionsList.mockResolvedValue([makeConnection({ id: 'conn-err', status: 'error' })])
    renderWithProviders(<AccountsPage />, { route: '/accounts' })

    await screen.findByRole('button', { name: t('accounts.retrySync') })
    expect(screen.getByRole('button', { name: t('accounts.reconnect') })).toBeInTheDocument()
  })

  it('keeps reconnect as the only action for an expired connection', async () => {
    api.connectionsList.mockResolvedValue([makeConnection({ id: 'conn-exp', status: 'expired' })])
    renderWithProviders(<AccountsPage />, { route: '/accounts' })

    await screen.findByRole('button', { name: t('accounts.reconnect') })
    expect(screen.queryByRole('button', { name: t('accounts.retrySync') })).not.toBeInTheDocument()
  })

  it('keeps sync as the only action for an active connection', async () => {
    api.connectionsList.mockResolvedValue([makeConnection({ id: 'conn-ok', status: 'active' })])
    renderWithProviders(<AccountsPage />, { route: '/accounts' })

    await screen.findByRole('button', { name: t('accounts.sync') })
    expect(screen.queryByRole('button', { name: t('accounts.reconnect') })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: t('accounts.retrySync') })).not.toBeInTheDocument()
  })

  it('retries the sync for the connection whose row the retry button sits in', async () => {
    api.connectionsList.mockResolvedValue([makeConnection({ id: 'conn-err', status: 'error' })])
    const { user } = renderWithProviders(<AccountsPage />, { route: '/accounts' })

    const retry = await screen.findByRole('button', { name: t('accounts.retrySync') })
    await user.click(retry)

    expect(api.sync).toHaveBeenCalledWith('conn-err')
  })

  it('warns instead of reporting success when only some accounts could be synced', async () => {
    api.connectionsList.mockResolvedValue([makeConnection({ id: 'conn-ok', status: 'active' })])
    api.sync.mockResolvedValue({ sync_outcome: 'partial', merged_count: 0 })
    const { user } = renderWithProviders(<AccountsPage />, { route: '/accounts' })

    await user.click(await screen.findByRole('button', { name: t('accounts.sync') }))

    await vi.waitFor(() => expect(toast.warning).toHaveBeenCalledWith(t('accounts.syncPartial')))
    expect(toast.success).not.toHaveBeenCalled()
  })
})

describe('AccountsPage connection limit (#1972)', () => {
  const FULL = {
    enforced: true,
    info_url: null,
    counters: [{ counter: 'max_bank_connections', current: 2, maximum: 2 }],
  }

  beforeEach(() => {
    vi.clearAllMocks()
    quota.creator = 'me'
    api.accountsList.mockResolvedValue([])
    api.connectionsList.mockResolvedValue([])
    api.pluginsInstalled.mockResolvedValue([])
    api.pluginConnections.mockResolvedValue([])
  })

  it('says the limit is reached instead of opening the bank picker', async () => {
    quota.mine.mockResolvedValue(FULL)
    const user = userEvent.setup()
    renderWithProviders(<AccountsPage />, { route: '/accounts' })

    await waitFor(() => expect(quota.mine).toHaveBeenCalled())
    await user.click(await screen.findByRole('button', { name: 'connect bank' }))

    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith(t('quota.reached.max_bank_connections', { maximum: 2, count: 2 }), undefined),
    )
    expect(screen.queryByTestId('connector-select')).not.toBeInTheDocument()
  })

  it('opens the bank picker when there is room', async () => {
    quota.mine.mockResolvedValue(NO_LIMITS)
    const user = userEvent.setup()
    renderWithProviders(<AccountsPage />, { route: '/accounts' })

    await user.click(await screen.findByRole('button', { name: 'connect bank' }))

    expect(await screen.findByTestId('connector-select')).toBeInTheDocument()
    expect(toast.error).not.toHaveBeenCalled()
  })

  it('opens the bank picker when sent here to connect a bank', async () => {
    quota.mine.mockResolvedValue(NO_LIMITS)
    renderWithProviders(
      <Routes>
        <Route path="/" element={<Navigate to="/accounts" state={{ connectBank: true }} />} />
        <Route path="/accounts" element={<AccountsPage />} />
      </Routes>,
    )

    expect(await screen.findByTestId('connector-select')).toBeInTheDocument()
  })

  it('says the limit is reached instead of opening the bank picker when sent here to connect a bank', async () => {
    quota.mine.mockResolvedValue(FULL)
    renderWithProviders(
      <Routes>
        <Route path="/" element={<Navigate to="/accounts" state={{ connectBank: true }} />} />
        <Route path="/accounts" element={<AccountsPage />} />
      </Routes>,
    )

    await waitFor(() =>
      expect(toast.error).toHaveBeenCalledWith(t('quota.reached.max_bank_connections', { maximum: 2, count: 2 }), undefined),
    )
    expect(toast.error).toHaveBeenCalledTimes(1)
    expect(screen.queryByTestId('connector-select')).not.toBeInTheDocument()
  })

  it("leaves the check to the server in a workspace someone else created", async () => {
    quota.creator = 'someone-else'
    quota.mine.mockResolvedValue(FULL)
    const user = userEvent.setup()
    renderWithProviders(<AccountsPage />, { route: '/accounts' })

    await waitFor(() => expect(quota.mine).toHaveBeenCalled())
    await user.click(await screen.findByRole('button', { name: 'connect bank' }))

    expect(await screen.findByTestId('connector-select')).toBeInTheDocument()
  })
})

function syncError(status: number, detail: unknown) {
  return Object.assign(new Error('Request failed'), {
    isAxiosError: true,
    response: { status, data: { detail } },
  })
}

describe('AccountsPage reopen closed account', () => {
  it('keeps the account closed and offers retry when the connection is busy', async () => {
    vi.clearAllMocks()
    const closed = { ...makeAccount('conn-1'), is_closed: true }
    api.accountsList.mockImplementation((includeClosed: boolean) =>
      Promise.resolve(includeClosed ? [closed] : []),
    )
    api.connectionsList.mockResolvedValue([makeConnection({})])
    api.pluginsInstalled.mockResolvedValue([])
    api.pluginConnections.mockResolvedValue([])
    api.reopen.mockRejectedValue(syncError(409, { code: 'connection_busy' }))

    const { user } = renderWithProviders(<AccountsPage />, { route: '/accounts' })
    await user.click(await screen.findByRole('button', { name: t('accounts.reopen') }))

    await waitFor(() => expect(toast.warning).toHaveBeenCalledWith(t('accounts.connectionBusy')))
    expect(api.reopen).toHaveBeenCalledWith(closed.id)
    expect(toast.error).not.toHaveBeenCalled()
    expect(toast.success).not.toHaveBeenCalled()
    expect(screen.getByRole('button', { name: t('accounts.reopen') })).toBeEnabled()
  })
})

describe('AccountsPage last sync failure', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    api.accountsList.mockImplementation((includeClosed: boolean) =>
      Promise.resolve(includeClosed ? [] : [makeAccount('conn-1')]),
    )
    api.sync.mockResolvedValue({ sync_outcome: 'refreshed', merged_count: 0 })
    api.pluginsInstalled.mockResolvedValue([])
    api.pluginConnections.mockResolvedValue([])
  })

  it('says why the last sync failed and offers a sync when the bank wants the user there', async () => {
    api.connectionsList.mockResolvedValue([
      makeConnection({
        id: 'conn-psu',
        status: 'error',
        last_sync_failure: { code: 'psu_present_required', at: '2026-11-18T09:30:00Z', detail: 'psu_present_required' },
      }),
    ])
    const { user } = renderWithProviders(<AccountsPage />, { route: '/accounts' })

    const line = await screen.findByTestId('sync-failure')
    expect(line).toHaveTextContent(t('accounts.syncFailure.psu_present_required'))
    await user.click(within(line).getByRole('button', { name: t('accounts.syncFailure.syncNow') }))

    expect(api.sync).toHaveBeenCalledWith('conn-psu')
  })

  it('reconnects that connection when the consent expired', async () => {
    api.connectionsList.mockResolvedValue([
      makeConnection({
        id: 'conn-exp',
        provider: 'pluggy',
        status: 'expired',
        last_sync_failure: { code: 'consent_expired', at: '2026-11-18T09:30:00Z', detail: null },
      }),
    ])
    const { user } = renderWithProviders(<AccountsPage />, { route: '/accounts' })

    const line = await screen.findByTestId('sync-failure')
    expect(line).toHaveTextContent(t('accounts.syncFailure.consent_expired'))
    expect(screen.queryByTestId('reconnect-dialog')).not.toBeInTheDocument()
    await user.click(within(line).getByRole('button', { name: t('accounts.reconnect') }))

    expect(await screen.findByTestId('reconnect-dialog')).toHaveAttribute('data-connection-id', 'conn-exp')
    expect(api.sync).not.toHaveBeenCalled()
  })

  it('sends the user to the SimpleFIN Bridge and offers a sync afterwards', async () => {
    api.connectionsList.mockResolvedValue([
      makeConnection({
        id: 'conn-sf',
        status: 'error',
        last_sync_failure: { code: 'reauthorize_at_provider', at: '2026-11-18T09:30:00Z', detail: 'action_required' },
      }),
    ])
    const { user } = renderWithProviders(<AccountsPage />, { route: '/accounts' })

    const line = await screen.findByTestId('sync-failure')
    expect(line).toHaveTextContent(t('accounts.syncFailure.reauthorize_at_provider'))
    await user.click(within(line).getByRole('button', { name: t('accounts.syncFailure.syncNow') }))

    expect(api.sync).toHaveBeenCalledWith('conn-sf')
  })

  it('only asks to wait when the bank throttled the sync', async () => {
    api.connectionsList.mockResolvedValue([
      makeConnection({
        last_sync_failure: { code: 'rate_limited', at: '2026-11-18T09:30:00Z', detail: null },
      }),
    ])
    renderWithProviders(<AccountsPage />, { route: '/accounts' })

    const line = await screen.findByTestId('sync-failure')
    expect(line).toHaveTextContent(t('accounts.syncRateLimited'))
    expect(within(line).queryByRole('button')).not.toBeInTheDocument()
  })

  it('says the bank sent only part of the data, without a failure time or a sync button', async () => {
    api.connectionsList.mockResolvedValue([
      makeConnection({
        status: 'active',
        last_sync_failure: { code: 'partial_sync', at: '2026-11-18T09:30:00Z', detail: '004,CC_007' },
      }),
    ])
    renderWithProviders(<AccountsPage />, { route: '/accounts' })

    const line = await screen.findByTestId('sync-failure')
    expect(line).toHaveTextContent(t('accounts.syncFailure.partial_sync'))
    expect(line).not.toHaveTextContent('004')
    // No "Last sync failed on <when>": a partial sync did read the bank.
    expect(line).not.toHaveTextContent(t('accounts.syncFailure.failedAt', { when: '|' }).split('|')[0].trim())
    expect(within(line).queryByRole('button')).not.toBeInTheDocument()
  })

  it('drops the notice once a sync succeeded', async () => {
    const failed = makeConnection({
      id: 'conn-1',
      status: 'error',
      last_sync_failure: { code: 'provider_error', at: '2026-11-18T09:30:00Z', detail: 'HTTP 502' },
    })
    api.connectionsList
      .mockResolvedValueOnce([failed])
      .mockResolvedValue([{ ...failed, status: 'active', last_sync_failure: null }])
    const { user } = renderWithProviders(<AccountsPage />, { route: '/accounts' })

    const line = await screen.findByTestId('sync-failure')
    await user.click(within(line).getByRole('button', { name: t('accounts.syncFailure.syncNow') }))

    expect(api.sync).toHaveBeenCalledWith('conn-1')
    await vi.waitFor(() => expect(screen.queryByTestId('sync-failure')).not.toBeInTheDocument())
  })

  it.each([
    [409, { message: 'Bank wants the PSU present', code: 'psu_present_required' }, 'accounts.syncFailure.psu_present_required'],
    [409, { message: 'Token revoked', code: 'credentials_invalid' }, 'accounts.syncFailure.consent_expired'],
    [409, { message: 'Connection was reconnected during sync', code: 'connection_reconnected' }, 'accounts.connectionReconnected'],
    [409, { message: 'Bridge wants it reauthorized', code: 'some_new_code' }, 'accounts.syncFailure.provider_error'],
    [409, 'Connection was disconnected', 'accounts.connectionDisconnected'],
    [410, 'Session expired', 'accounts.syncFailure.consent_expired'],
    [500, 'Sync failed: HTTPStatusError 502 for IBAN-123', 'accounts.syncFailure.provider_error'],
  ])('shows the translated reason in the manual sync toast (%i)', async (status, detail, key) => {
    api.connectionsList.mockResolvedValue([makeConnection({ id: 'conn-ok', status: 'active' })])
    api.sync.mockRejectedValue(syncError(status, detail))
    const { user } = renderWithProviders(<AccountsPage />, { route: '/accounts' })

    await user.click(await screen.findByRole('button', { name: t('accounts.sync') }))

    await vi.waitFor(() => expect(toast.error).toHaveBeenCalledWith(t(key)))
  })

  it('warns that a plugin connection is busy instead of calling it disconnected (#2037)', async () => {
    api.connectionsList.mockResolvedValue([makeConnection({ id: 'conn-ok', status: 'active' })])
    api.sync.mockRejectedValue(syncError(409, { message: 'The connection is busy', code: 'connection_busy' }))
    const { user } = renderWithProviders(<AccountsPage />, { route: '/accounts' })

    await user.click(await screen.findByRole('button', { name: t('accounts.sync') }))

    await vi.waitFor(() => expect(toast.warning).toHaveBeenCalledWith(t('accounts.connectionBusy')))
    expect(toast.error).not.toHaveBeenCalled()
  })

  it('keeps the server text when the provider is not configured', async () => {
    api.connectionsList.mockResolvedValue([makeConnection({ id: 'conn-ok', status: 'active' })])
    api.sync.mockRejectedValue(syncError(503, "Provider 'x' is not configured."))
    const { user } = renderWithProviders(<AccountsPage />, { route: '/accounts' })

    await user.click(await screen.findByRole('button', { name: t('accounts.sync') }))

    await vi.waitFor(() => expect(toast.error).toHaveBeenCalledWith("Provider 'x' is not configured."))
  })

  it('warns of a timeout instead of a bank error when a manual sync returns 504 (#2016)', async () => {
    api.connectionsList.mockResolvedValue([makeConnection({ id: 'conn-ok', status: 'active' })])
    api.sync.mockRejectedValue(
      Object.assign(new Error('Request failed with status code 504'), {
        isAxiosError: true,
        response: { status: 504, data: '<html><title>504 Gateway Time-out</title></html>' },
      }),
    )
    const { user } = renderWithProviders(<AccountsPage />, { route: '/accounts' })

    await user.click(await screen.findByRole('button', { name: t('accounts.sync') }))

    await vi.waitFor(() => expect(toast.warning).toHaveBeenCalledWith(t('accounts.syncTimedOut')))
    expect(toast.error).not.toHaveBeenCalled()
  })

  it('shows the generic sync failure instead of blaming the bank on a network error', async () => {
    api.connectionsList.mockResolvedValue([makeConnection({ id: 'conn-ok', status: 'active' })])
    api.sync.mockRejectedValue(
      Object.assign(new Error('Network Error'), {
        isAxiosError: true,
      }),
    )
    const { user } = renderWithProviders(<AccountsPage />, { route: '/accounts' })

    await user.click(await screen.findByRole('button', { name: t('accounts.sync') }))

    await vi.waitFor(() => expect(toast.error).toHaveBeenCalledWith(t('accounts.syncError')))
  })
})

describe('AccountsPage disconnect dialog', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    api.accountsList.mockResolvedValue([])
    api.deleteConnection.mockResolvedValue(undefined)
  })

  it('keeps accounts and history unless the delete box is checked', async () => {
    api.connectionsList.mockResolvedValue([makeConnection({ id: 'conn-d', status: 'active' })])
    const { user } = renderWithProviders(<AccountsPage />, { route: '/accounts' })

    await user.click(await screen.findByTitle(t('accounts.disconnect')))
    const box = screen.getByRole('checkbox', { name: t('accounts.disconnectAlsoDelete') })
    expect(box).not.toBeChecked()
    expect(screen.getByTestId('disconnect-description')).toHaveTextContent(
      t('accounts.confirmDisconnectKeepDesc', { institution: 'Institution B' }),
    )
    await user.click(screen.getByRole('button', { name: t('accounts.disconnect') }))

    expect(api.deleteConnection).toHaveBeenCalledExactlyOnceWith('conn-d', { keepAccounts: true })
  })

  it("doesn't promise a reconnect for a plugin's connection", async () => {
    api.connectionsList.mockResolvedValue([
      makeConnection({ id: 'conn-p', provider: 'plugin:acme/ledger', plugin_id: 'acme/ledger', plugin_connection_id: 'pc-1' }),
    ])
    const { user } = renderWithProviders(<AccountsPage />, { route: '/accounts' })

    await user.click(await screen.findByTitle(t('accounts.disconnect')))
    expect(screen.getByTestId('disconnect-description')).toHaveTextContent(
      t('plugins.connections.removeBankHint', { name: 'Institution B' }),
    )
    await user.click(screen.getByRole('checkbox', { name: t('accounts.disconnectAlsoDelete') }))
    expect(screen.getByTestId('disconnect-description')).toHaveTextContent(
      t('accounts.confirmDisconnectDesc', { institution: 'Institution B' }),
    )
    await user.click(screen.getByRole('checkbox', { name: t('accounts.disconnectAlsoDelete') }))
    await user.click(screen.getByRole('button', { name: t('accounts.disconnect') }))

    expect(api.deleteConnection).toHaveBeenCalledExactlyOnceWith('conn-p', { keepAccounts: true })
  })

  it('deletes accounts and transactions when the box is checked', async () => {
    api.connectionsList.mockResolvedValue([makeConnection({ id: 'conn-d', status: 'active' })])
    const { user } = renderWithProviders(<AccountsPage />, { route: '/accounts' })

    await user.click(await screen.findByTitle(t('accounts.disconnect')))
    await user.click(screen.getByRole('checkbox', { name: t('accounts.disconnectAlsoDelete') }))
    expect(screen.getByTestId('disconnect-description')).toHaveTextContent(
      t('accounts.confirmDisconnectDesc', { institution: 'Institution B' }),
    )
    await user.click(screen.getByRole('button', { name: t('accounts.disconnect') }))

    expect(api.deleteConnection).toHaveBeenCalledExactlyOnceWith('conn-d', { keepAccounts: false })
  })

  it('reads the usage limits again once a connection is gone, so a freed place opens the bank picker', async () => {
    const limits = (current: number) => ({
      enforced: true,
      info_url: null,
      counters: [{ counter: 'max_bank_connections', current, maximum: 2 }],
    })
    quota.creator = 'me'
    quota.mine.mockResolvedValueOnce(limits(2)).mockResolvedValue(limits(1))
    api.connectionsList.mockResolvedValue([makeConnection({ id: 'conn-d', status: 'active' })])
    const { user } = renderWithProviders(<AccountsPage />, { route: '/accounts' })

    await user.click(await screen.findByTitle(t('accounts.disconnect')))
    await waitFor(() => expect(quota.mine).toHaveBeenCalledTimes(1))
    await user.click(screen.getByRole('button', { name: t('accounts.disconnect') }))
    await waitFor(() => expect(quota.mine).toHaveBeenCalledTimes(2))

    await user.click(await screen.findByRole('button', { name: 'connect bank' }))
    expect(await screen.findByTestId('connector-select')).toBeInTheDocument()
    expect(toast.error).not.toHaveBeenCalled()
  })

  it('offers reconnect and removal for a disconnected connection', async () => {
    api.connectionsList.mockResolvedValue([makeConnection({ id: 'conn-d', status: 'disconnected' })])
    const { user } = renderWithProviders(<AccountsPage />, { route: '/accounts' })

    expect(await screen.findByText(t('accounts.connectionStatus.disconnected'))).toBeInTheDocument()
    expect(screen.getByRole('button', { name: t('accounts.reconnect') })).toBeInTheDocument()
    await user.click(screen.getByTitle(t('accounts.removeConnection')))
    expect(screen.queryByRole('checkbox')).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: t('accounts.removeConnection') }))

    expect(api.deleteConnection).toHaveBeenCalledExactlyOnceWith('conn-d', { keepAccounts: false })
  })
})

describe('AccountsPage joint accounts & pending links', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    api.pluginsInstalled.mockResolvedValue([])
    api.pluginConnections.mockResolvedValue([])
    api.resolveAccountLink.mockResolvedValue({
      id: 'link-1',
      account_id: 'acc-1',
      connection_id: 'conn-2',
      external_id: 'ext-2',
      is_primary_feed: false,
      status: 'active',
      created_at: '2026-10-01T00:00:00Z',
    })
  })

  it('shows joint accounts under secondary connection cards and badges primary/secondary feeds', async () => {
    const link1 = {
      id: 'link-1',
      account_id: 'acc-1',
      connection_id: 'conn-1',
      external_id: 'ext-1',
      is_primary_feed: true,
      status: 'active' as const,
      created_at: '2026-10-01T00:00:00Z',
    }
    const link2 = {
      id: 'link-2',
      account_id: 'acc-1',
      connection_id: 'conn-2',
      external_id: 'ext-2',
      is_primary_feed: false,
      status: 'active' as const,
      created_at: '2026-10-02T00:00:00Z',
    }
    const sharedAcc = {
      ...makeAccount('conn-1'),
      connection_links: [link1, link2],
    }
    api.accountsList.mockImplementation((includeClosed: boolean) =>
      Promise.resolve(includeClosed ? [] : [sharedAcc]),
    )
    api.connectionsList.mockResolvedValue([
      makeConnection({ id: 'conn-1', institution_name: 'Bank A', account_links: [link1] }),
      makeConnection({ id: 'conn-2', institution_name: 'Bank A (Partner)', account_links: [link2] }),
    ])

    renderWithProviders(<AccountsPage />, { route: '/accounts' })

    expect(await screen.findByText(t('accounts.jointAccount'))).toBeInTheDocument()
    expect(screen.getByText(t('accounts.jointSecondaryFeed'))).toBeInTheDocument()
    expect(screen.queryByText(t('accounts.noAccountsFound'))).not.toBeInTheDocument()
  })

  it('confirms a pending link candidate with account masks, hides the banner, and shows the joint badge', async () => {
    const primaryLink = {
      id: 'link-primary',
      account_id: 'acc-1',
      connection_id: 'conn-1',
      external_id: 'ext-1',
      is_primary_feed: true,
      status: 'active' as const,
      created_at: '2026-10-01T00:00:00Z',
    }
    const pendingLink = {
      id: 'link-pending',
      account_id: 'acc-1',
      connection_id: 'conn-2',
      external_id: 'ext-2',
      is_primary_feed: false,
      status: 'pending' as const,
      created_at: '2026-10-02T00:00:00Z',
    }
    const fallbackPendingLink = {
      id: 'link-fallback',
      account_id: 'acc-missing',
      connection_id: 'conn-2',
      external_id: 'ext-missing',
      account_name: 'Unloaded Savings',
      account_masked_number: '8877',
      institution_name: 'Primary Bank',
      is_primary_feed: false,
      status: 'pending' as const,
      created_at: '2026-10-02T00:00:00Z',
    }
    const confirmedLink = { ...pendingLink, status: 'active' as const }
    let confirmed = false

    api.accountsList.mockImplementation((includeClosed: boolean) => {
      if (includeClosed) return Promise.resolve([])
      const acc = {
        ...makeAccount('conn-1'),
        masked_number: '4321',
        connection_links: confirmed ? [primaryLink, confirmedLink] : [primaryLink],
      }
      return Promise.resolve([acc])
    })
    api.connectionsList.mockImplementation(() =>
      Promise.resolve([
        makeConnection({ id: 'conn-1', institution_name: 'Primary Bank', account_links: [primaryLink] }),
        makeConnection({
          id: 'conn-2',
          institution_name: 'Partner Bank',
          account_links: confirmed
            ? [confirmedLink, fallbackPendingLink]
            : [pendingLink, fallbackPendingLink],
        }),
      ]),
    )
    api.resolveAccountLink.mockImplementation(async () => {
      confirmed = true
      return confirmedLink
    })

    const { user } = renderWithProviders(<AccountsPage />, { route: '/accounts' })

    const banner = await screen.findByTestId('pending-account-links')
    expect(banner).toHaveTextContent('Healthy Checking •••• 4321')
    expect(banner).toHaveTextContent('Unloaded Savings •••• 8877')
    expect(banner).toHaveTextContent('Primary Bank')

    const confirmButtons = within(banner).getAllByRole('button', {
      name: t('accounts.confirmJointAccount'),
    })
    await user.click(confirmButtons[0])

    expect(api.resolveAccountLink).toHaveBeenCalledWith('conn-2', 'link-pending', 'confirm')
    await waitFor(() => {
      const updatedBanner = screen.getByTestId('pending-account-links')
      expect(updatedBanner).not.toHaveTextContent('Healthy Checking •••• 4321')
      expect(updatedBanner).toHaveTextContent('Unloaded Savings •••• 8877')
      expect(
        within(updatedBanner).getAllByRole('button', { name: t('accounts.confirmJointAccount') }),
      ).toHaveLength(1)
    })
    expect(await screen.findByText(t('accounts.jointAccount'))).toBeInTheDocument()
    expect(screen.getByText(t('accounts.jointSecondaryFeed'))).toBeInTheDocument()
  })

  it('rejects a pending link candidate and removes the pending banner', async () => {
    const pendingLink = {
      id: 'link-pending',
      account_id: 'acc-1',
      connection_id: 'conn-2',
      external_id: 'ext-2',
      is_primary_feed: false,
      status: 'pending' as const,
      created_at: '2026-10-02T00:00:00Z',
    }
    const rejectedLink = { ...pendingLink, status: 'rejected' as const }
    let rejected = false

    api.accountsList.mockImplementation((includeClosed: boolean) =>
      Promise.resolve(includeClosed ? [] : [{ ...makeAccount('conn-1'), masked_number: '4321' }]),
    )
    api.connectionsList.mockImplementation(() =>
      Promise.resolve([
        makeConnection({ id: 'conn-1', institution_name: 'Primary Bank' }),
        makeConnection({
          id: 'conn-2',
          institution_name: 'Partner Bank',
          account_links: [rejected ? rejectedLink : pendingLink],
        }),
      ]),
    )
    api.resolveAccountLink.mockImplementation(async () => {
      rejected = true
      return rejectedLink
    })

    const { user } = renderWithProviders(<AccountsPage />, { route: '/accounts' })

    const banner = await screen.findByTestId('pending-account-links')
    expect(banner).toHaveTextContent('Healthy Checking •••• 4321')

    await user.click(within(banner).getByRole('button', { name: t('accounts.keepSeparateAccount') }))

    expect(api.resolveAccountLink).toHaveBeenCalledWith('conn-2', 'link-pending', 'reject')
    await waitFor(() => {
      expect(screen.queryByTestId('pending-account-links')).not.toBeInTheDocument()
    })
    expect(screen.queryByText(t('accounts.jointAccount'))).not.toBeInTheDocument()
  })

  it('resolves closed target account connection and omits unknown target connection instead of naming the incoming feed', async () => {
    const closedTarget = {
      ...makeAccount('conn-1'),
      id: 'acc-closed',
      name: 'Closed Joint',
      masked_number: '9988',
      institution_name: 'Primary Closed Bank',
      is_closed: true,
    }
    const pendingClosed = {
      id: 'link-closed',
      account_id: 'acc-closed',
      connection_id: 'conn-2',
      institution_name: 'Incoming Partner Bank',
      external_id: 'ext-closed',
      is_primary_feed: false,
      status: 'pending' as const,
      created_at: '2026-10-02T00:00:00Z',
    }
    const pendingUnknown = {
      id: 'link-unknown',
      account_id: 'acc-missing',
      account_name: 'Mystery Account',
      account_masked_number: '7766',
      connection_id: 'conn-2',
      institution_name: 'Incoming Partner Bank',
      external_id: 'ext-unknown',
      is_primary_feed: false,
      status: 'pending' as const,
      created_at: '2026-10-03T00:00:00Z',
    }

    api.accountsList.mockImplementation((includeClosed: boolean) =>
      Promise.resolve(includeClosed ? [closedTarget] : []),
    )
    api.connectionsList.mockResolvedValue([
      makeConnection({ id: 'conn-1', institution_name: 'Primary Closed Bank' }),
      makeConnection({
        id: 'conn-2',
        institution_name: 'Incoming Partner Bank',
        account_links: [pendingClosed, pendingUnknown],
      }),
    ])

    renderWithProviders(<AccountsPage />, { route: '/accounts' })

    const banner = await screen.findByTestId('pending-account-links')
    expect(banner).toHaveTextContent(
      t('accounts.pendingLinkCandidateDesc', {
        account: 'Closed Joint •••• 9988',
        connection: 'Primary Closed Bank',
      }),
    )
    expect(banner).toHaveTextContent(
      t('accounts.pendingLinkCandidateDescNoConnection', {
        account: 'Mystery Account •••• 7766',
      }),
    )
    expect(banner).not.toHaveTextContent('Incoming Partner Bank')
  })

  it('keeps each pending candidate row disabled independently while concurrent confirmations are in flight', async () => {
    const linkA = {
      id: 'link-a',
      account_id: 'acc-a',
      account_name: 'Account A',
      connection_id: 'conn-2',
      external_id: 'ext-a',
      is_primary_feed: false,
      status: 'pending' as const,
      created_at: '2026-10-02T00:00:00Z',
    }
    const linkB = {
      id: 'link-b',
      account_id: 'acc-b',
      account_name: 'Account B',
      connection_id: 'conn-2',
      external_id: 'ext-b',
      is_primary_feed: false,
      status: 'pending' as const,
      created_at: '2026-10-03T00:00:00Z',
    }

    let currentLinks: Array<typeof linkA | { id: string; account_id: string; account_name: string; connection_id: string; external_id: string; is_primary_feed: boolean; status: 'pending' | 'active'; created_at: string }> = [linkA, linkB]
    let resolveA!: (value: unknown) => void
    let resolveB!: (value: unknown) => void
    api.resolveAccountLink.mockImplementation((_connId: string, linkId: string) => {
      if (linkId === 'link-a') {
        return new Promise((resolve) => {
          resolveA = (val) => {
            currentLinks = currentLinks.map((l) => (l.id === 'link-a' ? { ...l, status: 'active' } : l))
            resolve(val)
          }
        })
      }
      return new Promise((resolve) => {
        resolveB = (val) => {
          currentLinks = currentLinks.map((l) => (l.id === 'link-b' ? { ...l, status: 'active' } : l))
          resolve(val)
        }
      })
    })
    api.accountsList.mockResolvedValue([])
    api.connectionsList.mockImplementation(async () => [
      makeConnection({
        id: 'conn-2',
        institution_name: 'Partner Bank',
        account_links: currentLinks,
      }),
    ])

    const { user } = renderWithProviders(<AccountsPage />, { route: '/accounts' })
    const banner = await screen.findByTestId('pending-account-links')
    const confirmButtons = within(banner).getAllByRole('button', {
      name: t('accounts.confirmJointAccount'),
    })
    const rejectButtons = within(banner).getAllByRole('button', {
      name: t('accounts.keepSeparateAccount'),
    })
    expect(confirmButtons).toHaveLength(2)

    await user.click(confirmButtons[0])
    expect(confirmButtons[0]).toBeDisabled()
    expect(rejectButtons[0]).toBeDisabled()
    expect(confirmButtons[1]).toBeEnabled()

    // Confirming row B while row A is still in flight keeps BOTH rows disabled.
    await user.click(confirmButtons[1])
    expect(confirmButtons[0]).toBeDisabled()
    expect(rejectButtons[0]).toBeDisabled()
    expect(confirmButtons[1]).toBeDisabled()
    expect(rejectButtons[1]).toBeDisabled()

    // Finishing row B first updates the cached link immediately (removing row B
    // from pending candidates) while row A remains disabled until row A finishes.
    resolveB({ ...linkB, status: 'active' })
    await waitFor(() => {
      expect(
        within(banner).getAllByRole('button', { name: t('accounts.confirmJointAccount') }),
      ).toHaveLength(1)
    })
    expect(confirmButtons[0]).toBeDisabled()
    expect(rejectButtons[0]).toBeDisabled()

    resolveA({ ...linkA, status: 'active' })
    await waitFor(() => {
      expect(screen.queryByTestId('pending-account-links')).not.toBeInTheDocument()
    })
  })

  it('keeps resolved candidates inactive even when the connections refetch fails', async () => {
    const link = {
      id: 'link-failed-refresh',
      account_id: 'acc-slow',
      account_name: 'Slow Account',
      connection_id: 'conn-2',
      external_id: 'ext-slow',
      is_primary_feed: false,
      status: 'pending' as const,
      created_at: '2026-10-02T00:00:00Z',
    }
    const connWithPending = makeConnection({
      id: 'conn-2',
      institution_name: 'Partner Bank',
      account_links: [link],
    })

    let fetchCount = 0
    api.accountsList.mockResolvedValue([])
    api.connectionsList.mockImplementation(() => {
      fetchCount += 1
      if (fetchCount === 1) return Promise.resolve([connWithPending])
      return Promise.reject(new Error('network error during refresh'))
    })
    api.resolveAccountLink.mockResolvedValue({ ...link, status: 'active' })

    const { user } = renderWithProviders(<AccountsPage />, { route: '/accounts' })
    const banner = await screen.findByTestId('pending-account-links')
    const confirmButton = within(banner).getByRole('button', {
      name: t('accounts.confirmJointAccount'),
    })

    await user.click(confirmButton)
    await waitFor(() => expect(api.resolveAccountLink).toHaveBeenCalledTimes(1))
    await waitFor(() => expect(fetchCount).toBeGreaterThanOrEqual(2))

    // Even though the refresh failed, the POST response updated the cached link
    // so the resolved candidate is removed and its actions cannot re-enable.
    await waitFor(() => {
      expect(screen.queryByTestId('pending-account-links')).not.toBeInTheDocument()
    })
  })

  it('renders an actively linked account with connection_id=null under its linked connection instead of manual accounts', async () => {
    const activeLink = {
      id: 'link-reopened',
      account_id: 'acc-reopened',
      account_name: 'Reopened Joint',
      connection_id: 'conn-c2',
      external_id: 'ext-c2',
      is_primary_feed: false,
      status: 'active' as const,
      created_at: '2026-10-02T00:00:00Z',
    }
    const reopenedAccount = {
      ...makeAccount('conn-c2'),
      id: 'acc-reopened',
      connection_id: null,
      name: 'Reopened Joint',
      connection_links: [activeLink],
    } as unknown as Account
    api.accountsList.mockImplementation((includeClosed: boolean) =>
      Promise.resolve(includeClosed ? [] : [reopenedAccount]),
    )
    api.connectionsList.mockResolvedValue([
      makeConnection({
        id: 'conn-c2',
        institution_name: 'Partner C2 Bank',
        account_links: [activeLink],
      }),
    ])

    renderWithProviders(<AccountsPage />, { route: '/accounts' })

    expect(await screen.findByText('Partner C2 Bank')).toBeInTheDocument()
    // Should appear in the empty manual accounts fallback, not as a manual account row.
    expect(screen.getByText(t('accounts.noManualAccounts'))).toBeInTheDocument()
    // And should appear exactly once, under Partner C2 Bank.
    expect(screen.getAllByText('Reopened Joint')).toHaveLength(1)
  })
})

describe('AccountsPage closed report preferences', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    api.canWrite = true
    api.connectionsList.mockResolvedValue([])
    api.update.mockResolvedValue({})
    api.reopen.mockResolvedValue({})
  })

  it.each([null, 'conn-1'])('offers only Reopen, never Edit, on a closed row: %s', async (connectionId) => {
    const closed = {
      ...makeAccount('conn-1'), connection_id: connectionId, is_closed: true,
      closed_at: '2026-10-01T00:00:00Z', exclude_from_reports: false,
    }
    api.accountsList.mockImplementation((includeClosed: boolean) => Promise.resolve(includeClosed ? [closed] : []))
    renderWithProviders(<AccountsPage />, { route: '/accounts' })
    const row = (await screen.findByText(closed.name)).parentElement!.parentElement!
    expect(within(row).getByRole('button', { name: t('accounts.reopen') })).toBeEnabled()
    expect(within(row).queryByRole('button', { name: t('common.edit') })).not.toBeInTheDocument()
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(api.update).not.toHaveBeenCalled()
  })

  it('retains the separate Reopen action', async () => {
    const closed = { ...makeAccount('conn-1'), is_closed: true }
    api.accountsList.mockImplementation((includeClosed: boolean) => Promise.resolve(includeClosed ? [closed] : []))
    const { user } = renderWithProviders(<AccountsPage />, { route: '/accounts' })
    await user.click(await screen.findByRole('button', { name: t('accounts.reopen') }))
    await waitFor(() => expect(api.reopen).toHaveBeenCalledExactlyOnceWith(closed.id))
    expect(api.update).not.toHaveBeenCalled()
  })

  it('does not offer closed-account writes to viewers', async () => {
    api.canWrite = false
    const closed = { ...makeAccount('conn-1'), is_closed: true }
    api.accountsList.mockImplementation((includeClosed: boolean) => Promise.resolve(includeClosed ? [closed] : []))
    renderWithProviders(<AccountsPage />, { route: '/accounts' })
    const row = (await screen.findByText(closed.name)).parentElement!.parentElement!
    expect(within(row).queryByRole('button', { name: t('common.edit') })).not.toBeInTheDocument()
    expect(within(row).queryByRole('button', { name: t('accounts.reopen') })).not.toBeInTheDocument()
    api.canWrite = true
  })
})

describe('AccountDialog report exclusion', () => {
  it.each(['checking', 'credit_card', 'loan'])(
    'keeps the %s form and actions inside a viewport-bounded scrollable dialog', async (type) => {
      const account = { ...makeAccount('conn-1'), type, exclude_from_reports: false }
      const onSave = vi.fn()
      const onClose = vi.fn()
      const { user, rerender } = renderWithProviders(
        <AccountDialog open account={account} onClose={onClose} onSave={onSave} loading={false} />,
      )
      const dialog = screen.getByRole('dialog', { name: t('accounts.editAccount') })
      expect(dialog).toHaveClass('max-h-[90vh]', 'overflow-y-auto')
      const checkbox = screen.getByRole('checkbox', { name: t('accounts.includeInReports') })
      await user.click(checkbox)
      rerender(<AccountDialog open account={account} onClose={onClose} onSave={onSave} loading />)
      expect(checkbox).not.toBeChecked()
      expect(screen.getByRole('button', { name: t('common.loading') })).toBeDisabled()
      rerender(<AccountDialog open account={account} onClose={onClose} onSave={onSave} loading={false} />)
      const save = screen.getByRole('button', { name: t('common.save') })
      const close = screen.getByRole('button', { name: 'Close' })
      expect(dialog).toContainElement(checkbox)
      expect(dialog).toContainElement(save)
      expect(dialog).toContainElement(close)
      save.focus()
      await user.keyboard('{Enter}')
      expect(onSave).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ exclude_from_reports: true }))
      close.focus()
      await user.keyboard('{Enter}')
      expect(onClose).toHaveBeenCalledOnce()
    },
  )

  it.each([
    { connectionId: null, excluded: false },
    { connectionId: null, excluded: true },
    { connectionId: 'conn-1', excluded: false },
    { connectionId: 'conn-1', excluded: true },
  ])('round-trips the positive checkbox: %j', async ({ connectionId, excluded }) => {
    const account = {
      ...makeAccount('conn-1'), connection_id: connectionId, exclude_from_reports: excluded,
    }
    const onSave = vi.fn()
    const { user } = renderWithProviders(
      <AccountDialog open account={account} onClose={vi.fn()} onSave={onSave} loading={false} />,
    )
    const checkbox = screen.getByRole('checkbox', { name: t('accounts.includeInReports') })
    expect(checkbox).toHaveProperty('checked', !excluded)
    await user.click(checkbox)
    await user.click(screen.getByRole('button', { name: t('common.save') }))
    expect(onSave).toHaveBeenCalledExactlyOnceWith(
      expect.objectContaining({ exclude_from_reports: !excluded }),
    )
  })

  it('does not offer an exclusion override when creating an account', () => {
    renderWithProviders(
      <AccountDialog open account={null} onClose={vi.fn()} onSave={vi.fn()} loading={false} />,
    )
    expect(screen.queryByRole('checkbox', { name: t('accounts.includeInReports') }))
      .not.toBeInTheDocument()
  })
})

describe('AccountDialog account types', () => {
  it.each([
    { kind: 'manual', connectionId: null },
    { kind: 'bank-connected', connectionId: 'conn-d' },
  ])('saves Loan when editing an existing $kind checking account', async ({ connectionId }) => {
    const account = { ...makeAccount('conn-d'), connection_id: connectionId }
    const onSave = vi.fn()
    const { user } = renderWithProviders(
      <AccountDialog open account={account} onClose={vi.fn()} onSave={onSave} loading={false} />,
    )

    expect(screen.getByRole('heading', { name: t('accounts.editAccount') })).toBeInTheDocument()
    const [accountType] = screen.getAllByRole('combobox')
    expect(accountType).toHaveValue('checking')
    await user.selectOptions(accountType, 'loan')
    await user.click(screen.getByRole('button', { name: t('common.save') }))

    expect(onSave).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ type: 'loan' }))
  })
})

describe('AccountsPage credit card bill status', () => {
  const open = {
    due_date: '2020-01-10', total_amount: 280, currency: 'USD', status: 'open',
    paid_amount: 0, pending_amount: 0, remaining_amount: 280, last_payment_date: null,
  }

  function renderCard(currentBill: object, connected: boolean) {
    const card = {
      ...makeAccount('conn-1'), type: 'credit_card', next_due_date: '2020-01-10', current_bill: currentBill,
      ...(connected ? {} : { connection_id: null }),
    }
    api.accountsList.mockImplementation((includeClosed: boolean) => Promise.resolve(includeClosed ? [] : [card]))
    api.connectionsList.mockResolvedValue(connected ? [makeConnection({ id: 'conn-1' })] : [])
    renderWithProviders(<AccountsPage />, { route: '/accounts' })
  }

  beforeEach(() => {
    vi.clearAllMocks()
    api.pluginsInstalled.mockResolvedValue([])
    api.pluginConnections.mockResolvedValue([])
  })

  it.each([true, false])('shows a paid bill without a due warning (connected: %s)', async (connected) => {
    renderCard({ ...open, status: 'paid', paid_amount: 280, remaining_amount: 0 }, connected)
    expect(await screen.findByText(t('accounts.billPaid'))).toBeInTheDocument()
    expect(screen.queryByText(t('accounts.overdue'))).not.toBeInTheDocument()
  })

  it('shows what is left of a partly paid bill', async () => {
    renderCard({ ...open, status: 'partial', paid_amount: 100, remaining_amount: 180 }, true)
    expect(await screen.findByText(t('accounts.overdue'))).toBeInTheDocument()
    expect(screen.getByText(/180\.00 left/)).toBeInTheDocument()
  })

  it('shows a pending payment that covers the bill as processing', async () => {
    renderCard({ ...open, pending_amount: 280 }, true)
    expect(await screen.findByText(t('accounts.billProcessing'))).toBeInTheDocument()
    expect(screen.queryByText(t('accounts.overdue'))).not.toBeInTheDocument()
  })

  it('keeps an unpaid bill overdue', async () => {
    renderCard(open, true)
    expect(await screen.findByText(t('accounts.overdue'))).toBeInTheDocument()
  })
})

describe('AccountsPage connections a plugin syncs', () => {
  const plugin = {
    plugin_id: 'acme/ledger',
    name: { en: 'Ledger' },
    version: '1.0.0',
    commit: '1'.repeat(40),
    installed_at: '2026-11-12T00:00:00Z',
    integrations: [{
      key: 'keys',
      name: { en: 'Ledger (API key)' },
      auth: 'credentials' as const,
      fields: [{ key: 'api_key', label: { en: 'API key' }, secret: true, required: true }],
      sync_minutes: 60,
      provides: ['accounts' as const],
    }],
    network: [],
    api_scopes: [],
    redirect_uri: null,
  }
  const pluginConnection = {
    id: 'pc-1', plugin_id: 'acme/ledger', integration: 'keys', name: 'Main', status: 'needs_auth' as const,
    config: {}, secret_fields: ['api_key'], sync_minutes: 60, last_sync_at: null, last_error: 'NeedsAuth: sign in',
    created_at: '2026-11-12T00:00:00Z',
  }

  beforeEach(() => {
    vi.clearAllMocks()
    api.accountsList.mockResolvedValue([])
    api.pluginsInstalled.mockResolvedValue([plugin])
    api.pluginConnections.mockResolvedValue([pluginConnection])
    api.pluginCatalog.mockResolvedValue([])
    api.connectionsList.mockResolvedValue([makeConnection({
      id: 'bank-1', provider: 'plugin:acme/ledger', status: 'expired', display_name: 'Main',
      plugin_connection_id: 'pc-1', plugin_id: 'acme/ledger', integration: 'keys',
    })])
  })

  it.each([
    ['its plugin is off', { ...plugin, enabled: false }, 'plugins.local.pausedOff'],
    ['only the other copy supports it', { ...plugin, integrations: [] }, 'plugins.local.pausedWaiting'],
  ])('pauses a connection while %s: nothing to sync or to fix', async (_why, installed, key) => {
    api.pluginsInstalled.mockResolvedValue([installed])
    api.connectionsList.mockResolvedValue([
      makeConnection({
        id: 'conn-p', status: 'error', provider: 'plugin:acme/ledger', plugin_id: 'acme/ledger',
        plugin_connection_id: 'pc-1', integration: 'keys',
        last_sync_failure: { code: 'provider_error', at: '2026-11-12T00:00:00Z', detail: null },
      }),
    ])
    renderWithProviders(<AccountsPage />, { route: '/accounts' })

    expect(await screen.findByText(t('plugins.local.paused'))).toBeInTheDocument()
    expect(screen.getByText(t(key))).toBeInTheDocument()
    expect(screen.queryByTestId('sync-failure')).not.toBeInTheDocument()
    for (const name of ['accounts.sync', 'accounts.reconnect', 'accounts.retrySync']) {
      expect(screen.queryByRole('button', { name: t(name) })).not.toBeInTheDocument()
    }
    expect(screen.getByTitle(t('accounts.disconnect'))).toBeInTheDocument()
  })

  it.each([
    [false, 'plugins.local.pausedOff'],
    [true, 'plugins.local.pausedWaiting'],
  ])('says why it is paused when that happened since the page was read (waiting: %s)', async (waiting, key) => {
    api.connectionsList.mockResolvedValue([makeConnection({ id: 'conn-ok', status: 'active' })])
    api.sync.mockRejectedValue(syncError(409, { message: 'paused', code: 'plugin_off', waiting }))
    const { user } = renderWithProviders(<AccountsPage />, { route: '/accounts' })

    await user.click(await screen.findByRole('button', { name: t('accounts.sync') }))

    await vi.waitFor(() => expect(toast.warning).toHaveBeenCalledWith(t(key)))
    expect(toast.error).not.toHaveBeenCalled()
  })

  it('shows the plugin and reconnects through its form', async () => {
    const { user } = renderWithProviders(<AccountsPage />, { route: '/accounts' })
    expect(await screen.findByText('Main')).toBeInTheDocument()
    expect(await screen.findByText('LE')).toBeInTheDocument()

    await user.click(await screen.findByRole('button', { name: t('accounts.reconnect') }))
    expect(await screen.findByText(t('plugins.connections.editTitle', { name: 'Main' }))).toBeInTheDocument()
    expect(screen.getByText(t('plugins.connections.keepBlank'))).toBeInTheDocument()
    expect(screen.getByRole('button', { name: t('common.save') })).toBeEnabled()
  })

  it("shows the plugin's catalog icon on a connection without a logo", async () => {
    const icon = `/api/plugins/icons/${'b'.repeat(64)}.png`
    api.pluginCatalog.mockResolvedValue([{ id: 'acme/ledger', icon_url: icon }])
    const { container } = renderWithProviders(<AccountsPage />, { route: '/accounts' })
    await waitFor(() => expect(container.querySelector(`img[src="${icon}"]`)).not.toBeNull())
  })

  it('does not ask the catalog for icons when every plugin connection has a logo', async () => {
    api.connectionsList.mockResolvedValue([makeConnection({
      id: 'bank-1', provider: 'plugin:acme/ledger', status: 'active', display_name: 'Main',
      plugin_connection_id: 'pc-1', plugin_id: 'acme/ledger', integration: 'keys', logo_url: '/logo.png',
    })])
    renderWithProviders(<AccountsPage />, { route: '/accounts' })
    expect(await screen.findByText('Main')).toBeInTheDocument()
    expect(api.pluginCatalog).not.toHaveBeenCalled()
  })

  it('shows what a reconnect brought in, even when its sync settles before any poll', async () => {
    let synced = false
    api.accountsList.mockImplementation(async () =>
      synced ? [{ ...makeAccount('bank-1'), connection_id: null, name: 'Brokerage Cash', institution_name: null }] : [],
    )
    // The sync is done by the time the page asks: it never reads as pending.
    api.pluginUpdateValues.mockImplementation(async () => {
      synced = true
      api.pluginConnections.mockResolvedValue([{ ...pluginConnection, status: 'active' as const, last_error: null }])
      return { ...pluginConnection, status: 'pending' as const }
    })
    const { user } = renderWithProviders(<AccountsPage />, { route: '/accounts' })
    await user.click(await screen.findByRole('button', { name: t('accounts.reconnect') }))
    await user.click(await screen.findByRole('button', { name: t('common.save') }))
    expect(await screen.findByText('Brokerage Cash', {}, { timeout: 5000 })).toBeInTheDocument()
  })

  it('refreshes after a reconnect whose settled state the page had already fetched', async () => {
    let synced = false
    api.accountsList.mockImplementation(async () =>
      synced ? [{ ...makeAccount('bank-1'), connection_id: null, name: 'Brokerage Cash', institution_name: null }] : [],
    )
    // Every fetch, before and after saving, returns the same settled connection.
    api.pluginConnections.mockResolvedValue([{ ...pluginConnection, status: 'active' as const, last_error: null }])
    api.pluginUpdateValues.mockImplementation(async () => {
      synced = true
      return { ...pluginConnection, status: 'pending' as const }
    })
    const { user } = renderWithProviders(<AccountsPage />, { route: '/accounts' })
    await user.click(await screen.findByRole('button', { name: t('accounts.reconnect') }))
    await user.click(await screen.findByRole('button', { name: t('common.save') }))
    expect(await screen.findByText('Brokerage Cash', {}, { timeout: 5000 })).toBeInTheDocument()
  })

  it('reconnects even before the page has loaded the plugin connections', async () => {
    api.pluginConnections.mockResolvedValueOnce([]).mockResolvedValue([pluginConnection])
    const { user } = renderWithProviders(<AccountsPage />, { route: '/accounts' })
    await user.click(await screen.findByRole('button', { name: t('accounts.reconnect') }))
    expect(await screen.findByText(t('plugins.connections.editTitle', { name: 'Main' }))).toBeInTheDocument()
  })

  it('refreshes the page when one connection finishes while another still syncs', async () => {
    const pending = (id: string) => ({ ...pluginConnection, id, status: 'pending' as const })
    api.connectionsList.mockResolvedValue([
      makeConnection({ id: 'bank-1', provider: 'plugin:acme/ledger', plugin_connection_id: 'pc-1', plugin_id: 'acme/ledger' }),
      makeConnection({ id: 'bank-2', provider: 'plugin:acme/ledger', plugin_connection_id: 'pc-2', plugin_id: 'acme/ledger' }),
    ])
    // What the first connection brought in only exists once it finished.
    let synced = false
    api.accountsList.mockImplementation(async () =>
      synced ? [{ ...makeAccount('bank-1'), connection_id: null, name: 'Brokerage Cash', institution_name: null }] : [],
    )
    api.pluginConnections.mockReset()
    api.pluginConnections
      .mockResolvedValueOnce([pending('pc-1'), pending('pc-2')])
      .mockImplementation(async () => {
        synced = true
        return [{ ...pluginConnection, id: 'pc-1', status: 'active' as const }, pending('pc-2')]
      })
    renderWithProviders(<AccountsPage />, { route: '/accounts' })
    expect(await screen.findByText('Brokerage Cash', {}, { timeout: 6000 })).toBeInTheDocument()
  }, 10000)
})
