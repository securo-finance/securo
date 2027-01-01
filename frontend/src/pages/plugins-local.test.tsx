import { screen, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import PluginDetailPage from './plugin-detail'
import PluginsPage from './plugins'
import { renderWithProviders } from '@/test/utils'
import { withLocal } from '@/lib/plugin-catalog'
import type { InstalledPlugin, LocalPlugins, PluginCatalogEntry, PluginPlan } from '@/types'

const PUBLIC: PluginCatalogEntry = {
  id: 'acme/ledger',
  owner: 'acme',
  repository: 'https://github.com/acme/ledger',
  release: 'v1.0.0',
  commit: 'a'.repeat(40),
  name: { en: 'Ledger' },
  description: { en: 'Brings in what happens on Ledger.' },
  version: '1.0.0',
  license: 'MIT',
  min_securo_version: '0.20.0',
  contributes: { integrations: 1 },
  locales: ['en'],
  topics: [],
  stars: 12,
  stars_7d: 0,
  added_at: null,
  updated_at: null,
  revoked: false,
  revoked_reason: null,
  compatible: true,
  supported: true,
  workspaces: ['personal', 'business'],
  fits_workspace: true,
  icon_url: null,
  source: 'catalog',
  installed_version: null,
  installed_source: null,
  enabled: true,
  update_available: false,
}
const LOCAL: PluginCatalogEntry = { ...PUBLIC, repository: null, version: '1.3.0', stars: 0, source: 'local' }

const INSTALLED: InstalledPlugin = {
  plugin_id: PUBLIC.id,
  name: PUBLIC.name,
  version: '1.0.0',
  commit: PUBLIC.commit,
  source: 'catalog',
  enabled: true,
  public_version: null,
  installed_at: '2026-12-01T00:00:00Z',
  integrations: [
    { key: 'keys', name: { en: 'Ledger (API key)' }, auth: 'credentials', fields: [], sync_minutes: 60 },
  ],
  network: [],
  api_scopes: [],
  redirect_uri: null,
}

const scope = vi.hoisted(() => ({
  catalog: [] as unknown[] | null,
  local: { plugins: [], problems: [] } as unknown,
  localDown: false,
  installed: [] as unknown[],
  shown: null as unknown,
  connections: [] as unknown[],
  plan: (() => { throw new Error('no plan') }) as (...args: unknown[]) => unknown,
}))

vi.mock('@/contexts/workspace-context', () => ({
  useWorkspace: () => ({ canWrite: true, canManage: true, current: { id: 'ws-1' } }),
}))
vi.mock('@/contexts/auth-context', () => ({ useAuth: () => ({ user: null, updateUser: vi.fn() }) }))
vi.mock('@/hooks/use-quota', () => ({ useQuotaNotice: () => null }))
vi.mock('@/lib/api', () => ({
  auth: { me: vi.fn() },
  plugins: {
    catalog: vi.fn(async () => {
      if (scope.catalog === null) throw Object.assign(new Error('down'), { response: { status: 502 } })
      return scope.catalog
    }),
    local: vi.fn(async () => {
      if (scope.localDown) throw Object.assign(new Error('down'), { response: { status: 500 } })
      return scope.local
    }),
    installed: vi.fn(async () => scope.installed),
    connections: vi.fn(async () => scope.connections),
    details: vi.fn(async () => {
      if (!scope.shown) throw Object.assign(new Error('gone'), { response: { status: 404 } })
      return { plugin: scope.shown, readme: '[Guide](docs/guide.md) and ![Chart](chart.png)', contents: null, releases: [], whats_new: [] }
    }),
    plan: vi.fn(async (...args: unknown[]) => scope.plan(...args)),
    apply: vi.fn(async (_id: string, plan: unknown) => plan),
  },
}))

const { plugins } = await import('@/lib/api')

function folders(plugins: PluginCatalogEntry[], problems: LocalPlugins['problems'] = []) {
  scope.local = { plugins, problems }
}

beforeEach(() => {
  vi.clearAllMocks()
  scope.catalog = [PUBLIC]
  folders([])
  scope.installed = []
  scope.localDown = false
  scope.shown = null
  scope.connections = []
})

describe('the list', () => {
  const list = () => renderWithProviders(<PluginsPage />, { route: '/plugins' })

  it('has one row for a plugin in both places: the folder’s copy', async () => {
    folders([LOCAL])
    list()
    const row = (await screen.findByText('v1.3.0')).closest('li')!
    expect(within(row).getByText('Local')).toBeInTheDocument()
    expect(within(row).queryByTitle(/star/)).not.toBeInTheDocument()
    expect(screen.queryByText('v1.0.0')).not.toBeInTheDocument()
    expect(screen.getAllByRole('link', { name: 'Ledger' })).toHaveLength(1)
  })

  it('keeps the public row, with its update, where the workspace runs the public version', async () => {
    scope.catalog = [{ ...PUBLIC, version: '1.1.0', installed_version: '1.0.0', installed_source: 'catalog', update_available: true }]
    folders([{ ...LOCAL, installed_version: '1.0.0', installed_source: 'catalog' }])
    list()
    expect(await screen.findByText('Local copy available')).toBeInTheDocument()
    expect(screen.getByText('Update available')).toBeInTheDocument()
    expect(screen.getByText('v1.1.0')).toBeInTheDocument()
  })

  it('still shows the folders when the catalog can’t be reached', async () => {
    scope.catalog = null
    folders([LOCAL])
    list()
    expect(await screen.findByText("Couldn't load the catalog.", {}, { timeout: 5000 })).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Ledger' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Install' })).toBeInTheDocument()
  })

  it('says when the folders couldn’t be read, and tries again', async () => {
    scope.localDown = true
    const { user } = list()
    const notice = await screen.findByText("Couldn't load the plugins from this server's folder.", {}, { timeout: 5000 })
    expect(screen.getByText('v1.0.0')).toBeInTheDocument() // the catalog is still there
    scope.localDown = false
    folders([LOCAL])
    await user.click(within(notice).getByRole('button', { name: 'Retry' }))
    expect(await screen.findByText('v1.3.0')).toBeInTheDocument()
    expect(notice).not.toBeInTheDocument()
  })

  it('names the folders that can’t be used, and why', async () => {
    folders([], [{ folder: 'my-bank', reason: 'securo-plugin.json isn’t valid JSON' }, { folder: null, reason: 'the directory can’t be read' }])
    list()
    const section = await screen.findByRole('region', { name: "Folders that can't be used as plugins" })
    expect(within(section).getByText('my-bank')).toBeInTheDocument()
    expect(within(section).getByText('securo-plugin.json isn’t valid JSON')).toBeInTheDocument()
    expect(within(section).getByText('Local plugins folder')).toBeInTheDocument()
  })

  it('keeps an installed copy in the list and its filters when its folder is gone', async () => {
    folders([{ ...LOCAL, id: 'me/bank', name: { en: 'My bank' }, installed_version: '1.3.0', installed_source: 'local', folder_missing: true }])
    const { user } = list()
    await screen.findByRole('link', { name: 'My bank' })
    await user.click(screen.getByRole('button', { name: /^Installed/ }))
    const row = screen.getByRole('link', { name: 'My bank' }).closest('li')!
    expect(within(row).getByText('Local')).toBeInTheDocument()
    expect(within(row).getByText('Installed')).toBeInTheDocument()
    expect(within(row).queryByRole('button')).not.toBeInTheDocument()
    expect(screen.queryByRole('link', { name: 'Ledger' })).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: /^Installed/ }))
    expect(screen.getByRole('link', { name: 'Ledger' })).toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: /^Local/ }))
    expect(screen.getByRole('link', { name: 'My bank' })).toBeInTheDocument()
    expect(screen.queryByRole('link', { name: 'Ledger' })).not.toBeInTheDocument()
  })

  it('says when an installed plugin is off, and offers nothing in its row', async () => {
    folders([{ ...LOCAL, installed_version: '1.3.0', installed_source: 'local', enabled: false }])
    list()
    const row = (await screen.findByText('Off')).closest('li')!
    expect(within(row).queryByRole('button')).not.toBeInTheDocument()
  })
})

describe('the plugin’s page', () => {
  const open = () => renderWithProviders(<PluginDetailPage />, { route: '/plugins/acme/ledger', path: '/plugins/:owner/:name' })
  const actions = async (first: string) => {
    await screen.findByRole('button', { name: first })
    return screen.getAllByRole('button').map((b) => b.textContent)
  }

  it('offers either copy when neither is installed', async () => {
    scope.shown = LOCAL
    open()
    expect(await actions('Install public version')).toEqual(['Install', 'Install public version'])
    expect(screen.queryByRole('link', { name: /View source/ })).not.toBeInTheDocument()
  })

  it('offers the folder’s copy beside the public one', async () => {
    const at = { installed_version: '1.0.0', installed_source: 'catalog' as const }
    scope.shown = { ...PUBLIC, ...at }
    scope.installed = [INSTALLED]
    folders([{ ...LOCAL, ...at }])
    open()
    expect(await actions('Use local copy')).toEqual(['Use local copy', 'Remove plugin'])
  })

  it('doesn’t offer a copy whose folder is gone', async () => {
    const at = { installed_version: '1.0.0', installed_source: 'catalog' as const }
    scope.shown = { ...PUBLIC, ...at }
    scope.installed = [INSTALLED]
    folders([{ ...LOCAL, ...at, folder_missing: true }])
    open()
    await vi.waitFor(() => expect(plugins.local).toHaveBeenCalled())
    expect(await actions('Remove plugin')).toEqual(['Remove plugin'])
  })

  it('says what a local copy stands in for, and what the catalog has since', async () => {
    const at = { installed_version: '1.3.0', installed_source: 'local' as const }
    scope.shown = { ...LOCAL, ...at, update_available: true }
    scope.installed = [{ ...INSTALLED, source: 'local', version: '1.3.0', public_version: '1.0.0' }]
    scope.catalog = [{ ...PUBLIC, version: '1.2.0', ...at }]
    open()
    expect(await actions('Disable local copy')).toEqual(['Update', 'Disable local copy', 'Remove plugin'])
    expect(await screen.findByText(/goes back to version 1\.0\.0\. The catalog has version 1\.2\.0\./)).toBeInTheDocument()
  })

  it('offers both ways back from off', async () => {
    const at = { installed_version: '1.3.0', installed_source: 'local' as const, enabled: false }
    scope.shown = { ...LOCAL, ...at }
    scope.installed = [{ ...INSTALLED, source: 'local', version: '1.3.0', enabled: false }]
    scope.catalog = [{ ...PUBLIC, ...at }]
    open()
    expect(await actions('Install public version')).toEqual(['Use local copy', 'Install public version', 'Remove plugin'])
    expect(screen.getByText('This plugin is off. Its connections and settings are kept.')).toBeInTheDocument()
  })

  it('can still turn off or remove a copy whose folder is gone', async () => {
    scope.installed = [{ ...INSTALLED, source: 'local', version: '1.3.0', integrations: [] }]
    scope.catalog = []
    open()
    await screen.findByText(/Its folder on this server can't be read/, {}, { timeout: 5000 })
    expect(await actions('Disable local copy')).toEqual(['Disable local copy', 'Remove plugin'])
  })

  it('offers the folder’s copy of a public plugin with the catalog out of reach', async () => {
    const at = { installed_version: '1.0.0', installed_source: 'catalog' as const }
    scope.installed = [{ ...INSTALLED, integrations: [] }]
    folders([{ ...LOCAL, ...at }])
    open()
    expect(await screen.findByRole('button', { name: 'Use local copy' }, { timeout: 5000 })).toBeInTheDocument()
    expect(screen.queryByText(/Its folder on this server can't be read/)).not.toBeInTheDocument()
  })

  it('makes no dead links out of a folder’s README', async () => {
    scope.shown = LOCAL
    open()
    expect(await screen.findByText('Guide')).toBeInTheDocument()
    expect(screen.queryByRole('link', { name: 'Guide' })).not.toBeInTheDocument()
    expect(screen.getByText('Chart').closest('a')).toBeNull()
  })

  it('shows its connections as paused while it is off, with only Remove', async () => {
    const at = { installed_version: '1.3.0', installed_source: 'local' as const, enabled: false }
    scope.shown = { ...LOCAL, ...at }
    scope.installed = [{ ...INSTALLED, source: 'local', version: '1.3.0', enabled: false }]
    scope.connections = [connection({ status: 'error', last_error: 'the service is down' })]
    renderWithProviders(<PluginDetailPage />, { route: '/plugins/acme/ledger?tab=connections', path: '/plugins/:owner/:name' })
    const row = (await screen.findByText('Main')).closest('li')!
    expect(within(row).getByText('Paused')).toBeInTheDocument()
    expect(within(row).getByText('Its plugin is off.')).toBeInTheDocument()
    expect(within(row).queryByText('the service is down')).not.toBeInTheDocument()
    expect(within(row).getAllByRole('button').map((b) => b.getAttribute('aria-label'))).toEqual(['Remove Main'])
    expect(screen.queryByRole('button', { name: 'Add connection' })).not.toBeInTheDocument()
  })

  it.each(['with its folder', 'without its folder'])(
    'keeps the connections in reach when the copy in use brings no integrations (%s)',
    async (folder) => {
      const at = { installed_version: '1.3.0', installed_source: 'local' as const }
      scope.shown = folder === 'with its folder' ? { ...LOCAL, ...at } : null
      scope.installed = [{ ...INSTALLED, source: 'local', version: '1.3.0', public_version: '1.0.0', integrations: [] }]
      scope.connections = [connection({})]
      renderWithProviders(<PluginDetailPage />, { route: '/plugins/acme/ledger?tab=connections', path: '/plugins/:owner/:name' })
      const row = (await screen.findByText('Main', {}, { timeout: 5000 })).closest('li')!
      expect(within(row).getByText('Paused')).toBeInTheDocument()
      expect(within(row).getByRole('button', { name: 'Remove Main' })).toBeInTheDocument()
      expect(screen.queryByRole('button', { name: 'Add connection' })).not.toBeInTheDocument()
    },
  )

  it('shows a connection only the other copy supports as paused, and the rest as they are', async () => {
    const at = { installed_version: '1.0.0', installed_source: 'catalog' as const }
    scope.shown = { ...PUBLIC, ...at }
    scope.installed = [INSTALLED]
    scope.connections = [
      connection({}),
      connection({
        id: 'c-2', name: 'Other', integration: 'extra', integration_name: { en: 'Extra accounts' }, syncs_as_bank: true,
        routines: [{ key: 'watch', every_minutes: 60, last_run_at: null, last_error: null }],
      }),
    ]
    const { user } = renderWithProviders(<PluginDetailPage />, { route: '/plugins/acme/ledger?tab=connections', path: '/plugins/:owner/:name' })
    const waiting = (await screen.findByText('Other')).closest('li')!
    expect(within(waiting).getByText(/The version in use doesn't support it/)).toBeInTheDocument()
    expect(within(waiting).queryByRole('button', { name: 'Sync now' })).not.toBeInTheDocument()
    // Named as people know it, never by its key, and without the routines only the other copy has.
    expect(within(waiting).getByText(/^Extra accounts/)).toBeInTheDocument()
    expect(within(waiting).queryByText('watch')).not.toBeInTheDocument()
    // It is a bank all the same: removing it archives its assets, and says so.
    await user.click(within(waiting).getByRole('button', { name: 'Remove Other' }))
    expect(await screen.findByText(/its assets are archived/)).toBeInTheDocument()
    await user.keyboard('{Escape}')
    const running = screen.getByText('Main').closest('li')!
    expect(within(running).getByRole('button', { name: 'Sync now' })).toBeInTheDocument()
  })
})

function connection(changes: Record<string, unknown>) {
  return {
    id: 'c-1', plugin_id: 'acme/ledger', integration: 'keys', name: 'Main', status: 'active', config: {},
    secret_fields: [], last_sync_at: null, last_error: null, routines: [], ...changes,
  }
}

describe('the preview', () => {
  const PLAN: PluginPlan = {
    action: 'disable', plugin_id: 'acme/ledger', version: '1.0.0', commit: 'a'.repeat(40), token: 't'.repeat(64),
    create: [], update: [], delete: [], keep: [], release: [], existing: [], unresolved: [], default_categories: [],
    code: null, themes: null, whats_new: [], repository: null,
  }
  const consent = { network: [], api_scopes: [], integrations: [], new_hosts: [], new_scopes: [], connections: 2 }
  const over = () => {
    const at = { installed_version: '1.3.0', installed_source: 'local' as const }
    scope.shown = { ...LOCAL, ...at }
    scope.installed = [{ ...INSTALLED, source: 'local', version: '1.3.0', public_version: '1.0.0' }]
    scope.catalog = [{ ...PUBLIC, version: '1.2.0', ...at }]
    return renderWithProviders(<PluginDetailPage />, { route: '/plugins/acme/ledger', path: '/plugins/:owner/:name' })
  }

  it('of going back says to what, what isn’t undone and what pauses', async () => {
    scope.plan = () => ({ ...PLAN, code: { ...consent, waiting: 1 } })
    const { user } = over()
    await user.click(await screen.findByRole('button', { name: 'Disable local copy' }))
    const dialog = await screen.findByRole('dialog', { name: 'Disable the local copy of Ledger?' })
    expect(await within(dialog).findByText(/goes back to version 1\.0\.0\. Data the local copy saved/)).toBeInTheDocument()
    expect(within(dialog).getByText('Connections that pause and are kept: 1')).toBeInTheDocument()
    await user.click(within(dialog).getByRole('button', { name: 'Disable' }))
    expect(plugins.apply).toHaveBeenCalledWith('acme/ledger', expect.objectContaining({ action: 'disable' }), undefined)
  })

  it('of turning off says what stays, and asks for no consent to run code', async () => {
    scope.plan = () => ({ ...PLAN, turns_off: true, code: { ...consent, runs_code: false, waiting: 2 } })
    const { user } = over()
    await user.click(await screen.findByRole('button', { name: 'Disable local copy' }))
    const dialog = await screen.findByRole('dialog')
    expect(await within(dialog).findByText(/The plugin stops running in this workspace/)).toBeInTheDocument()
    expect(within(dialog).queryByText(/runs code on your server/)).not.toBeInTheDocument()
  })

  it('offers the catalog’s version when the old one can’t come back', async () => {
    scope.plan = (_id, action) => {
      if (action === 'install') return { ...PLAN, action: 'install', version: '1.2.0' }
      throw Object.assign(new Error('lost'), { response: { status: 409, data: { detail: { code: 'public_version_lost' } } } })
    }
    const { user } = over()
    await user.click(await screen.findByRole('button', { name: 'Disable local copy' }))
    const dialog = await screen.findByRole('dialog')
    expect(await within(dialog).findByText(/Version 1\.0\.0 can't be brought back/, {}, { timeout: 5000 })).toBeInTheDocument()
    await user.click(within(dialog).getByRole('button', { name: 'Install public version' }))
    expect(await screen.findByRole('dialog', { name: 'Install Ledger?' })).toBeInTheDocument()
    expect(plugins.plan).toHaveBeenLastCalledWith('acme/ledger', 'install', 'catalog')
  })
})

describe('the helpers', () => {
  it('believe the folder, not an older catalog answer, on which copy is installed', () => {
    const stale = { ...PUBLIC, installed_version: '1.0.0', installed_source: 'catalog' as const }
    const now = { ...LOCAL, installed_version: '1.3.0', installed_source: 'local' as const }
    expect(withLocal([stale], [now]).map((e) => e.source)).toEqual(['local'])
    const [back] = withLocal([{ ...PUBLIC, installed_version: '1.3.0', installed_source: 'local' }], [{ ...LOCAL, installed_version: '1.0.0', installed_source: 'catalog' }])
    expect([back.source, back.installed_source, back.installed_version]).toEqual(['catalog', 'catalog', '1.0.0'])
  })

  it('put folders first, and leave the catalog alone without any', () => {
    const catalog = [PUBLIC]
    expect(withLocal(catalog, [])).toBe(catalog)
    const other = { ...LOCAL, id: 'me/bank' }
    expect(withLocal(catalog, [other]).map((e) => [e.id, e.has_local])).toEqual([['me/bank', true], ['acme/ledger', undefined]])
  })
})
