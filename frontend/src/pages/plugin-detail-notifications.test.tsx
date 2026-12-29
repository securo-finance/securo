import { screen, within } from '@testing-library/react'
import { expect, it, vi } from 'vitest'

import PluginDetailPage from './plugin-detail'
import { renderWithProviders } from '@/test/utils'
import type { PluginCatalogEntry, PluginContents } from '@/types'

const ENTRY: PluginCatalogEntry = {
  id: 'acme/wise',
  owner: 'acme',
  repository: 'https://github.com/acme/securo-wise',
  release: 'v1.0.0',
  commit: 'a'.repeat(40),
  name: { en: 'Wise' },
  description: { en: 'Syncs a Wise account.' },
  version: '1.0.0',
  license: 'MIT',
  min_securo_version: '0.20.0',
  contributes: { integrations: 1, notifications: 2 },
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

const CONTENTS: PluginContents = {
  category_groups: [],
  categories: [],
  rules: [],
  notifications: [
    { key: 'needs-review', name: { en: 'Something to add by hand' }, description: { en: 'A payment it could not record' }, mode: 'event' },
    { key: 'token-expiring', name: { en: 'Token about to expire' }, description: null, mode: 'condition' },
  ],
}

vi.mock('@/contexts/workspace-context', () => ({
  useWorkspace: () => ({ canWrite: true, current: { id: 'ws-1' } }),
}))
vi.mock('@/lib/api', () => ({
  plugins: {
    details: vi.fn(async () => ({ plugin: ENTRY, readme: null, releases: [], whats_new: [], contents: CONTENTS })),
    installed: vi.fn(async () => []),
  },
}))

it('lists the notifications a plugin can raise before it is installed, and how long each lasts', async () => {
  const { user } = renderWithProviders(<PluginDetailPage />, { route: '/plugins/acme/wise', path: '/plugins/:owner/:name' })
  await user.click(await screen.findByRole('tab', { name: /What's inside/ }))
  expect(screen.getByRole('heading', { name: /Notifications/ })).toBeInTheDocument()
  const [review, token] = screen.getAllByTestId('plugin-detail-notification')
  expect(within(review).getByText('Something to add by hand')).toBeInTheDocument()
  expect(within(review).getByText('A payment it could not record')).toBeInTheDocument()
  expect(within(review).getByText('Told once')).toBeInTheDocument()
  expect(within(token).getByText('While it lasts')).toBeInTheDocument()
})
