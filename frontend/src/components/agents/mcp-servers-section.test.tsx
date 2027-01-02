import { fireEvent, screen, waitFor, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { renderWithProviders } from '@/test/utils'
import type { McpServer } from '@/lib/api'

const api = vi.hoisted(() => ({
  list: vi.fn(),
  create: vi.fn(),
  update: vi.fn(),
  remove: vi.fn(),
  check: vi.fn(),
}))
const role = vi.hoisted(() => ({ canManage: true }))
const flags = vi.hoisted(() => ({ pluginsEnabled: true }))
vi.mock('@/hooks/use-feature-flags', () => ({ useFeatureFlags: () => flags }))
const icons = vi.hoisted(() => ({ enabledWith: [] as boolean[] }))
vi.mock('@/hooks/use-plugin-icons', () => ({
  usePluginIcons: (enabled: boolean) => {
    icons.enabledWith.push(enabled)
    return new Map([['securo-finance/firecrawl', '/api/plugins/icons/abc.png']])
  },
}))
vi.mock('@/lib/api', () => ({ agents: { mcpServers: api } }))
vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }))
vi.mock('@/contexts/workspace-context', () => ({ useWorkspace: () => ({ canManage: role.canManage }) }))

import { McpServersSection } from './mcp-servers-section'

const server = (over: Partial<McpServer>): McpServer => ({
  id: null, name: 'securo', label: 'Securo', source: 'builtin', address: '', enabled: true, ready: true,
  plugin_id: null, description: null, header_name: null, has_secret: false, fields: [],
  tool_count: null, last_error: null, checked_at: null, ...over,
})

const builtin = server({})
const firecrawl = server({
  id: 's2', name: 'firecrawl', label: 'Firecrawl', source: 'plugin', plugin_id: 'securo-finance/firecrawl',
  address: 'https://mcp.firecrawl.dev', ready: false, description: 'Search and read web pages',
  fields: [{ key: 'api_key', label: 'API key', secret: true, required: true, value: null, filled: false }],
})
const manual = server({
  id: 's3', name: 'web-tools', label: 'Web tools', source: 'manual', address: 'https://tools.example',
  header_name: 'X-Api-Key', has_secret: true, tool_count: 2,
})

describe('McpServersSection', () => {
  beforeEach(() => {
    role.canManage = true
    flags.pluginsEnabled = true
    Object.values(api).forEach((fn) => fn.mockReset())
    api.list.mockResolvedValue([builtin, firecrawl, manual])
  })

  it('lists every server with where it comes from and how it stands', async () => {
    renderWithProviders(<McpServersSection />)
    const securo = await screen.findByTestId('mcp-server-securo')
    expect(securo).toHaveTextContent('Built in')
    expect(within(securo).queryByRole('button', { name: 'Check' })).not.toBeInTheDocument()
    expect(screen.getByTestId('mcp-server-firecrawl')).toHaveTextContent('From a plugin')
    expect(screen.getByTestId('mcp-server-firecrawl')).toHaveTextContent('Needs setup')
    expect(screen.getByTestId('mcp-server-web-tools')).toHaveTextContent('Tools: 2')
  })

  it('adds a server by hand, with the header it needs, and shows it', async () => {
    api.list.mockResolvedValue([builtin, firecrawl])
    api.create.mockImplementation(async () => {
      api.list.mockResolvedValue([builtin, firecrawl, manual])
      return manual
    })
    renderWithProviders(<McpServersSection />)
    await screen.findByTestId('mcp-server-firecrawl')
    expect(screen.queryByTestId('mcp-server-web-tools')).not.toBeInTheDocument()
    fireEvent.click(await screen.findByRole('button', { name: 'Add server' }))
    fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'Web tools' } })
    fireEvent.change(screen.getByLabelText('Address'), { target: { value: 'https://tools.example/mcp' } })
    fireEvent.change(screen.getByLabelText('Header'), { target: { value: 'X-Api-Key' } })
    fireEvent.change(screen.getByLabelText('Header value'), { target: { value: 'k1' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() =>
      expect(api.create).toHaveBeenCalledWith({
        label: 'Web tools', url: 'https://tools.example/mcp', header_name: 'X-Api-Key', header_value: 'k1',
      }),
    )
    // Saved: the dialog closes and the list shows the new server.
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(await screen.findByTestId('mcp-server-web-tools')).toHaveTextContent('Tools: 2')
  })

  it('sets up a plugin server with the fields its plugin asks for', async () => {
    const ready = { ...firecrawl, ready: true, fields: [{ ...firecrawl.fields[0], filled: true }] }
    api.update.mockImplementation(async () => {
      api.list.mockResolvedValue([builtin, ready, manual])
      return ready
    })
    renderWithProviders(<McpServersSection />)
    const row = await screen.findByTestId('mcp-server-firecrawl')
    fireEvent.click(within(row).getByRole('button', { name: 'Set up' }))
    expect(screen.getByText(/sent only to https:\/\/mcp\.firecrawl\.dev/)).toBeInTheDocument()
    const save = screen.getByRole('button', { name: 'Save' })
    expect(save).toBeDisabled()
    fireEvent.change(screen.getByLabelText('API key'), { target: { value: 'fc-1' } })
    fireEvent.click(save)
    await waitFor(() => expect(api.update).toHaveBeenCalledWith('s2', { values: { api_key: 'fc-1' } }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    await waitFor(() => expect(screen.getByTestId('mcp-server-firecrawl')).not.toHaveTextContent('Needs setup'))
    expect(within(screen.getByTestId('mcp-server-firecrawl')).getByRole('button', { name: 'Edit' })).toBeInTheDocument()
  })

  it('shows the tools a check found', async () => {
    api.check.mockResolvedValue({
      server: { ...manual, tool_count: 2 },
      tools: [{ name: 'web_search', description: 'Search' }, { name: 'read_page', description: 'Read' }],
    })
    renderWithProviders(<McpServersSection />)
    const row = await screen.findByTestId('mcp-server-web-tools')
    fireEvent.click(within(row).getByRole('button', { name: 'Check' }))
    const found = await within(row).findByTestId('mcp-server-tools')
    expect(found).toHaveTextContent('web_search')
    expect(found).toHaveTextContent('read_page')
  })

  it('asks before removing a server added by hand, never one from a plugin', async () => {
    api.remove.mockImplementation(async () => {
      api.list.mockResolvedValue([builtin, firecrawl])
    })
    renderWithProviders(<McpServersSection />)
    const plugin = await screen.findByTestId('mcp-server-firecrawl')
    expect(within(plugin).queryByRole('button', { name: 'Remove' })).not.toBeInTheDocument()
    fireEvent.click(within(screen.getByTestId('mcp-server-web-tools')).getByRole('button', { name: 'Remove' }))
    expect(api.remove).not.toHaveBeenCalled()
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Remove' }))
    await waitFor(() => expect(api.remove).toHaveBeenCalledWith('s3'))
    await waitFor(() => expect(screen.queryByTestId('mcp-server-web-tools')).not.toBeInTheDocument())
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  })

  it("shows a plugin server with its plugin's icon, and a server added by hand without one", async () => {
    const { container } = renderWithProviders(<McpServersSection />)
    const plugin = await screen.findByTestId('mcp-server-firecrawl')
    expect(plugin.querySelector('img')).toHaveAttribute('src', '/api/plugins/icons/abc.png')
    expect(screen.getByTestId('mcp-server-web-tools').querySelector('img')).toBeNull()
    expect(container).toBeTruthy()
  })

  it('reads the catalog for icons only when plugins are on and a plugin server is listed', async () => {
    icons.enabledWith = []
    api.list.mockResolvedValue([builtin, manual])
    renderWithProviders(<McpServersSection />)
    await screen.findByTestId('mcp-server-web-tools')
    expect(icons.enabledWith.every((e) => e === false)).toBe(true)
  })

  it('names each switch after its server', async () => {
    renderWithProviders(<McpServersSection />)
    expect(await screen.findByRole('switch', { name: 'Web tools' })).toBeChecked()
    expect(screen.getByRole('switch', { name: 'Firecrawl' })).toBeInTheDocument()
  })

  it('points at plugins only when plugins are on', async () => {
    flags.pluginsEnabled = false
    renderWithProviders(<McpServersSection />)
    await screen.findByTestId('mcp-server-web-tools')
    expect(screen.queryByRole('button', { name: 'Browse plugins' })).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Add server' })).toBeInTheDocument()
  })

  it('offers no edit for a plugin server with nothing to fill in', async () => {
    api.list.mockResolvedValue([builtin, server({
      id: 's4', name: 'deepwiki', label: 'DeepWiki', source: 'plugin', plugin_id: 'securo-finance/deepwiki',
      address: 'https://mcp.deepwiki.com', fields: [],
    })])
    renderWithProviders(<McpServersSection />)
    const row = await screen.findByTestId('mcp-server-deepwiki')
    expect(within(row).getByRole('button', { name: 'Check' })).toBeInTheDocument()
    expect(within(row).queryByRole('button', { name: 'Edit' })).not.toBeInTheDocument()
  })

  it('lets someone who cannot manage the workspace only look', async () => {
    role.canManage = false
    renderWithProviders(<McpServersSection />)
    await screen.findByTestId('mcp-server-web-tools')
    expect(screen.queryByRole('button', { name: 'Add server' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Check' })).not.toBeInTheDocument()
    expect(screen.queryByRole('switch')).not.toBeInTheDocument()
  })
})
