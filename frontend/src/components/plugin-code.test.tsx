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

  it.each([true, false])('says so when it also runs code in the browser: %s', async (inBrowser) => {
    api.plugins.plan.mockResolvedValue({ ...PLAN, code: { ...PLAN.code!, runs_in_browser: inBrowser } })
    renderWithProviders(
      <WorkspaceContext.Provider value={workspace(true)}>
        <PluginPlanDialog target={{ id: 'acme/ledger', name: 'Ledger', action: 'install' }} onClose={() => {}} />
      </WorkspaceContext.Provider>,
    )
    await screen.findByText(t('plugins.code.runsCode'), { exact: false })
    expect(screen.queryAllByText(t('plugins.code.runsInBrowser'), { exact: false })).toHaveLength(inBrowser ? 1 : 0)
  })

  it('says that what people type in its widgets reaches the server, and which action is new', async () => {
    const actions = [{ key: 'check', name: { en: 'Work out a price' } }, { key: 'plan', name: { en: 'Plan ahead' } }]
    const show = (code: object) => {
      api.plugins.plan.mockResolvedValue({ ...PLAN, code: { ...PLAN.code!, runs_in_browser: true, ...code } })
      return renderWithProviders(
        <WorkspaceContext.Provider value={workspace(true)}>
          <PluginPlanDialog target={{ id: 'acme/ledger', name: 'Ledger', action: 'update' }} onClose={() => {}} />
        </WorkspaceContext.Provider>,
      )
    }
    const { unmount } = show({ actions, new_actions: ['plan'] })
    const section = await screen.findByTestId('plugin-actions')
    expect(section).toHaveTextContent(t('plugins.code.actionsHint'))
    expect([...section.querySelectorAll('li')].map((li) => li.textContent)).toEqual(['Work out a price', `Plan ahead${t('plugins.code.new')}`])
    unmount()
    show({ actions: [] })
    await screen.findByText(t('plugins.code.runsInBrowser'), { exact: false })
    expect(screen.queryByTestId('plugin-actions')).not.toBeInTheDocument()
  })

  it('marks the actions that save, and says what saving means', async () => {
    const actions = [{ key: 'check', name: { en: 'Work out a price' } }, { key: 'save', name: { en: 'Save the plan' }, saves: true }]
    api.plugins.plan.mockResolvedValue({ ...PLAN, code: { ...PLAN.code!, runs_in_browser: true, actions } })
    renderWithProviders(
      <WorkspaceContext.Provider value={workspace(true)}>
        <PluginPlanDialog target={{ id: 'acme/ledger', name: 'Ledger', action: 'install' }} onClose={() => {}} />
      </WorkspaceContext.Provider>,
    )
    const section = await screen.findByTestId('plugin-actions')
    expect([...section.querySelectorAll('li')].map((li) => li.textContent)).toEqual(['Work out a price', `Save the plan· ${t('plugins.code.saves')}`])
    expect(section).toHaveTextContent(t('plugins.code.actionsHint'))
    expect(section).toHaveTextContent(t('plugins.code.savesHint'))
  })

  it('says nothing of viewers when every action saves', async () => {
    api.plugins.plan.mockResolvedValue({ ...PLAN, code: { ...PLAN.code!, runs_in_browser: true, actions: [{ key: 'save', name: { en: 'Save the plan' }, saves: true }] } })
    renderWithProviders(
      <WorkspaceContext.Provider value={workspace(true)}>
        <PluginPlanDialog target={{ id: 'acme/ledger', name: 'Ledger', action: 'install' }} onClose={() => {}} />
      </WorkspaceContext.Provider>,
    )
    const section = await screen.findByTestId('plugin-actions')
    expect(section).toHaveTextContent(t('plugins.code.actionsHintAllSave'))
    expect(section).not.toHaveTextContent(t('plugins.code.actionsHint'))
    expect(section).toHaveTextContent(t('plugins.code.savesHint'))
  })

  it.each([
    [12, true, true], [0, true, false],
    // An earlier release with code filled it, and the one installed brings only data: still said.
    [3, false, true],
  ])('warns that removing it deletes what it saved (%i values, with code: %s)', async (stored, withCode, warned) => {
    api.plugins.plan.mockResolvedValue({ ...PLAN, action: 'remove', commit: null, stored, code: withCode ? { ...PLAN.code!, connections: 0 } : null })
    renderWithProviders(
      <WorkspaceContext.Provider value={workspace(true)}>
        <PluginPlanDialog target={{ id: 'acme/ledger', name: 'Ledger', action: 'remove' }} onClose={() => {}} />
      </WorkspaceContext.Provider>,
    )
    await screen.findByText(t(withCode ? 'plugins.code.removeNothing' : 'plugins.history'), { exact: false })
    const warning = t('plugins.code.removeStored', { count: stored })
    expect(screen.queryAllByText((_, el) => el?.tagName === 'SPAN' && !!el.textContent?.includes(warning))).toHaveLength(warned ? 1 : 0)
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

describe('PluginPlanDialog with release notes', () => {
  const notes = (version: string) => ({ version, release: `v${version}`, published_at: null, notes: `Notes of ${version}.` })

  function show(action: 'install' | 'update', plan: Partial<PluginPlan>) {
    api.plugins.plan.mockResolvedValue({ ...PLAN, action, ...plan })
    const onClose = vi.fn()
    renderWithProviders(
      <WorkspaceContext.Provider value={workspace(true)}>
        <PluginPlanDialog target={{ id: 'acme/ledger', name: 'Ledger', action }} onClose={onClose} />
      </WorkspaceContext.Provider>,
    )
    return onClose
  }

  it('opens what an update changes over the preview, and comes back to it', async () => {
    const onClose = show('update', {
      whats_new: [notes('1.0.0'), notes('0.9.0')],
      repository: 'https://github.com/acme/securo-ledger',
    })

    fireEvent.click(await screen.findByRole('button', { name: "What's new" }))
    const news = await screen.findByRole('dialog', { name: "What's new" })
    expect(news).toHaveTextContent('Notes of 0.9.0.')
    expect(screen.getByRole('link', { name: '0.9.0' })).toHaveAttribute(
      'href',
      'https://github.com/acme/securo-ledger/releases/tag/v0.9.0',
    )

    fireEvent.keyDown(news, { key: 'Escape' })
    await waitFor(() => expect(screen.queryByText('Notes of 0.9.0.')).not.toBeInTheDocument())
    expect(screen.getByRole('button', { name: "What's new" })).toHaveFocus()
    expect(onClose).not.toHaveBeenCalled()
  })

  it('says what the release being installed brings', async () => {
    show('install', { whats_new: [notes('1.0.0')] })

    expect(await screen.findByRole('button', { name: "What's new" })).toBeInTheDocument()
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
    api.plugins.connections.mockResolvedValue([{ ...CONNECTION, syncs_as_bank: true }])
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
})
