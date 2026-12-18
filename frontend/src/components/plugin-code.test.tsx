import { beforeEach, describe, expect, it, vi } from 'vitest'
import { QueryClient } from '@tanstack/react-query'
import { fireEvent, screen, waitFor } from '@testing-library/react'

import { PluginConnections } from '@/components/plugin-connections'
import { PluginPlanDialog } from '@/components/plugin-plan-dialog'
import { WorkspaceContext } from '@/contexts/workspace-context'
import { renderWithProviders, t } from '@/test/utils'
import type { InstalledPlugin, PluginConnection, PluginPlan } from '@/types'

const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn() }))
vi.mock('sonner', () => ({ toast }))

const api = vi.hoisted(() => ({
  plugins: {
    plan: vi.fn(),
    apply: vi.fn(),
    connections: vi.fn(),
    connect: vi.fn(),
    sync: vi.fn(),
    authorize: vi.fn(),
    disconnect: vi.fn(),
    runRoutine: vi.fn(),
  },
}))

vi.mock('@/lib/api', () => api)

const auth = vi.hoisted(() => ({ user: { theme: null as string | null }, updateUser: vi.fn() }))
vi.mock('@/contexts/auth-context', () => ({ useAuth: () => auth }))

const PLAN: PluginPlan = {
  action: 'install',
  plugin_id: 'acme/ledger',
  version: '1.0.0',
  commit: '1'.repeat(40),
  token: 't'.repeat(64),
  create: [],
  update: [],
  delete: [],
  keep: [],
  release: [],
  existing: [],
  unresolved: [],
  default_categories: [],
  code: {
    network: [{ host: 'api.ledger.example', purpose: { en: 'Reads your payouts' } }],
    api_scopes: [{ scope: 'transactions:write', purpose: { en: 'Adds your payouts' } }],
    integrations: [{ key: 'keys', name: { en: 'Ledger' }, auth: 'credentials' }],
    new_hosts: [],
    new_scopes: ['transactions:write'],
    connections: 0,
  },
}

const PLUGIN: InstalledPlugin = {
  plugin_id: 'acme/ledger',
  name: { en: 'Ledger' },
  version: '1.0.0',
  commit: '1'.repeat(40),
  installed_at: '2026-11-12T00:00:00Z',
  integrations: [
    {
      key: 'keys',
      name: { en: 'Ledger (API key)' },
      auth: 'credentials',
      fields: [
        { key: 'api_key', label: { en: 'API key' }, secret: true, required: true },
        { key: 'account', label: { en: 'Account' }, secret: false, required: false },
      ],
      sync_minutes: 60,
    },
  ],
  network: [],
  api_scopes: [],
  redirect_uri: null,
}

const CONNECTION: PluginConnection = {
  id: 'c1',
  plugin_id: 'acme/ledger',
  integration: 'keys',
  name: 'Main',
  status: 'error',
  config: {},
  secret_fields: ['api_key'],
  sync_minutes: 60,
  last_sync_at: null,
  last_error: 'RuntimeError: the service is down',
  created_at: '2026-11-12T00:00:00Z',
}

function workspace(canManage: boolean, canWrite = true) {
  return { current: { id: 'ws' }, canManage, canWrite, hasModule: () => false } as unknown as NonNullable<
    React.ContextType<typeof WorkspaceContext>
  >
}

beforeEach(() => {
  Object.values(api.plugins).forEach((fn) => fn.mockReset())
  toast.success.mockReset()
  toast.error.mockReset()
})

describe('PluginPlanDialog with code', () => {
  it('shows the hosts and the access the owner agrees to', async () => {
    api.plugins.plan.mockResolvedValue(PLAN)
    api.plugins.apply.mockResolvedValue(PLAN)
    const { user } = renderWithProviders(
      <WorkspaceContext.Provider value={workspace(true)}>
        <PluginPlanDialog target={{ id: 'acme/ledger', name: 'Ledger', action: 'install' }} onClose={() => {}} />
      </WorkspaceContext.Provider>,
    )
    expect(await screen.findByText('api.ledger.example')).toBeInTheDocument()
    expect(screen.getByText('Reads your payouts')).toBeInTheDocument()
    expect(screen.getByText(t('plugins.code.write', { what: t('plugins.code.resource.transactions') }))).toBeInTheDocument()
    expect(screen.getByText(t('plugins.code.new'))).toBeInTheDocument()
    expect(screen.getByText(t('plugins.code.runsCode'))).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: t('plugins.confirm.install') }))
    await waitFor(() => expect(api.plugins.apply).toHaveBeenCalled())
  })

  it("can't be confirmed by someone who isn't the owner", async () => {
    api.plugins.plan.mockResolvedValue(PLAN)
    renderWithProviders(
      <WorkspaceContext.Provider value={workspace(false)}>
        <PluginPlanDialog target={{ id: 'acme/ledger', name: 'Ledger', action: 'install' }} onClose={() => {}} />
      </WorkspaceContext.Provider>,
    )
    expect(await screen.findByText(t('plugins.code.ownerOnly'))).toBeInTheDocument()
    expect(screen.getByRole('button', { name: t('plugins.confirm.install') })).toBeDisabled()
  })

  it('says nothing leaves the server when no host is declared', async () => {
    api.plugins.plan.mockResolvedValue({ ...PLAN, code: { ...PLAN.code!, network: [] } })
    renderWithProviders(
      <WorkspaceContext.Provider value={workspace(true)}>
        <PluginPlanDialog target={{ id: 'acme/ledger', name: 'Ledger', action: 'install' }} onClose={() => {}} />
      </WorkspaceContext.Provider>,
    )
    expect(await screen.findByText(t('plugins.code.noNetwork'))).toBeInTheDocument()
    expect(screen.queryByText(t('plugins.code.provides'))).not.toBeInTheDocument()
  })

  it('says a plugin that only brings MCP servers runs no code, and where they are', async () => {
    api.plugins.plan.mockResolvedValue({
      ...PLAN,
      code: {
        ...PLAN.code!,
        integrations: [],
        api_scopes: [],
        network: [{ host: 'mcp.firecrawl.dev', purpose: { en: 'The Firecrawl MCP server' } }],
        new_hosts: [],
        runs_code: false,
        mcp_servers: [{ key: 'firecrawl', name: { en: 'Firecrawl' }, host: 'mcp.firecrawl.dev' }],
      },
    })
    renderWithProviders(
      <WorkspaceContext.Provider value={workspace(true)}>
        <PluginPlanDialog target={{ id: 'acme/firecrawl', name: 'Firecrawl', action: 'install' }} onClose={() => {}} />
      </WorkspaceContext.Provider>,
    )
    expect(await screen.findByText(t('plugins.code.mcpOnly'))).toBeInTheDocument()
    expect(screen.getByText(t('plugins.code.introMcp.install'))).toBeInTheDocument()
    expect(screen.queryByText(t('plugins.code.intro.install'))).not.toBeInTheDocument()
    expect(screen.queryByText(t('plugins.code.runsCode'))).not.toBeInTheDocument()
    const servers = screen.getByTestId('plugin-mcp-servers')
    expect(servers).toHaveTextContent('Firecrawl')
    expect(servers).toHaveTextContent('mcp.firecrawl.dev')
  })

  it('on an update that drops code for MCP servers, says what goes and what it reaches next', async () => {
    api.plugins.plan.mockResolvedValue({
      ...PLAN,
      action: 'update',
      code: {
        ...PLAN.code!,
        integrations: [],
        api_scopes: [],
        drops_code: true,
        connections: 2,
        runs_code: false,
        network: [{ host: 'mcp.firecrawl.dev', purpose: { en: 'The Firecrawl MCP server' } }],
        new_hosts: ['mcp.firecrawl.dev'],
        mcp_servers: [{ key: 'firecrawl', name: { en: 'Firecrawl' }, host: 'mcp.firecrawl.dev' }],
        removed_mcp_servers: [{ key: 'old', name: { en: 'Old search' }, host: 'mcp.firecrawl.dev' }],
      },
    })
    renderWithProviders(
      <WorkspaceContext.Provider value={workspace(true)}>
        <PluginPlanDialog target={{ id: 'acme/firecrawl', name: 'Firecrawl', action: 'update' }} onClose={() => {}} />
      </WorkspaceContext.Provider>,
    )
    expect(await screen.findByText(t('plugins.code.removeConnections', { count: 2 }))).toBeInTheDocument()
    expect(screen.getByTestId('plugin-mcp-servers')).toHaveTextContent('mcp.firecrawl.dev')
    expect(screen.getByTestId('plugin-removed-mcp-servers')).toHaveTextContent('Old search')
  })

  it('on an update that only takes MCP servers away, names them', async () => {
    api.plugins.plan.mockResolvedValue({
      ...PLAN,
      action: 'update',
      code: {
        ...PLAN.code!, integrations: [], api_scopes: [], network: [], new_hosts: [], connections: 0,
        runs_code: false, mcp_servers: [],
        removed_mcp_servers: [{ key: 'firecrawl', name: { en: 'Firecrawl' }, host: 'mcp.firecrawl.dev' }],
      },
    })
    renderWithProviders(
      <WorkspaceContext.Provider value={workspace(true)}>
        <PluginPlanDialog target={{ id: 'acme/firecrawl', name: 'Firecrawl', action: 'update' }} onClose={() => {}} />
      </WorkspaceContext.Provider>,
    )
    expect(await screen.findByTestId('plugin-removed-mcp-servers')).toHaveTextContent('Firecrawl')
    expect(screen.queryByText(t('plugins.code.mcpOnly'))).not.toBeInTheDocument()
  })

  it('on an update that drops code and servers, shows what goes, servers included', async () => {
    api.plugins.plan.mockResolvedValue({
      ...PLAN,
      action: 'update',
      code: {
        ...PLAN.code!, drops_code: true, connections: 1, mcp_servers: [],
        removed_mcp_servers: [{ key: 'firecrawl', name: { en: 'Firecrawl' }, host: 'mcp.firecrawl.dev' }],
      },
    })
    renderWithProviders(
      <WorkspaceContext.Provider value={workspace(true)}>
        <PluginPlanDialog target={{ id: 'acme/firecrawl', name: 'Firecrawl', action: 'update' }} onClose={() => {}} />
      </WorkspaceContext.Provider>,
    )
    expect(await screen.findByText(t('plugins.code.removeConnections', { count: 1 }))).toBeInTheDocument()
    expect(screen.getByTestId('plugin-removed-mcp-servers')).toHaveTextContent('Firecrawl')
    expect(screen.queryByTestId('plugin-mcp-servers')).not.toBeInTheDocument()
    expect(screen.queryByText(t('plugins.code.runsCode'))).not.toBeInTheDocument()
  })

  it('lists the records an integration syncs as a connected bank', async () => {
    const integrations = [
      { key: 'keys', name: { en: 'Ledger' }, auth: 'credentials' as const, provides: ['accounts', 'holdings'] as const },
      { key: 'hooks', name: { en: 'Ledger hooks' }, auth: 'none' as const, provides: null },
    ].map((i) => ({ ...i, provides: i.provides ? [...i.provides] : null }))
    api.plugins.plan.mockResolvedValue({ ...PLAN, code: { ...PLAN.code!, integrations } })
    renderWithProviders(
      <WorkspaceContext.Provider value={workspace(true)}>
        <PluginPlanDialog target={{ id: 'acme/ledger', name: 'Ledger', action: 'install' }} onClose={() => {}} />
      </WorkspaceContext.Provider>,
    )
    expect(await screen.findByText(t('plugins.code.provides'))).toBeInTheDocument()
    expect(screen.getByText(`${t('plugins.code.kinds.accounts')}, ${t('plugins.code.kinds.holdings')}`)).toBeInTheDocument()
    expect(screen.queryByText('Ledger hooks')).not.toBeInTheDocument()
  })

  it('shows runnerUnavailable toast and invalidates catalog/detail without refetching plan when apply returns 503', async () => {
    const queryClient = new QueryClient({
      defaultOptions: {
        queries: { retry: false, retryDelay: 0, gcTime: 0, staleTime: 0 },
        mutations: { retry: false },
      },
    })
    const invalidateSpy = vi.spyOn(queryClient, 'invalidateQueries')
    api.plugins.plan.mockResolvedValue(PLAN)
    api.plugins.apply.mockRejectedValue({ response: { status: 503 } })
    const { user } = renderWithProviders(
      <WorkspaceContext.Provider value={workspace(true)}>
        <PluginPlanDialog target={{ id: 'acme/ledger', name: 'Ledger', action: 'install' }} onClose={() => {}} />
      </WorkspaceContext.Provider>,
      { queryClient },
    )
    expect(await screen.findByText('api.ledger.example')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: t('plugins.confirm.install') }))
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith(t('plugins.runnerUnavailable')))
    expect(toast.error).not.toHaveBeenCalledWith(t('plugins.planChanged'))
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['plugins', 'catalog'] })
    expect(invalidateSpy).toHaveBeenCalledWith({ queryKey: ['plugins', 'detail', 'acme/ledger'] })
    expect(invalidateSpy).not.toHaveBeenCalledWith(
      expect.objectContaining({ queryKey: expect.arrayContaining(['plan']) }),
    )
    expect(api.plugins.plan).toHaveBeenCalledTimes(1)
  })

  it('shows runnerUnavailable description when plan fails with 503', async () => {
    const queryClient = new QueryClient({
      defaultOptions: {
        queries: { retry: false, retryDelay: 0, gcTime: 0, staleTime: 0 },
        mutations: { retry: false },
      },
    })
    api.plugins.plan.mockRejectedValue({ response: { status: 503 } })
    renderWithProviders(
      <WorkspaceContext.Provider value={workspace(true)}>
        <PluginPlanDialog target={{ id: 'acme/ledger', name: 'Ledger', action: 'install' }} onClose={() => {}} />
      </WorkspaceContext.Provider>,
      { queryClient },
    )
    expect(await screen.findByText(t('plugins.runnerUnavailable'))).toBeInTheDocument()
    expect(screen.queryByText(t('plugins.planFailed'))).not.toBeInTheDocument()
  })

  it('shows planFailed description when plan fails with a non-503 error', async () => {
    const queryClient = new QueryClient({
      defaultOptions: {
        queries: { retry: false, retryDelay: 0, gcTime: 0, staleTime: 0 },
        mutations: { retry: false },
      },
    })
    api.plugins.plan.mockRejectedValue({ response: { status: 500 } })
    renderWithProviders(
      <WorkspaceContext.Provider value={workspace(true)}>
        <PluginPlanDialog target={{ id: 'acme/ledger', name: 'Ledger', action: 'install' }} onClose={() => {}} />
      </WorkspaceContext.Provider>,
      { queryClient },
    )
    expect(await screen.findByText(t('plugins.planFailed'))).toBeInTheDocument()
    expect(screen.queryByText(t('plugins.runnerUnavailable'))).not.toBeInTheDocument()
  })

  it('shows planChanged toast and refetches when apply returns 409', async () => {
    api.plugins.plan.mockResolvedValue(PLAN)
    api.plugins.apply.mockRejectedValue({ response: { status: 409 } })
    const { user } = renderWithProviders(
      <WorkspaceContext.Provider value={workspace(true)}>
        <PluginPlanDialog target={{ id: 'acme/ledger', name: 'Ledger', action: 'install' }} onClose={() => {}} />
      </WorkspaceContext.Provider>,
    )
    expect(await screen.findByText('api.ledger.example')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: t('plugins.confirm.install') }))
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith(t('plugins.planChanged')))
    await waitFor(() => expect(api.plugins.plan).toHaveBeenCalledTimes(2))
  })

  it('transitions to runnerUnavailable in dialog when 409 on apply triggers a refetch that returns 503', async () => {
    const queryClient = new QueryClient({
      defaultOptions: {
        queries: { retry: false, retryDelay: 0, gcTime: 0, staleTime: 0 },
        mutations: { retry: false },
      },
    })
    api.plugins.plan
      .mockResolvedValueOnce(PLAN)
      .mockRejectedValue({ response: { status: 503 } })
    api.plugins.apply.mockRejectedValue({ response: { status: 409 } })
    const { user } = renderWithProviders(
      <WorkspaceContext.Provider value={workspace(true)}>
        <PluginPlanDialog target={{ id: 'acme/ledger', name: 'Ledger', action: 'install' }} onClose={() => {}} />
      </WorkspaceContext.Provider>,
      { queryClient },
    )
    expect(await screen.findByText('api.ledger.example')).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: t('plugins.confirm.install') }))
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith(t('plugins.planChanged')))
    expect(await screen.findByText(t('plugins.runnerUnavailable'))).toBeInTheDocument()
    expect(screen.queryByText('api.ledger.example')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: t('common.retry') })).toBeInTheDocument()
  })
})

describe('PluginPlanDialog with themes', () => {
  it('warns whoever uses a theme that leaves the library', async () => {
    auth.user = { theme: 'plugin:acme/ledger:matrix' }
    api.plugins.plan.mockResolvedValue({
      ...PLAN, action: 'remove', commit: null, code: null,
      themes: { added: [], removed: [{ key: 'matrix', name: { en: 'Matrix' } }] },
    })
    renderWithProviders(
      <WorkspaceContext.Provider value={workspace(true)}>
        <PluginPlanDialog target={{ id: 'acme/ledger', name: 'Ledger', action: 'remove' }} onClose={() => {}} />
      </WorkspaceContext.Provider>,
    )
    expect(await screen.findByText(t('plugins.plan.themesRemove', { names: 'Matrix' }))).toBeInTheDocument()
    expect(screen.getByText(t('plugins.plan.themeInUse', { name: 'Matrix' }))).toBeInTheDocument()
    auth.user = { theme: null }
  })
})

describe('PluginConnections', () => {
  it('lists connections with their status and error', async () => {
    api.plugins.connections.mockResolvedValue([CONNECTION])
    renderWithProviders(
      <WorkspaceContext.Provider value={workspace(true)}>
        <PluginConnections plugin={PLUGIN} />
      </WorkspaceContext.Provider>,
    )
    expect(await screen.findByText('Main')).toBeInTheDocument()
    expect(screen.getByText(t('plugins.connections.status.error'))).toBeInTheDocument()
    expect(screen.getByText('RuntimeError: the service is down')).toBeInTheDocument()
  })

  it('adds a connection from the integration form, secrets as passwords', async () => {
    const created = { ...CONNECTION, id: 'c2', name: 'Ledger (API key)', status: 'pending' as const, last_error: null }
    // Like the server: once created, the connection is in the list.
    let saved: PluginConnection[] = []
    api.plugins.connections.mockImplementation(async () => saved)
    api.plugins.connect.mockImplementation(async () => {
      saved = [created]
      return { connection: created, authorize_url: null }
    })
    const { user } = renderWithProviders(
      <WorkspaceContext.Provider value={workspace(true)}>
        <PluginConnections plugin={PLUGIN} />
      </WorkspaceContext.Provider>,
    )
    await user.click(await screen.findByRole('button', { name: t('plugins.connections.add') }))
    const connect = screen.getByRole('button', { name: t('plugins.connections.connect') })
    expect(connect).toBeDisabled() // the required key is missing
    const key = screen.getByLabelText('API key')
    expect(key).toHaveAttribute('type', 'password')
    await user.type(key, 'sk_live_1')
    await user.click(connect)
    await waitFor(() =>
      expect(api.plugins.connect).toHaveBeenCalledWith({
        plugin_id: 'acme/ledger', integration: 'keys', name: '', values: { api_key: 'sk_live_1' },
      }),
    )
    // The dialog closes and the new connection shows, waiting for its first sync.
    await waitFor(() => expect(screen.queryByLabelText('API key')).not.toBeInTheDocument())
    expect(await screen.findByText(t('plugins.connections.status.pending'))).toBeInTheDocument()
    expect(screen.getAllByText('Ledger (API key)').length).toBeGreaterThan(0)
  })

  it('tells an update that drops the code what goes with it', async () => {
    api.plugins.plan.mockResolvedValue({
      ...PLAN, action: 'update', code: { ...PLAN.code!, connections: 2, drops_code: true },
    })
    renderWithProviders(
      <WorkspaceContext.Provider value={workspace(true)}>
        <PluginPlanDialog target={{ id: 'acme/ledger', name: 'Ledger', action: 'update' }} onClose={() => {}} />
      </WorkspaceContext.Provider>,
    )
    expect(await screen.findByText(t('plugins.code.removeConnections', { count: 2 }))).toBeInTheDocument()
    expect(screen.queryByText('api.ledger.example')).not.toBeInTheDocument()
  })

  it('says the accounts of the banks a removal ends stay, as manual ones', async () => {
    api.plugins.plan.mockResolvedValue({
      ...PLAN, action: 'remove', commit: null, code: { ...PLAN.code!, connections: 1, unlinks: 1 },
    })
    renderWithProviders(
      <WorkspaceContext.Provider value={workspace(true)}>
        <PluginPlanDialog target={{ id: 'acme/ledger', name: 'Ledger', action: 'remove' }} onClose={() => {}} />
      </WorkspaceContext.Provider>,
    )
    const unlinks = t('plugins.code.unlinks', { count: 1 })
    expect(await screen.findByText((_, el) => el?.tagName === 'SPAN' && !!el.textContent?.includes(unlinks))).toBeInTheDocument()
  })

  it('warns when an update stops syncing a bank', async () => {
    api.plugins.plan.mockResolvedValue({ ...PLAN, action: 'update', code: { ...PLAN.code!, unlinks: 2 } })
    renderWithProviders(
      <WorkspaceContext.Provider value={workspace(true)}>
        <PluginPlanDialog target={{ id: 'acme/ledger', name: 'Ledger', action: 'update' }} onClose={() => {}} />
      </WorkspaceContext.Provider>,
    )
    expect(await screen.findByText(t('plugins.code.unlinks', { count: 2 }))).toBeInTheDocument()
  })

  it('says removing a connection that syncs as a bank keeps its accounts', async () => {
    api.plugins.connections.mockResolvedValue([CONNECTION])
    const bank = { ...PLUGIN, integrations: PLUGIN.integrations.map((i) => ({ ...i, provides: ['accounts' as const] })) }
    const { user } = renderWithProviders(
      <WorkspaceContext.Provider value={workspace(true)}>
        <PluginConnections plugin={bank} />
      </WorkspaceContext.Provider>,
    )
    await user.click(await screen.findByRole('button', { name: t('plugins.connections.removeAria', { name: 'Main' }) }))
    expect(screen.getByText(t('plugins.connections.removeBankHint', { name: 'Main' }))).toBeInTheDocument()
    expect(screen.queryByText(t('plugins.connections.removeHint'))).not.toBeInTheDocument()
  })

  it('hides the actions from viewers', async () => {
    api.plugins.connections.mockResolvedValue([CONNECTION])
    renderWithProviders(
      <WorkspaceContext.Provider value={workspace(false, false)}>
        <PluginConnections plugin={PLUGIN} />
      </WorkspaceContext.Provider>,
    )
    expect(await screen.findByText('Main')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: t('plugins.connections.add') })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: t('plugins.connections.syncNow') })).not.toBeInTheDocument()
  })
})

const FILES: InstalledPlugin = {
  ...PLUGIN,
  integrations: [
    {
      key: 'files',
      name: { en: 'Files' },
      auth: 'credentials',
      fields: [
        { key: 'bundle', label: { en: 'Key bundle' }, secret: true, required: true, type: 'file', accept: ['.p12'], max_kb: 1 },
        { key: 'layout', label: { en: 'Layout' }, secret: false, required: false, type: 'file' },
      ],
      sync_minutes: null,
      routines: [
        { key: 'send', name: { en: 'Send' }, every_minutes: 15 },
        { key: 'collect', name: { en: 'Collect' }, every_minutes: 1440 },
      ],
    },
  ],
}

const WITH_ROUTINES: PluginConnection = {
  ...CONNECTION,
  integration: 'files',
  status: 'active',
  last_error: null,
  sync_minutes: null,
  config: { layout: { name: 'layout.csv', size: 8 } },
  secret_fields: ['bundle'],
  routines: [
    { key: 'send', every_minutes: 15, last_run_at: null, last_error: null, failures: 0 },
    { key: 'collect', every_minutes: 1440, last_run_at: null, last_error: 'RuntimeError: refused', failures: 2 },
  ],
}

describe('PluginConnections: files and routines', () => {
  it('sends a picked file as its name and base64 content, and refuses one of another type or too large', async () => {
    api.plugins.connections.mockResolvedValue([])
    api.plugins.connect.mockResolvedValue({ connection: { ...WITH_ROUTINES, id: 'c3' }, authorize_url: null })
    const { user } = renderWithProviders(
      <WorkspaceContext.Provider value={workspace(true)}>
        <PluginConnections plugin={FILES} />
      </WorkspaceContext.Provider>,
    )
    await user.click(await screen.findByRole('button', { name: t('plugins.connections.add') }))
    const input = screen.getByLabelText('Key bundle')
    expect(input).toHaveAttribute('type', 'file')
    expect(input).toHaveAttribute('accept', '.p12')
    expect(screen.getByText(t('plugins.connections.fileAccepts', { types: '.p12', size: 1 }))).toBeInTheDocument()
    const connect = screen.getByRole('button', { name: t('plugins.connections.connect') })

    fireEvent.change(input, { target: { files: [new File(['x'], 'notes.txt')] } })
    expect(connect).toBeDisabled()
    fireEvent.change(input, { target: { files: [new File(['x'.repeat(2048)], 'big.p12')] } })
    expect(connect).toBeDisabled()

    fireEvent.change(input, { target: { files: [new File(['hello'], 'keys.p12')] } })
    await waitFor(() => expect(connect).toBeEnabled())
    // A refused replacement drops the file picked before it.
    fireEvent.change(input, { target: { files: [new File(['x'], 'other.txt')] } })
    await waitFor(() => expect(connect).toBeDisabled())
    fireEvent.change(input, { target: { files: [new File(['hello'], 'keys.p12')] } })
    await waitFor(() => expect(connect).toBeEnabled())
    await user.click(connect)
    await waitFor(() =>
      expect(api.plugins.connect).toHaveBeenCalledWith({
        plugin_id: 'acme/ledger', integration: 'files', name: '', values: { bundle: { name: 'keys.p12', content: btoa('hello') } },
      }),
    )
  })

  it("says which file a connection keeps, without asking for it again", async () => {
    api.plugins.connections.mockResolvedValue([])
    const { PluginConnectionDialog } = await import('@/components/plugin-connections')
    renderWithProviders(
      <WorkspaceContext.Provider value={workspace(true)}>
        <PluginConnectionDialog plugin={FILES} connection={WITH_ROUTINES} onClose={() => {}} onDone={() => {}} />
      </WorkspaceContext.Provider>,
    )
    expect(await screen.findByText(/layout\.csv/)).toBeInTheDocument()
    expect(screen.getByText(new RegExp(t('plugins.connections.fileSaved')))).toBeInTheDocument()
    expect(screen.getByRole('button', { name: t('common.save') })).toBeEnabled()
  })

  it('scrolls when the form is taller than the screen, instead of running past it', async () => {
    api.plugins.connections.mockResolvedValue([])
    const { PluginConnectionDialog } = await import('@/components/plugin-connections')
    renderWithProviders(
      <WorkspaceContext.Provider value={workspace(true)}>
        <PluginConnectionDialog plugin={FILES} onClose={() => {}} onDone={() => {}} />
      </WorkspaceContext.Provider>,
    )
    const dialog = await screen.findByRole('dialog')
    // Never taller than the visible viewport (dvh, so a phone's browser bars count), and it scrolls.
    expect(dialog.className).toContain('max-h-[calc(100dvh-2rem)]')
    expect(dialog.className).toContain('overflow-y-auto')
    // The buttons scroll with the form: nothing is pinned, so a short screen still reaches every field.
    expect(dialog.contains(screen.getByRole('button', { name: t('common.cancel') }))).toBe(true)
    // A long label or file name wraps instead of widening the dialog past a narrow screen.
    expect(dialog.className).toContain('grid-cols-[minmax(0,1fr)]')
  })

  it('lists each routine with its schedule and error, and runs one now', async () => {
    const ran: PluginConnection = {
      ...WITH_ROUTINES,
      routines: [{ ...WITH_ROUTINES.routines![0], last_run_at: new Date().toISOString() }, WITH_ROUTINES.routines![1]],
    }
    // Like the server: once it ran, the list reads it as run.
    let current = WITH_ROUTINES
    api.plugins.connections.mockImplementation(async () => [current])
    api.plugins.runRoutine.mockImplementation(async () => {
      current = ran
      return ran
    })
    const { user } = renderWithProviders(
      <WorkspaceContext.Provider value={workspace(true)}>
        <PluginConnections plugin={FILES} />
      </WorkspaceContext.Provider>,
    )
    expect(await screen.findByText('Send')).toBeInTheDocument()
    expect(screen.getByText('Collect')).toBeInTheDocument()
    expect(screen.getByText('RuntimeError: refused')).toBeInTheDocument()
    expect(screen.getAllByText(new RegExp(t('plugins.connections.routineNeverRan'))).length).toBe(2)
    // It only runs routines: nothing to sync.
    expect(screen.queryByRole('button', { name: t('plugins.connections.syncNow') })).not.toBeInTheDocument()
    expect(screen.queryByText(new RegExp(t('plugins.connections.neverSynced')))).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: t('plugins.connections.runRoutineAria', { name: 'Send' }) }))
    await waitFor(() => expect(api.plugins.runRoutine).toHaveBeenCalledWith(
      { connectionId: 'c1', routine: 'send' }, expect.anything(),
    ))
    // Send now shows it ran; Collect still hasn't.
    await waitFor(() => expect(screen.getAllByText(new RegExp(t('plugins.connections.routineNeverRan'))).length).toBe(1))
  })

  it('says in the reader\'s words that a connection is busy (#2037)', async () => {
    api.plugins.connections.mockResolvedValue([WITH_ROUTINES])
    api.plugins.runRoutine.mockRejectedValue(
      Object.assign(new Error('409'), {
        isAxiosError: true,
        response: { status: 409, data: { detail: 'The connection is busy; try again in a moment' } },
      }),
    )
    const { user } = renderWithProviders(
      <WorkspaceContext.Provider value={workspace(true)}>
        <PluginConnections plugin={FILES} />
      </WorkspaceContext.Provider>,
    )
    await user.click(await screen.findByRole('button', { name: t('plugins.connections.runRoutineAria', { name: 'Send' }) }))
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith(t('accounts.connectionBusy')))
  })

  it('offers to update the keys of a connection whose key was refused', async () => {
    const refused: PluginConnection = {
      ...WITH_ROUTINES,
      status: 'needs_auth',
      last_error: 'AuthError: the key was refused',
    }
    api.plugins.connections.mockResolvedValue([refused])
    const { user } = renderWithProviders(
      <WorkspaceContext.Provider value={workspace(true)}>
        <PluginConnections plugin={FILES} />
      </WorkspaceContext.Provider>,
    )
    // Nothing runs until the keys are fixed, but the form that set it up is there.
    expect(await screen.findByText(t('plugins.connections.status.keysRefused'))).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: t('plugins.connections.runRoutineAria', { name: 'Send' }) })).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: t('plugins.connections.updateKeys') }))
    expect(screen.getByText(t('plugins.connections.editTitle', { name: 'Main' }))).toBeInTheDocument()
    // A field already set can stay blank; it keeps its value.
    expect(screen.getByLabelText('Key bundle')).toHaveAttribute('type', 'file')
  })

  it("doesn't offer to run a routine to viewers", async () => {
    api.plugins.connections.mockResolvedValue([WITH_ROUTINES])
    renderWithProviders(
      <WorkspaceContext.Provider value={workspace(false, false)}>
        <PluginConnections plugin={FILES} />
      </WorkspaceContext.Provider>,
    )
    expect(await screen.findByText('Send')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: t('plugins.connections.runRoutineAria', { name: 'Send' }) })).not.toBeInTheDocument()
  })

  it('stores oauth_state in sessionStorage before redirecting to a hosted sign-in URL', async () => {
    const oauthPlugin: InstalledPlugin = {
      ...PLUGIN,
      integrations: [
        {
          key: 'plaid',
          name: { en: 'Plaid' },
          auth: 'oauth',
          fields: [{ key: 'client_id', label: { en: 'Client ID' }, secret: false, required: true }],
          sync_minutes: 360,
          provides: ['accounts', 'transactions'],
        },
      ],
    }
    let stateAtAssign: string | null = null
    const assign = vi.fn(() => {
      stateAtAssign = sessionStorage.getItem('securo:pluginOAuthState')
    })
    const originalLocation = window.location
    Object.defineProperty(window, 'location', {
      configurable: true,
      value: { ...originalLocation, assign },
    })
    try {
      api.plugins.connections.mockResolvedValue([])
      api.plugins.connect.mockResolvedValue({
        connection: { ...CONNECTION, id: 'c-plaid', integration: 'plaid', status: 'needs_auth' },
        authorize_url: 'https://hosted.plaid.com/link/tok-1',
        oauth_state: 'state-from-connect',
      })
      const { user } = renderWithProviders(
        <WorkspaceContext.Provider value={workspace(true)}>
          <PluginConnections plugin={oauthPlugin} />
        </WorkspaceContext.Provider>,
      )
      await user.click(await screen.findByRole('button', { name: t('plugins.connections.add') }))
      await user.type(screen.getByLabelText('Client ID'), 'cid-1')
      await user.click(screen.getByRole('button', { name: t('plugins.connections.continueSignIn') }))
      await waitFor(() => expect(assign).toHaveBeenCalledWith('https://hosted.plaid.com/link/tok-1'))
      expect(stateAtAssign).toBe('state-from-connect')
      expect(sessionStorage.getItem('securo:pluginOAuthState')).toBe('state-from-connect')
    } finally {
      sessionStorage.removeItem('securo:pluginOAuthState')
      Object.defineProperty(window, 'location', { configurable: true, value: originalLocation })
    }
  })

  it('shows an error and skips redirecting when sessionStorage fails to store oauth_state', async () => {
    const oauthPlugin: InstalledPlugin = {
      ...PLUGIN,
      integrations: [
        {
          key: 'plaid',
          name: { en: 'Plaid' },
          auth: 'oauth',
          fields: [{ key: 'client_id', label: { en: 'Client ID' }, secret: false, required: true }],
          sync_minutes: 360,
          provides: ['accounts', 'transactions'],
        },
      ],
    }
    const assign = vi.fn()
    const originalLocation = window.location
    Object.defineProperty(window, 'location', {
      configurable: true,
      value: { ...originalLocation, assign },
    })
    const setItemSpy = vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
      throw new DOMException('Storage disabled', 'SecurityError')
    })
    try {
      api.plugins.connections.mockResolvedValue([
        { ...CONNECTION, id: 'c-plaid', integration: 'plaid', status: 'needs_auth' },
      ])
      api.plugins.authorize.mockResolvedValue({
        authorize_url: 'https://hosted.plaid.com/link/reauth-1',
        oauth_state: 'state-from-authorize',
      })
      const { user } = renderWithProviders(
        <WorkspaceContext.Provider value={workspace(true)}>
          <PluginConnections plugin={oauthPlugin} />
        </WorkspaceContext.Provider>,
      )
      await user.click(await screen.findByRole('button', { name: t('plugins.connections.signIn') }))
      await waitFor(() => expect(toast.error).toHaveBeenCalledWith(t('plugins.oauth.storageFailed')))
      expect(assign).not.toHaveBeenCalled()

      toast.error.mockReset()
      api.plugins.connect.mockResolvedValue({
        connection: { ...CONNECTION, id: 'c-plaid-2', integration: 'plaid', status: 'needs_auth' },
        authorize_url: 'https://hosted.plaid.com/link/create-1',
        oauth_state: 'state-from-create',
      })
      await user.click(screen.getByRole('button', { name: t('plugins.connections.add') }))
      await user.type(screen.getByLabelText('Client ID'), 'cid-2')
      await user.click(screen.getByRole('button', { name: t('plugins.connections.continueSignIn') }))
      await waitFor(() => expect(toast.error).toHaveBeenCalledWith(t('plugins.oauth.storageFailed')))
      await waitFor(() => expect(screen.queryByLabelText('Client ID')).not.toBeInTheDocument())
      expect(assign).not.toHaveBeenCalled()
    } finally {
      setItemSpy.mockRestore()
      Object.defineProperty(window, 'location', { configurable: true, value: originalLocation })
    }
  })

  it('refuses non-https or credentialed authorize URLs without storing state or redirecting', async () => {
    const oauthPlugin: InstalledPlugin = {
      ...PLUGIN,
      integrations: [
        {
          key: 'plaid',
          name: { en: 'Plaid' },
          auth: 'oauth',
          fields: [{ key: 'client_id', label: { en: 'Client ID' }, secret: false, required: true }],
          sync_minutes: 360,
          provides: ['accounts', 'transactions'],
        },
      ],
    }
    const assign = vi.fn()
    const originalLocation = window.location
    Object.defineProperty(window, 'location', {
      configurable: true,
      value: { ...originalLocation, assign },
    })
    try {
      api.plugins.connections.mockResolvedValue([
        { ...CONNECTION, id: 'c-plaid', integration: 'plaid', status: 'needs_auth' },
      ])
      api.plugins.authorize.mockResolvedValue({
        authorize_url: 'javascript:alert(1)',
        oauth_state: 'state-unsafe-1',
      })
      const { user } = renderWithProviders(
        <WorkspaceContext.Provider value={workspace(true)}>
          <PluginConnections plugin={oauthPlugin} />
        </WorkspaceContext.Provider>,
      )
      await user.click(await screen.findByRole('button', { name: t('plugins.connections.signIn') }))
      await waitFor(() => expect(toast.error).toHaveBeenCalledWith(t('plugins.oauth.failed')))
      expect(assign).not.toHaveBeenCalled()
      expect(sessionStorage.getItem('securo:pluginOAuthState')).toBeNull()

      toast.error.mockReset()
      api.plugins.connect.mockResolvedValue({
        connection: { ...CONNECTION, id: 'c-plaid-2', integration: 'plaid', status: 'needs_auth' },
        authorize_url: 'https://user:pass@evil.example/link',
        oauth_state: 'state-unsafe-2',
      })
      await user.click(screen.getByRole('button', { name: t('plugins.connections.add') }))
      await user.type(screen.getByLabelText('Client ID'), 'cid-unsafe')
      await user.click(screen.getByRole('button', { name: t('plugins.connections.continueSignIn') }))
      await waitFor(() => expect(toast.error).toHaveBeenCalledWith(t('plugins.oauth.failed')))
      await waitFor(() => expect(screen.queryByLabelText('Client ID')).not.toBeInTheDocument())
      expect(assign).not.toHaveBeenCalled()
      expect(sessionStorage.getItem('securo:pluginOAuthState')).toBeNull()
    } finally {
      sessionStorage.removeItem('securo:pluginOAuthState')
      Object.defineProperty(window, 'location', { configurable: true, value: originalLocation })
    }
  })

  it('handles PluginConnectionDialog OAuth edit flow when authorize fails or sessionStorage fails', async () => {
    const oauthPlugin: InstalledPlugin = {
      ...PLUGIN,
      integrations: [
        {
          key: 'plaid',
          name: { en: 'Plaid' },
          auth: 'oauth',
          fields: [{ key: 'client_id', label: { en: 'Client ID' }, secret: false, required: true }],
          sync_minutes: 360,
          provides: ['accounts', 'transactions'],
        },
      ],
    }
    const existing: PluginConnection = {
      ...CONNECTION,
      id: 'c-plaid-edit',
      integration: 'plaid',
      status: 'needs_auth',
      config: { client_id: 'cid-old' },
      secret_fields: [],
    }
    const updated: PluginConnection = { ...existing, name: 'Plaid Updated' }
    const updateValues = vi.fn().mockResolvedValue(updated)
    ;(api.plugins as Record<string, unknown>).updateValues = updateValues

    const onDone = vi.fn()
    const onClose = vi.fn()
    const assign = vi.fn()
    const originalLocation = window.location
    Object.defineProperty(window, 'location', {
      configurable: true,
      value: { ...originalLocation, assign },
    })

    const { PluginConnectionDialog } = await import('@/components/plugin-connections')
    try {
      // 1. If authorize fails after updateValues succeeded, parent cache is still notified.
      api.plugins.authorize.mockRejectedValueOnce(new Error('busy'))
      const { user, unmount } = renderWithProviders(
        <WorkspaceContext.Provider value={workspace(true)}>
          <PluginConnectionDialog plugin={oauthPlugin} connection={existing} onClose={onClose} onDone={onDone} />
        </WorkspaceContext.Provider>,
      )
      await user.click(screen.getByRole('button', { name: t('plugins.connections.continueSignIn') }))
      await waitFor(() => expect(toast.error).toHaveBeenCalled())
      expect(onDone).toHaveBeenCalledWith(updated)
      expect(onClose).not.toHaveBeenCalled()
      expect(assign).not.toHaveBeenCalled()
      unmount()

      // 2. If sessionStorage fails in edit mode, notifies onDone, closes dialog, and skips redirect.
      onDone.mockReset()
      onClose.mockReset()
      toast.error.mockReset()
      const setItemSpy = vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => {
        throw new DOMException('Storage disabled', 'SecurityError')
      })
      try {
        api.plugins.authorize.mockResolvedValueOnce({
          authorize_url: 'https://hosted.plaid.com/link/edit-1',
          oauth_state: 'state-edit-1',
        })
        const view = renderWithProviders(
          <WorkspaceContext.Provider value={workspace(true)}>
            <PluginConnectionDialog plugin={oauthPlugin} connection={existing} onClose={onClose} onDone={onDone} />
          </WorkspaceContext.Provider>,
        )
        await view.user.click(screen.getByRole('button', { name: t('plugins.connections.continueSignIn') }))
        await waitFor(() => expect(toast.error).toHaveBeenCalledWith(t('plugins.oauth.storageFailed')))
        expect(onDone).toHaveBeenCalledWith(updated)
        expect(onClose).toHaveBeenCalled()
        expect(assign).not.toHaveBeenCalled()
      } finally {
        setItemSpy.mockRestore()
      }
    } finally {
      delete (api.plugins as Record<string, unknown>).updateValues
      Object.defineProperty(window, 'location', { configurable: true, value: originalLocation })
    }
  })

  it('pre-binds oauth_callback_match from authorize and connect before redirecting', async () => {
    const { claimPluginOAuthStateForCallback, clearPluginOAuthState } = await import('@/lib/plugin-oauth')
    clearPluginOAuthState()
    const oauthPlugin: InstalledPlugin = {
      ...PLUGIN,
      integrations: [
        {
          key: 'plaid',
          name: { en: 'Plaid' },
          auth: 'oauth',
          fields: [{ key: 'client_id', label: { en: 'Client ID' }, secret: false, required: true }],
          sync_minutes: 360,
          provides: ['accounts', 'transactions'],
        },
      ],
    }
    const assign = vi.fn()
    const originalLocation = window.location
    Object.defineProperty(window, 'location', {
      configurable: true,
      value: { ...originalLocation, assign },
    })
    try {
      let authClaimAtNav: string | null = null
      let authUnassociatedAtNav: string | null = 'not-checked'
      assign.mockImplementation(() => {
        authClaimAtNav = claimPluginOAuthStateForCallback(new URLSearchParams('oauth_state_id=osid-auth-1'))
        authUnassociatedAtNav = claimPluginOAuthStateForCallback(new URLSearchParams('link_session_id=unassociated'))
      })
      api.plugins.connections.mockResolvedValue([
        { ...CONNECTION, id: 'c-plaid', integration: 'plaid', status: 'needs_auth' },
      ])
      api.plugins.authorize.mockResolvedValue({
        authorize_url: 'https://hosted.plaid.com/link/reauth-bound',
        oauth_state: 'state-bound-auth',
        oauth_callback_match: { param: 'oauth_state_id', value: 'osid-auth-1' },
      })
      const { user } = renderWithProviders(
        <WorkspaceContext.Provider value={workspace(true)}>
          <PluginConnections plugin={oauthPlugin} />
        </WorkspaceContext.Provider>,
      )
      await user.click(await screen.findByRole('button', { name: t('plugins.connections.signIn') }))
      await waitFor(() => expect(assign).toHaveBeenCalledWith('https://hosted.plaid.com/link/reauth-bound'))
      expect(authClaimAtNav).toBe('state-bound-auth')
      expect(authUnassociatedAtNav).toBeNull()

      let createClaimAtNav: string | null = null
      let createOldClaimAtNav: string | null = 'not-checked'
      assign.mockReset()
      assign.mockImplementation(() => {
        createClaimAtNav = claimPluginOAuthStateForCallback(new URLSearchParams('oauth_state_id=osid-create-2'))
        createOldClaimAtNav = claimPluginOAuthStateForCallback(new URLSearchParams('oauth_state_id=osid-auth-1'))
      })
      api.plugins.connect.mockResolvedValue({
        connection: { ...CONNECTION, id: 'c-plaid-2', integration: 'plaid', status: 'needs_auth' },
        authorize_url: 'https://hosted.plaid.com/link/create-bound',
        oauth_state: 'state-bound-create',
        oauth_callback_match: { param: 'oauth_state_id', value: 'osid-create-2' },
      })
      await user.click(screen.getByRole('button', { name: t('plugins.connections.add') }))
      await user.type(screen.getByLabelText('Client ID'), 'cid-bound')
      await user.click(screen.getByRole('button', { name: t('plugins.connections.continueSignIn') }))
      await waitFor(() => expect(assign).toHaveBeenCalledWith('https://hosted.plaid.com/link/create-bound'))
      expect(createClaimAtNav).toBe('state-bound-create')
      expect(createOldClaimAtNav).toBeNull()
    } finally {
      clearPluginOAuthState()
      Object.defineProperty(window, 'location', { configurable: true, value: originalLocation })
    }
  })
})
