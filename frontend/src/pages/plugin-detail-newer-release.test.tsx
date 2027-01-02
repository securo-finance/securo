import { fireEvent, screen, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import PluginDetailPage from './plugin-detail'
import { renderWithProviders } from '@/test/utils'
import type { PluginCatalogEntry } from '@/types'

const ENTRY: PluginCatalogEntry = {
  id: 'maria/casa',
  owner: 'maria',
  repository: 'https://github.com/maria/casa',
  release: 'v1.0.0',
  commit: 'a'.repeat(40),
  name: { en: 'Home' },
  description: { en: 'Categories for a home.' },
  version: '1.0.0',
  license: 'MIT',
  min_securo_version: '0.20.0',
  contributes: { rules: 1 },
  locales: ['en'],
  topics: [],
  stars: 0,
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
  installed_version: null,
  update_available: false,
}

const scope = vi.hoisted(() => ({ entry: null as unknown, releases: [] as unknown[], whatsNew: [] as string[] }))

vi.mock('@/contexts/workspace-context', () => ({
  useWorkspace: () => ({ canWrite: true, current: { id: 'ws-1' } }),
}))
vi.mock('@/lib/api', () => ({
  plugins: {
    details: vi.fn(async () => ({ plugin: scope.entry, readme: null, contents: null, releases: scope.releases, whats_new: scope.whatsNew })),
    installed: vi.fn(async () => []),
  },
}))

function open(entry: PluginCatalogEntry) {
  scope.entry = entry
  return renderWithProviders(<PluginDetailPage />, { route: '/plugins/maria/casa', path: '/plugins/:owner/:name' })
}

beforeEach(() => {
  scope.releases = []
  scope.whatsNew = []
})

describe('a plugin whose newest release needs a newer Securo', () => {
  it('offers the release that runs and says what upgrading brings', async () => {
    open({ ...ENTRY, newer_version: '1.1.0', newer_min_securo_version: '0.21.0' })

    expect(await screen.findByRole('button', { name: 'Install' })).toBeEnabled()
    expect(screen.getByText('Version 1.1.0 needs Securo 0.21.0 or newer.')).toBeInTheDocument()
  })

  it('says nothing when the release offered is the newest', async () => {
    open(ENTRY)

    await screen.findByRole('button', { name: 'Install' })
    expect(screen.queryByText(/needs Securo .* or newer/)).not.toBeInTheDocument()
  })
})

describe("a plugin's releases", () => {
  const RELEASES = ['1.0.0', '0.9.0', '0.8.0'].map((version) => ({
    version, release: `v${version}`, published_at: null, notes: `Notes of ${version}.`,
  }))

  it('are all in their own tab, with the installed one marked', async () => {
    scope.releases = RELEASES
    open({ ...ENTRY, installed_version: '0.9.0' })

    fireEvent.click(await screen.findByRole('tab', { name: 'Releases' }))
    const items = screen.getAllByRole('listitem')
    expect(items).toHaveLength(3)
    expect(items[1]).toHaveTextContent('Notes of 0.9.0.')
    expect(items[1]).toHaveTextContent('Installed')
  })

  it('have no tab when the catalog has none', async () => {
    open(ENTRY)

    await screen.findByRole('tab', { name: 'Overview' })
    expect(screen.queryByRole('tab', { name: 'Releases' })).not.toBeInTheDocument()
  })

  it('that an update brings are one press away, beside Update', async () => {
    scope.releases = RELEASES
    scope.whatsNew = ['1.0.0']
    open({ ...ENTRY, installed_version: '0.9.0', update_available: true })

    expect(await screen.findByRole('button', { name: 'Update' })).toBeEnabled()
    fireEvent.click(screen.getByRole('button', { name: "What's new" }))
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getAllByRole('listitem')).toHaveLength(1)
    expect(dialog).toHaveTextContent('Notes of 1.0.0.')
  })

  it('are not offered as news when the update is refused', async () => {
    scope.releases = RELEASES
    scope.whatsNew = ['1.0.0']
    open({ ...ENTRY, installed_version: '0.9.0', update_available: true, revoked: true })

    await screen.findByRole('tab', { name: 'Releases' })
    expect(screen.queryByRole('button', { name: /What's new/ })).not.toBeInTheDocument()
  })
})
