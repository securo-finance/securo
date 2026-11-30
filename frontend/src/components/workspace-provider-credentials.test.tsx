import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor, within } from '@testing-library/react'
import { toast } from 'sonner'

import { admin, type WorkspaceProviderCredentialStatus } from '@/lib/api'
import { renderWithProviders } from '@/test/utils'

import { WorkspaceProviderCredentials } from './workspace-provider-credentials'

vi.mock('@/lib/api', () => ({
  admin: {
    workspaceProviderCredentials: vi.fn(),
    setWorkspaceProviderCredentials: vi.fn(),
    removeWorkspaceProviderCredentials: vi.fn(),
  },
}))
vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }))

const shared: WorkspaceProviderCredentialStatus = {
  workspace_id: 'ws-shared',
  name: 'Mom',
  creator_email: 'mom@example.com',
  connections: 0,
  has_credentials: false,
  invalid: false,
}
const FIELDS = ['pluggy_client_id', 'pluggy_client_secret']
const own: WorkspaceProviderCredentialStatus = {
  ...shared,
  workspace_id: 'ws-own',
  name: 'Mine',
  creator_email: 'me@example.com',
  has_credentials: true,
}

beforeEach(() => {
  vi.clearAllMocks()
  vi.mocked(admin.workspaceProviderCredentials).mockResolvedValue([shared, own])
  vi.mocked(admin.setWorkspaceProviderCredentials).mockResolvedValue()
  vi.mocked(admin.removeWorkspaceProviderCredentials).mockResolvedValue()
})

describe('Pluggy clients by workspace', () => {
  it('saves a client for the chosen workspace only once both fields are filled', async () => {
    const { user } = renderWithProviders(<WorkspaceProviderCredentials provider="pluggy" fields={FIELDS} canStoreSecrets />)

    await user.click(await screen.findByRole('button', { name: /: Mom$/ }))
    const form = screen.getByRole('form', { name: 'Mom' })
    const [clientId, clientSecret] = Array.from(form.querySelectorAll('input'))
    const save = within(form).getByRole('button', { name: /save/i })

    await user.type(clientId, 'mom-client')
    expect(save).toBeDisabled()
    await user.type(clientSecret, 'mom-secret')
    await user.click(save)

    await waitFor(() =>
      expect(admin.setWorkspaceProviderCredentials).toHaveBeenCalledWith('pluggy', 'ws-shared', {
        pluggy_client_id: 'mom-client',
        pluggy_client_secret: 'mom-secret',
      }),
    )
  })

  it('explains why a workspace with connections cannot move to another client', async () => {
    vi.mocked(admin.removeWorkspaceProviderCredentials).mockRejectedValue({ response: { status: 409, data: { detail: 'provider_account_change' } } })
    const { user } = renderWithProviders(<WorkspaceProviderCredentials provider="pluggy" fields={FIELDS} canStoreSecrets />)

    await user.click(await screen.findByRole('button', { name: 'Remove: Mine' }))
    await user.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Remove' }))

    await waitFor(() => expect(admin.removeWorkspaceProviderCredentials).toHaveBeenCalledWith('pluggy', 'ws-own'))
    await waitFor(() => expect(toast.error).toHaveBeenCalledTimes(1))
    expect(vi.mocked(toast.error).mock.calls[0][0]).toMatch(/connections/i)
  })

  it('confirms a removal with Remove, not Delete', async () => {
    const { user } = renderWithProviders(<WorkspaceProviderCredentials provider="pluggy" fields={FIELDS} canStoreSecrets />)

    await user.click(await screen.findByRole('button', { name: 'Remove: Mine' }))
    const dialog = screen.getByRole('dialog')
    expect(within(dialog).queryByRole('button', { name: /delete/i })).not.toBeInTheDocument()
    await user.click(within(dialog).getByRole('button', { name: 'Remove' }))

    await waitFor(() => expect(admin.removeWorkspaceProviderCredentials).toHaveBeenCalledWith('pluggy', 'ws-own'))
  })

  it('filters the workspaces by name or creator email', async () => {
    const { user } = renderWithProviders(<WorkspaceProviderCredentials provider="pluggy" fields={FIELDS} canStoreSecrets />)
    const search = await screen.findByRole('searchbox', { name: 'Search workspaces' })

    await user.type(search, 'mi')
    expect(screen.getByText('Mine')).toBeInTheDocument()
    expect(screen.queryByText('Mom')).not.toBeInTheDocument()

    await user.clear(search)
    await user.type(search, 'MOM@')
    expect(screen.getByText('Mom')).toBeInTheDocument()
    expect(screen.queryByText('Mine')).not.toBeInTheDocument()

    await user.type(search, 'nobody')
    expect(screen.getByText('No results')).toBeInTheDocument()
  })

  it('shows a weak SECRET_KEY refusal as a plain error, not a client change', async () => {
    vi.mocked(admin.setWorkspaceProviderCredentials).mockRejectedValue({
      response: { status: 409, data: { detail: 'Set a unique SECRET_KEY of at least 32 characters before saving credentials' } },
    })
    const { user } = renderWithProviders(<WorkspaceProviderCredentials provider="pluggy" fields={FIELDS} canStoreSecrets />)

    await user.click(await screen.findByRole('button', { name: /: Mom$/ }))
    const form = screen.getByRole('form', { name: 'Mom' })
    const [clientId, clientSecret] = Array.from(form.querySelectorAll('input'))
    await user.type(clientId, 'mom-client')
    await user.type(clientSecret, 'mom-secret')
    await user.click(within(form).getByRole('button', { name: /save/i }))

    await waitFor(() => expect(toast.error).toHaveBeenCalledTimes(1))
    expect(vi.mocked(toast.error).mock.calls[0][0]).not.toMatch(/connections/i)
  })

  it('says when the workspaces could not be loaded, and retries', async () => {
    vi.mocked(admin.workspaceProviderCredentials).mockRejectedValueOnce(new Error('down'))
    const { user } = renderWithProviders(<WorkspaceProviderCredentials provider="pluggy" fields={FIELDS} canStoreSecrets />)

    expect(await screen.findByRole('alert')).toHaveTextContent("Couldn't load the workspaces.")
    await user.click(screen.getByRole('button', { name: 'Retry' }))
    expect(await screen.findByText('Mine')).toBeInTheDocument()
  })

  it('names the workspace creator, not an owner', async () => {
    renderWithProviders(<WorkspaceProviderCredentials provider="pluggy" fields={FIELDS} canStoreSecrets />)
    expect(await screen.findByText(/Created by mom@example.com/)).toBeInTheDocument()
    expect(screen.getByText(/Created by me@example.com/)).toBeInTheDocument()
  })

  it('offers no changes while the instance credentials are saving', async () => {
    renderWithProviders(<WorkspaceProviderCredentials provider="pluggy" fields={FIELDS} canStoreSecrets disabled />)
    expect(await screen.findByRole('button', { name: 'Set client: Mom' })).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Replace: Mine' })).toBeDisabled()
    expect(screen.getByRole('button', { name: 'Remove: Mine' })).toBeDisabled()
  })

  it('refreshes the connection picker after a save', async () => {
    const { user, queryClient } = renderWithProviders(
      <WorkspaceProviderCredentials provider="pluggy" fields={FIELDS} canStoreSecrets />,
    )
    const invalidate = vi.spyOn(queryClient, 'invalidateQueries')
    await user.click(await screen.findByRole('button', { name: 'Remove: Mine' }))
    await user.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Remove' }))
    await waitFor(() => expect(invalidate).toHaveBeenCalledWith({ queryKey: ['connections', 'providers'] }))
  })

  it('blocks saving when the instance cannot store secrets', async () => {
    renderWithProviders(<WorkspaceProviderCredentials provider="pluggy" fields={FIELDS} canStoreSecrets={false} />)
    expect(await screen.findByRole('button', { name: /: Mom$/ })).toBeDisabled()
  })
})
