import { screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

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

const scope = vi.hoisted(() => ({ entry: null as unknown }))

vi.mock('@/contexts/workspace-context', () => ({
  useWorkspace: () => ({ canWrite: true, current: { id: 'ws-1' } }),
}))
vi.mock('@/lib/api', () => ({
  plugins: {
    details: vi.fn(async () => ({ plugin: scope.entry, readme: null, contents: null })),
    installed: vi.fn(async () => []),
  },
}))

function open(entry: PluginCatalogEntry) {
  scope.entry = entry
  return renderWithProviders(<PluginDetailPage />, { route: '/plugins/maria/casa', path: '/plugins/:owner/:name' })
}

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
