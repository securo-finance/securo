import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor, within } from '@testing-library/react'

import { PluginConnectionDialog, PluginConnections } from '@/components/plugin-connections'
import { WorkspaceContext } from '@/contexts/workspace-context'
import { renderWithProviders, t } from '@/test/utils'
import type { InstalledPlugin, PluginConnection, PluginField } from '@/types'

vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }))

const api = vi.hoisted(() => ({
  plugins: { connections: vi.fn(), connect: vi.fn(), updateValues: vi.fn(), authorize: vi.fn() },
}))
vi.mock('@/lib/api', () => api)

const ACCOUNTS: PluginField = {
  key: 'accounts',
  label: { en: 'Accounts' },
  secret: false,
  required: true,
  type: 'choice',
  options: [
    { value: 'all', label: { en: 'All accounts' } },
    { value: 'business', label: { en: 'Business' } },
  ],
  default: 'all',
}
const REGION: PluginField = {
  key: 'region',
  label: { en: 'Region' },
  secret: false,
  required: false,
  type: 'choice',
  options: [{ value: 'eu', label: { en: 'Europe' } }],
}

function plugin(fields: PluginField[], auth: 'credentials' | 'oauth' = 'credentials'): InstalledPlugin {
  return {
    plugin_id: 'acme/bank',
    name: { en: 'Bank' },
    version: '1.0.0',
    commit: '1'.repeat(40),
    installed_at: '2026-12-31T00:00:00Z',
    integrations: [{ key: 'bank', name: { en: 'Bank' }, auth, fields, sync_minutes: 60 }],
    network: [],
    api_scopes: [],
    redirect_uri: null,
  }
}

function connection(config: PluginConnection['config'], over: Partial<PluginConnection> = {}): PluginConnection {
  return {
    id: 'c1',
    plugin_id: 'acme/bank',
    integration: 'bank',
    name: 'Main',
    status: 'active',
    config,
    secret_fields: [],
    sync_minutes: 60,
    last_sync_at: null,
    last_error: null,
    created_at: '2026-12-31T00:00:00Z',
    ...over,
  }
}

const workspace = { current: { id: 'ws' }, canManage: true, canWrite: true, hasModule: () => false } as unknown as NonNullable<
  React.ContextType<typeof WorkspaceContext>
>

function renderDialog(fields: PluginField[], existing?: PluginConnection, auth: 'credentials' | 'oauth' = 'credentials') {
  return renderWithProviders(
    <WorkspaceContext.Provider value={workspace}>
      <PluginConnectionDialog plugin={plugin(fields, auth)} connection={existing} onClose={() => {}} onDone={() => {}} />
    </WorkspaceContext.Provider>,
  )
}

const dropdown = (name: RegExp) => screen.getByRole('combobox', { name })
const saveButton = () => screen.getByRole('button', { name: t('common.save') })

beforeEach(() => {
  Object.values(api.plugins).forEach((fn) => fn.mockReset())
  api.plugins.connect.mockResolvedValue({ connection: connection({}), authorize_url: null })
  api.plugins.updateValues.mockResolvedValue(connection({}))
})

describe('a choice in a plugin connection form', () => {
  it('opens on its default and sends what is picked', async () => {
    const { user } = renderDialog([ACCOUNTS, REGION])
    expect(dropdown(/Accounts/)).toHaveTextContent('All accounts')
    expect(dropdown(/Region/)).toHaveTextContent(t('plugins.connections.choiceNone'))
    await user.click(dropdown(/Accounts/))
    // A required choice offers no "None".
    expect(screen.queryByRole('option', { name: t('plugins.connections.choiceNone') })).not.toBeInTheDocument()
    await user.click(screen.getByRole('option', { name: 'Business' }))
    await user.click(screen.getByRole('button', { name: t('plugins.connections.connect') }))
    await waitFor(() =>
      expect(api.plugins.connect).toHaveBeenCalledWith({
        plugin_id: 'acme/bank', integration: 'bank', name: '', values: { accounts: 'business', region: '' },
      }),
    )
  })

  it('sends a default left as it was', async () => {
    const { user } = renderDialog([ACCOUNTS])
    await user.click(screen.getByRole('button', { name: t('plugins.connections.connect') }))
    await waitFor(() => expect(api.plugins.connect).toHaveBeenCalledWith(expect.objectContaining({ values: { accounts: 'all' } })))
  })

  it("can't connect until a required choice with no default is made", async () => {
    const { user } = renderDialog([{ ...ACCOUNTS, default: null }])
    const connect = screen.getByRole('button', { name: t('plugins.connections.connect') })
    expect(dropdown(/Accounts/)).toHaveTextContent(t('plugins.connections.choicePlaceholder'))
    expect(connect).toBeDisabled()
    await user.click(dropdown(/Accounts/))
    await user.click(screen.getByRole('option', { name: 'Business' }))
    expect(connect).toBeEnabled()
  })

  it('shows the current choice on edit, and None clears an optional one', async () => {
    const { user } = renderDialog([ACCOUNTS, REGION], connection({ accounts: 'business', region: 'eu' }))
    expect(dropdown(/Accounts/)).toHaveTextContent('Business')
    expect(dropdown(/Region/)).toHaveTextContent('Europe')
    await user.click(dropdown(/Region/))
    await user.click(screen.getByRole('option', { name: t('plugins.connections.choiceNone') }))
    await user.click(saveButton())
    await waitFor(() =>
      expect(api.plugins.updateValues).toHaveBeenCalledWith('c1', { name: 'Main', values: { accounts: 'business', region: '' } }),
    )
  })

  it('leaves an optional choice empty on edit, instead of picking its default', () => {
    renderDialog([{ ...REGION, default: 'eu' }], connection({}))
    expect(dropdown(/Region/)).toHaveTextContent(t('plugins.connections.choiceNone'))
  })

  it.each([
    ['required', ACCOUNTS, 'Accounts', 'Business'],
    ['optional', REGION, 'Region', 'Europe'],
  ])('asks again for a %s choice that is no longer offered', async (_, field, label, option) => {
    const { user } = renderDialog([field], connection({ [field.key]: 'gone' }))
    const trigger = dropdown(new RegExp(label))
    expect(trigger).toHaveTextContent(t('plugins.connections.choicePlaceholder'))
    expect(trigger).toHaveAccessibleDescription(t('plugins.connections.choiceGone', { field: label }))
    expect(saveButton()).toBeDisabled()
    await user.click(trigger)
    await user.click(screen.getByRole('option', { name: option }))
    expect(saveButton()).toBeEnabled()
  })
})

describe('values an update left where a choice is not read', () => {
  it.each([
    ['a file', connection({ accounts: { name: 'a.csv', size: 3 } })],
    ['a secret', connection({}, { secret_fields: ['accounts'] })],
  ])('asks again for what was %s, instead of picking the default', (_, existing) => {
    renderDialog([ACCOUNTS], existing)
    expect(dropdown(/Accounts/)).toHaveTextContent(t('plugins.connections.choicePlaceholder'))
    expect(saveButton()).toBeDisabled()
  })
})

describe('editing a sign-in connection', () => {
  const KEY: PluginField = { key: 'client', label: { en: 'Client ID' }, secret: false, required: true }

  it('saves another choice without signing in again', async () => {
    const { user } = renderDialog([ACCOUNTS], connection({ accounts: 'all' }), 'oauth')
    await user.click(dropdown(/Accounts/))
    await user.click(screen.getByRole('option', { name: 'Business' }))
    await user.click(saveButton())
    await waitFor(() => expect(api.plugins.updateValues).toHaveBeenCalled())
    expect(api.plugins.authorize).not.toHaveBeenCalled()
  })

  it('signs in again with new keys', async () => {
    api.plugins.authorize.mockRejectedValue(new Error('runner down'))
    const { user } = renderDialog([KEY, ACCOUNTS], connection({ client: 'old', accounts: 'all' }), 'oauth')
    expect(saveButton()).toBeInTheDocument()
    await user.type(screen.getByLabelText('Client ID'), 'new')
    await user.click(screen.getByRole('button', { name: t('plugins.connections.continueSignIn') }))
    await waitFor(() => expect(api.plugins.authorize).toHaveBeenCalledWith('c1'))
  })

  it.each(['needs_auth', 'error'] as const)('signs in again when it is %s', (status) => {
    renderDialog([ACCOUNTS], connection({ accounts: 'all' }, { status }), 'oauth')
    expect(screen.getByRole('button', { name: t('plugins.connections.continueSignIn') })).toBeInTheDocument()
  })
})

describe('the connection list', () => {
  async function renderList(installed: InstalledPlugin, existing: PluginConnection) {
    api.plugins.connections.mockResolvedValue([existing])
    renderWithProviders(
      <WorkspaceContext.Provider value={workspace}>
        <PluginConnections plugin={installed} />
      </WorkspaceContext.Provider>,
    )
    return within(await screen.findByRole('listitem'))
  }

  it('asks to choose again in place of the error', async () => {
    const row = await renderList(
      plugin([ACCOUNTS]),
      connection({ accounts: 'gone' }, { status: 'error', last_error: 'the option is no longer offered' }),
    )
    expect(row.getByText(t('plugins.connections.choiceGone', { field: 'Accounts' }))).toBeInTheDocument()
    expect(row.queryByText('the option is no longer offered')).not.toBeInTheDocument()
  })

  it.each(['active', 'needs_auth'] as const)('offers Edit on a sign-in connection with a choice (%s)', async (status) => {
    const row = await renderList(plugin([ACCOUNTS], 'oauth'), connection({ accounts: 'all' }, { status }))
    expect(row.getByRole('button', { name: t('plugins.connections.edit') })).toBeInTheDocument()
  })

  it('offers no Edit on a sign-in connection without one', async () => {
    const row = await renderList(plugin([], 'oauth'), connection({}))
    expect(row.queryByRole('button', { name: t('plugins.connections.edit') })).not.toBeInTheDocument()
  })
})
