import { beforeEach, describe, expect, it, vi } from 'vitest'
import { act, screen, waitFor, within } from '@testing-library/react'
import { toast } from 'sonner'

import { admin, type WorkspaceProviderCredentialStatus } from '@/lib/api'
import { renderWithProviders } from '@/test/utils'

import { WorkspaceProviderCredentials } from './workspace-provider-credentials'

vi.mock('@/lib/api', () => ({
  admin: {
    workspaceProviderCredentials: vi.fn(),
    setWorkspaceProviderCredentials: vi.fn(),
    removeWorkspaceProviderCredentials: vi.fn(),
    setMemberProviderCredentials: vi.fn(),
    removeMemberProviderCredentials: vi.fn(),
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
  has_manager: false,
  members: [{ user_id: 'u-mom', email: 'mom@example.com', connections: 0, has_credentials: false, invalid: false }],
}
const FIELDS = ['pluggy_client_id', 'pluggy_client_secret']
const own: WorkspaceProviderCredentialStatus = {
  ...shared,
  workspace_id: 'ws-own',
  name: 'Mine',
  creator_email: 'me@example.com',
  has_credentials: true,
  members: [],
}
const household: WorkspaceProviderCredentialStatus = {
  ...shared,
  workspace_id: 'ws-home',
  name: 'Household',
  creator_email: 'alex@example.com',
  connections: 2,
  members: [
    { user_id: 'u-alex', email: 'alex@example.com', connections: 0, has_credentials: false, invalid: false },
    { user_id: 'u-sam', email: 'sam@example.com', connections: 3, has_credentials: true, invalid: false },
  ],
}

/** Enough workspaces for the list to have a search. */
const others = ['A', 'B', 'C', 'D'].map((name) => ({ ...shared, workspace_id: `ws-${name}`, name, creator_email: null, members: [] }))

beforeEach(() => {
  vi.clearAllMocks()
  vi.mocked(admin.workspaceProviderCredentials).mockResolvedValue([shared, own])
  vi.mocked(admin.setWorkspaceProviderCredentials).mockResolvedValue()
  vi.mocked(admin.removeWorkspaceProviderCredentials).mockResolvedValue()
  vi.mocked(admin.setMemberProviderCredentials).mockResolvedValue()
  vi.mocked(admin.removeMemberProviderCredentials).mockResolvedValue()
})

type User = ReturnType<typeof renderWithProviders>['user']

/** A removal starts in the form of the workspace or member it is about. */
async function askToRemove(user: User, row: RegExp) {
  await user.click(await screen.findByRole('button', { name: row }))
  await user.click(within(screen.getByRole('form')).getByRole('button', { name: 'Remove' }))
  expect(await screen.findByText(/^Remove the Pluggy client of/)).toBeInTheDocument()
}

describe('Pluggy clients by workspace', () => {
  it('saves a client for the chosen workspace only once both fields are filled', async () => {
    const { user } = renderWithProviders(<WorkspaceProviderCredentials provider="pluggy" fields={FIELDS} canStoreSecrets />)

    await user.click(await screen.findByRole('button', { name: /^Mom/ }))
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

    await askToRemove(user, /^Mine/)
    await user.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Remove' }))

    await waitFor(() => expect(admin.removeWorkspaceProviderCredentials).toHaveBeenCalledWith('pluggy', 'ws-own'))
    await waitFor(() => expect(toast.error).toHaveBeenCalledTimes(1))
    expect(vi.mocked(toast.error).mock.calls[0][0]).toMatch(/connections/i)
  })

  it('confirms a removal with Remove, not Delete', async () => {
    const { user } = renderWithProviders(<WorkspaceProviderCredentials provider="pluggy" fields={FIELDS} canStoreSecrets />)

    await askToRemove(user, /^Mine/)
    const dialog = screen.getByRole('dialog')
    expect(within(dialog).queryByRole('button', { name: /delete/i })).not.toBeInTheDocument()
    await user.click(within(dialog).getByRole('button', { name: 'Remove' }))

    await waitFor(() => expect(admin.removeWorkspaceProviderCredentials).toHaveBeenCalledWith('pluggy', 'ws-own'))
  })

  it('has no search for a handful of workspaces', async () => {
    renderWithProviders(<WorkspaceProviderCredentials provider="pluggy" fields={FIELDS} canStoreSecrets />)
    expect(await screen.findByText('Mine')).toBeInTheDocument()
    expect(screen.queryByRole('searchbox')).not.toBeInTheDocument()
  })

  it('offers a removal only where there is a client to remove', async () => {
    const { user } = renderWithProviders(<WorkspaceProviderCredentials provider="pluggy" fields={FIELDS} canStoreSecrets />)
    await user.click(await screen.findByRole('button', { name: /^Mom/ }))
    const form = screen.getByRole('form', { name: 'Mom' })
    expect(within(form).queryByRole('button', { name: 'Remove' })).not.toBeInTheDocument()
    expect(within(form).getAllByText('Not set')).toHaveLength(2)
  })

  it('filters the workspaces by name or creator email', async () => {
    vi.mocked(admin.workspaceProviderCredentials).mockResolvedValue([shared, own, ...others])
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

    await user.click(await screen.findByRole('button', { name: /^Mom/ }))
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
    expect(await screen.findByRole('button', { name: /^Mom/ })).toBeDisabled()
    expect(screen.getByRole('button', { name: /^Mine/ })).toBeDisabled()
  })

  it('refreshes the connection picker after a removal', async () => {
    const { user, queryClient } = renderWithProviders(
      <WorkspaceProviderCredentials provider="pluggy" fields={FIELDS} canStoreSecrets />,
    )
    const invalidate = vi.spyOn(queryClient, 'invalidateQueries')
    await askToRemove(user, /^Mine/)
    await user.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Remove' }))
    await waitFor(() => expect(invalidate).toHaveBeenCalledWith({ queryKey: ['connections', 'providers'] }))
  })

  it('only removes when the instance cannot store secrets', async () => {
    const { user } = renderWithProviders(<WorkspaceProviderCredentials provider="pluggy" fields={FIELDS} canStoreSecrets={false} />)
    expect(await screen.findByRole('button', { name: /^Mom/ })).toBeDisabled()
    await user.click(screen.getByRole('button', { name: /^Mine/ }))
    const form = screen.getByRole('form', { name: 'Mine' })
    form.querySelectorAll('input').forEach((input) => expect(input).toBeDisabled())
    expect(within(form).getAllByText('Saved securely')).toHaveLength(2)
    expect(within(form).getByRole('button', { name: 'Remove' })).toBeEnabled()
  })

  it('leaves the focus in the search while rows come and go', async () => {
    vi.mocked(admin.workspaceProviderCredentials).mockResolvedValue([shared, own, ...others])
    const { user } = renderWithProviders(<WorkspaceProviderCredentials provider="pluggy" fields={FIELDS} canStoreSecrets />)
    await user.click(await screen.findByRole('button', { name: /^Mom/ }))
    await user.click(screen.getByRole('button', { name: 'Back: Mom' }))
    const search = screen.getByRole('searchbox')
    await user.type(search, 'mine')
    expect(screen.queryByText('Mom')).not.toBeInTheDocument()
    await user.clear(search)
    expect(screen.getByText('Mom')).toBeInTheDocument()
    expect(search).toHaveFocus()
  })

  it('keeps the search while it filters a list that got shorter', async () => {
    vi.mocked(admin.workspaceProviderCredentials).mockResolvedValue([shared, own, ...others])
    const { user, queryClient } = renderWithProviders(<WorkspaceProviderCredentials provider="pluggy" fields={FIELDS} canStoreSecrets />)
    await user.type(await screen.findByRole('searchbox'), 'mine')
    vi.mocked(admin.workspaceProviderCredentials).mockResolvedValue([shared])
    await act(() => queryClient.refetchQueries({ queryKey: ['admin', 'workspace-credentials', 'pluggy'] }))
    expect(await screen.findByText('No results')).toBeInTheDocument()
    await user.clear(screen.getByRole('searchbox'))
    expect(screen.getByText('Mom')).toBeInTheDocument()
  })

  it('keeps what was typed when the list fails to reload', async () => {
    const { user, queryClient } = renderWithProviders(<WorkspaceProviderCredentials provider="pluggy" fields={FIELDS} canStoreSecrets />)
    await user.click(await screen.findByRole('button', { name: /^Mom/ }))
    const clientId = screen.getByLabelText('Client ID')
    await user.type(clientId, 'typed')
    vi.mocked(admin.workspaceProviderCredentials).mockRejectedValue(new Error('down'))
    await act(() => queryClient.refetchQueries({ queryKey: ['admin', 'workspace-credentials', 'pluggy'] }))
    expect(queryClient.getQueryState(['admin', 'workspace-credentials', 'pluggy'])?.status).toBe('error')
    expect(clientId).toBeInTheDocument()
    expect(clientId).toHaveValue('typed')
  })

  it('shows in an open form what a reload brings', async () => {
    const { user, queryClient } = renderWithProviders(<WorkspaceProviderCredentials provider="pluggy" fields={FIELDS} canStoreSecrets />)
    await user.click(await screen.findByRole('button', { name: /^Mom/ }))
    expect(screen.getAllByText('Not set')).toHaveLength(2)
    vi.mocked(admin.workspaceProviderCredentials).mockResolvedValue([{ ...shared, has_credentials: true }])
    await act(() => queryClient.refetchQueries({ queryKey: ['admin', 'workspace-credentials', 'pluggy'] }))
    expect(await screen.findAllByText('Saved securely')).toHaveLength(2)
    expect(screen.getByRole('button', { name: 'Remove' })).toBeInTheDocument()
  })

  it("says in the form that a client can't be read", async () => {
    vi.mocked(admin.workspaceProviderCredentials).mockResolvedValue([{ ...own, invalid: true }])
    const { user } = renderWithProviders(<WorkspaceProviderCredentials provider="pluggy" fields={FIELDS} canStoreSecrets />)
    await user.click(await screen.findByRole('button', { name: /^Mine/ }))
    const clientId = screen.getByLabelText('Client ID')
    expect(clientId).toBeInvalid()
    expect(clientId).toHaveAccessibleDescription('Cannot be read')
    await user.type(clientId, 'new')
    expect(clientId).toBeValid()
  })

  it('goes back to the list after a save, and stays on the form when it is refused', async () => {
    const { user } = renderWithProviders(<WorkspaceProviderCredentials provider="pluggy" fields={FIELDS} canStoreSecrets />)
    const fill = async () => {
      await user.click(await screen.findByRole('button', { name: /^Mom/ }))
      for (const input of screen.getByRole('form').querySelectorAll('input')) await user.type(input, 'x')
      await user.click(screen.getByRole('button', { name: /save/i }))
    }
    await fill()
    expect(await screen.findByRole('button', { name: /^Mom/ })).toHaveFocus()

    vi.mocked(admin.setWorkspaceProviderCredentials).mockRejectedValue(new Error('down'))
    await fill()
    await waitFor(() => expect(toast.error).toHaveBeenCalledTimes(1))
    expect(screen.getByRole('form', { name: 'Mom' })).toBeInTheDocument()
  })
})

describe('Clients of the members of a shared workspace', () => {
  beforeEach(() => {
    vi.mocked(admin.workspaceProviderCredentials).mockResolvedValue([shared, household])
  })
  const show = () => renderWithProviders(<WorkspaceProviderCredentials provider="pluggy" fields={FIELDS} canStoreSecrets />)
  const openHousehold = async (user: User) => user.click(await screen.findByRole('button', { name: /^Household/ }))

  it('keeps the members behind their workspace, which says how many have their own client', async () => {
    const { user } = show()
    expect(await screen.findByRole('button', { name: /^Household/ })).toHaveTextContent('Members with their own client: 1')
    expect(screen.queryByText('sam@example.com')).not.toBeInTheDocument()

    await openHousehold(user)
    const rows = within(screen.getByRole('list', { name: 'Members: Household' })).getAllByRole('button')
    expect(rows.map((row) => row.textContent)).toEqual([
      'Shared clientFrom the Credentials tab · 2 banks',
      'alex@example.comUses the shared client',
      'sam@example.comOwn client · 3 banks',
    ])
  })

  it('says when the shared client is the one of this workspace', async () => {
    vi.mocked(admin.workspaceProviderCredentials).mockResolvedValue([{ ...household, connections: 1, has_credentials: true }])
    const { user } = show()
    expect(await screen.findByRole('button', { name: /^Household/ })).toHaveTextContent('Own client')
    await openHousehold(user)
    expect(screen.getByRole('button', { name: /^Shared client/ })).toHaveTextContent('Set for this workspace · 1 bank')
  })

  it('comes back from a form to the member it was opened from', async () => {
    const { user } = show()
    await openHousehold(user)
    await user.click(screen.getByRole('button', { name: /^sam@/ }))
    await user.click(screen.getByRole('button', { name: 'Back: sam@example.com' }))
    expect(screen.getByRole('button', { name: /^sam@/ })).toHaveFocus()
  })

  it('comes back to the list with the keyboard on the workspace it left', async () => {
    const { user } = show()
    await openHousehold(user)
    const back = screen.getByRole('button', { name: 'Back: Household' })
    expect(back).toHaveFocus()
    await user.keyboard('{Enter}')
    expect(screen.getByRole('button', { name: /^Household/ })).toHaveFocus()
    expect(screen.getByRole('button', { name: /^Mom/ })).toBeInTheDocument()
  })

  it('opens the client itself where there is only one person', async () => {
    const { user } = show()
    await user.click(await screen.findByRole('button', { name: /^Mom/ }))
    expect(screen.getByRole('form', { name: 'Mom' })).toBeInTheDocument()
  })

  it('lists the one member of a workspace someone else manages', async () => {
    vi.mocked(admin.workspaceProviderCredentials).mockResolvedValue([{ ...shared, has_manager: true }])
    const { user } = show()
    await user.click(await screen.findByRole('button', { name: /^Mom/ }))
    await user.click(within(screen.getByRole('list', { name: 'Members: Mom' })).getByRole('button', { name: /^mom@/ }))
    expect(screen.getByRole('form', { name: 'mom@example.com (Mom)' })).toBeInTheDocument()
  })

  it('still lists a member with their own client once they are alone', async () => {
    vi.mocked(admin.workspaceProviderCredentials).mockResolvedValue([{ ...household, members: [household.members[1]] }])
    const { user } = show()
    await openHousehold(user)
    expect(screen.getByRole('button', { name: /^sam@/ })).toBeInTheDocument()
  })

  it("marks a workspace when a member's client can't be read", async () => {
    vi.mocked(admin.workspaceProviderCredentials).mockResolvedValue([
      { ...household, members: [household.members[0], { ...household.members[1], invalid: true }] },
    ])
    show()
    expect(await screen.findByRole('button', { name: /^Household/ })).toHaveTextContent('Cannot be read')
  })

  it("saves the shared workspace's own client from its first line", async () => {
    const { user } = show()
    await openHousehold(user)
    await user.click(screen.getByRole('button', { name: /^Shared client/ }))
    const form = screen.getByRole('form', { name: 'Household' })
    for (const input of form.querySelectorAll('input')) await user.type(input, 'home')
    await user.click(within(form).getByRole('button', { name: /save/i }))
    await waitFor(() => expect(admin.setWorkspaceProviderCredentials).toHaveBeenCalledWith('pluggy', 'ws-home', expect.anything()))
    expect(admin.setMemberProviderCredentials).not.toHaveBeenCalled()
  })

  it("saves a member's client for that member, not for the workspace", async () => {
    const { user } = show()
    await openHousehold(user)
    await user.click(screen.getByRole('button', { name: /^alex@/ }))
    const form = screen.getByRole('form', { name: 'alex@example.com (Household)' })
    expect(screen.getByText(/^Banks this member connects from now on/)).toBeInTheDocument()
    const [clientId, clientSecret] = Array.from(form.querySelectorAll('input'))
    await user.type(clientId, 'alex-client')
    await user.type(clientSecret, 'alex-secret')
    await user.click(within(form).getByRole('button', { name: /save/i }))
    await waitFor(() =>
      expect(admin.setMemberProviderCredentials).toHaveBeenCalledWith('pluggy', 'ws-home', 'u-alex', {
        pluggy_client_id: 'alex-client',
        pluggy_client_secret: 'alex-secret',
      }),
    )
    expect(admin.setWorkspaceProviderCredentials).not.toHaveBeenCalled()
  })

  it("explains why a member's client with connections stays", async () => {
    vi.mocked(admin.removeMemberProviderCredentials).mockRejectedValue({ response: { status: 409, data: { detail: 'provider_account_change' } } })
    const { user } = show()
    await openHousehold(user)
    await askToRemove(user, /^sam@/)
    const dialog = screen.getByRole('dialog')
    expect(dialog).toHaveTextContent('will use the shared client')
    await user.click(within(dialog).getByRole('button', { name: 'Remove' }))
    await waitFor(() => expect(admin.removeMemberProviderCredentials).toHaveBeenCalledWith('pluggy', 'ws-home', 'u-sam'))
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith(expect.stringMatching(/^This member has connections/)))
    expect(admin.removeWorkspaceProviderCredentials).not.toHaveBeenCalled()
  })

  it("finds a workspace by a member's email", async () => {
    vi.mocked(admin.workspaceProviderCredentials).mockResolvedValue([shared, household, ...others])
    const { user } = show()
    await user.type(await screen.findByRole('searchbox', { name: 'Search workspaces' }), 'sam@')
    expect(screen.getByText('Household')).toBeInTheDocument()
    expect(screen.queryByText('Mom')).not.toBeInTheDocument()
  })
})
