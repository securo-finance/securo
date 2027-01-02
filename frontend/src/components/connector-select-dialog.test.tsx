import { screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { toast } from 'sonner'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { renderWithProviders } from '@/test/utils'
import { ConnectorSelectDialog } from './connector-select-dialog'

const api = vi.hoisted(() => ({
  getProviderCatalog: vi.fn(),
  ownCredentials: vi.fn(),
  setOwnCredentials: vi.fn(),
  removeOwnCredentials: vi.fn(),
}))
vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }))
const authState = vi.hoisted(() => ({ isAdmin: false }))
vi.mock('@/lib/api', () => ({ connections: api, plugins: { catalog: vi.fn() } }))
vi.mock('@/contexts/auth-context', () => ({ useAuth: () => ({ user: { is_superuser: authState.isAdmin } }) }))

const pluggy = { name: 'pluggy', display_name: 'Pluggy', description: 'Bank connection', flow_type: 'widget', configured: true }
const enableBanking = { name: 'enable_banking', display_name: 'Enable Banking', description: 'Bank connection', flow_type: 'oauth', configured: true }
const simplefin = { name: 'simplefin', display_name: 'SimpleFIN', description: 'Bank connection', flow_type: 'token', configured: false }

beforeEach(() => {
  vi.resetAllMocks()
  authState.isAdmin = false
  api.ownCredentials.mockResolvedValue([])
})

function hosted(providers: typeof pluggy[]) {
  api.getProviderCatalog.mockResolvedValue({ providers, managed: true })
}

it('on a hosted instance offers Brazilian banks and names no provider', async () => {
  hosted([pluggy, enableBanking, simplefin])
  const onSelect = vi.fn()
  renderWithProviders(<ConnectorSelectDialog open onClose={vi.fn()} onSelect={onSelect} />)

  await userEvent.click(await screen.findByRole('button', { name: /Brazilian banks/ }))
  expect(onSelect).toHaveBeenCalledWith(pluggy)
  expect(screen.queryByText(/Pluggy|Enable Banking|SimpleFIN/)).not.toBeInTheDocument()
})

it('on a hosted instance lists only the regions offered there, configured or not', async () => {
  authState.isAdmin = true
  hosted([pluggy, enableBanking, simplefin])
  renderWithProviders(<ConnectorSelectDialog open onClose={vi.fn()} onSelect={vi.fn()} />)

  expect(await screen.findByRole('heading', { name: 'Connect Bank' })).toBeVisible()
  expect(await screen.findByRole('button', { name: /Brazilian banks/ })).toBeVisible()
  // Regions a customer cannot pick are not listed at all.
  expect(screen.queryByText('European banks')).not.toBeInTheDocument()
  expect(screen.queryByText('US and Canadian banks')).not.toBeInTheDocument()
  expect(screen.queryByText(/unavailable/i)).not.toBeInTheDocument()
  expect(screen.queryByRole('link')).not.toBeInTheDocument()
  expect(screen.queryByText(/administrator|credentials/i)).not.toBeInTheDocument()
})

it('on a hosted instance with no region set up says no connector is available', async () => {
  hosted([{ ...pluggy, configured: false }, enableBanking])
  renderWithProviders(<ConnectorSelectDialog open onClose={vi.fn()} onSelect={vi.fn()} />)

  expect(await screen.findByText('No bank connectors available')).toBeVisible()
  expect(screen.queryByText(/Brazilian banks|European banks/)).not.toBeInTheDocument()
  expect(screen.queryByText(/administrator/i)).not.toBeInTheDocument()
})

it('a self-hosted instance keeps the provider names and admin guidance', async () => {
  api.getProviderCatalog.mockResolvedValue({ providers: [pluggy, simplefin], managed: false })
  renderWithProviders(<ConnectorSelectDialog open onClose={vi.fn()} onSelect={vi.fn()} />)

  expect(await screen.findByRole('button', { name: /Pluggy/ })).toBeVisible()
  expect(screen.getByText('SimpleFIN')).toBeVisible()
  expect(screen.getByText(/Ask an administrator to configure it/)).toBeVisible()
  expect(screen.queryByText('Brazilian banks')).not.toBeInTheDocument()
})

describe('a member’s own client', () => {
  const none = {
    provider: 'pluggy', fields: ['pluggy_client_id', 'pluggy_client_secret'],
    has_credentials: false, invalid: false, shared_available: true, can_store_secrets: true,
  }
  const mine = { ...none, has_credentials: true }
  const show = (own: object, configured = true) => {
    api.getProviderCatalog.mockResolvedValue({ providers: [{ ...pluggy, configured }, simplefin], managed: false })
    api.ownCredentials.mockResolvedValue([own])
    const onSelect = vi.fn()
    const onClose = vi.fn()
    return { onSelect, onClose, ...renderWithProviders(<ConnectorSelectDialog open onClose={onClose} onSelect={onSelect} />) }
  }
  const fill = async () => {
    await userEvent.type(screen.getByLabelText('Client ID'), 'my-client')
    await userEvent.type(screen.getByLabelText('Client secret'), 'my-secret')
    await userEvent.click(screen.getByRole('button', { name: 'Save changes' }))
  }

  it('says which client connects the bank, and still connects with one click', async () => {
    const { onSelect } = show(none)
    expect(await screen.findByRole('button', { name: /^Connects with the shared client/ })).toBeVisible()
    await userEvent.click(screen.getByRole('button', { name: /^Pluggy/ }))
    expect(onSelect).toHaveBeenCalledWith(pluggy)
  })

  it('saves it in the same window and comes back to the list', async () => {
    const { onSelect } = show(none)
    await userEvent.click(await screen.findByRole('button', { name: /Use your own/ }))
    expect(screen.getByRole('dialog', { name: 'Your Pluggy client' })).toBeInTheDocument()
    expect(screen.queryByText('SimpleFIN')).not.toBeInTheDocument()

    api.setOwnCredentials.mockResolvedValue(undefined)
    api.ownCredentials.mockResolvedValue([mine])
    await fill()
    expect(api.setOwnCredentials).toHaveBeenCalledWith('pluggy', { pluggy_client_id: 'my-client', pluggy_client_secret: 'my-secret' })
    const line = await screen.findByRole('button', { name: /^Connects with your own client/ })
    expect(line).toHaveFocus()
    expect(onSelect).not.toHaveBeenCalled()
  })

  it('offers it instead of sending a member to an admin when nothing is set up', async () => {
    show({ ...none, shared_available: false }, false)
    const line = await screen.findByRole('button', { name: /^Not set up yet/ })
    // SimpleFIN takes no client of one's own.
    expect(screen.getAllByText(/Ask an administrator/)).toHaveLength(1)

    await userEvent.click(line)
    api.setOwnCredentials.mockResolvedValue(undefined)
    api.ownCredentials.mockResolvedValue([mine])
    await fill()
    // Now there is something to connect with.
    expect(await screen.findByRole('button', { name: /^Pluggy/ })).toBeEnabled()
  })

  it('removes it after asking, and says why banks keep it', async () => {
    show(mine)
    await userEvent.click(await screen.findByRole('button', { name: /Change/ }))
    await userEvent.click(screen.getByRole('button', { name: 'Remove' }))
    const question = screen.getByRole('dialog', { name: 'Remove your Pluggy client?' })
    expect(question).toHaveTextContent('will use the shared client')

    api.removeOwnCredentials.mockRejectedValue({ response: { status: 409, data: { detail: 'provider_account_change' } } })
    await userEvent.click(within(question).getByRole('button', { name: 'Remove' }))
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith(expect.stringMatching(/^You have banks under this Pluggy client/)))
    expect(await screen.findByRole('form', { name: 'Your Pluggy client' })).toBeInTheDocument()
  })

  it('warns that nothing is left to connect with after a removal', async () => {
    show({ ...mine, shared_available: false })
    await userEvent.click(await screen.findByRole('button', { name: /Change/ }))
    await userEvent.click(screen.getByRole('button', { name: 'Remove' }))
    expect(screen.getByRole('dialog', { name: 'Remove your Pluggy client?' })).toHaveTextContent("You won't be able to connect banks")
  })

  it('stays open until a save is answered', async () => {
    const { onClose } = show(none)
    await userEvent.click(await screen.findByRole('button', { name: /Use your own/ }))
    let refuse: (reason: Error) => void = () => {}
    api.setOwnCredentials.mockReturnValue(new Promise((_, reject) => { refuse = reject }))
    await fill()
    expect(screen.queryByRole('button', { name: 'Close' })).not.toBeInTheDocument()
    await userEvent.keyboard('{Escape}')
    expect(onClose).not.toHaveBeenCalled()
    refuse(new Error('down'))
    expect(await screen.findByRole('button', { name: 'Close' })).toBeInTheDocument()
    expect(screen.getByRole('form', { name: 'Your Pluggy client' })).toBeInTheDocument()
  })

  it('connects with a client just saved, without reading anything again', async () => {
    const { onSelect } = show({ ...none, shared_available: false }, false)
    await userEvent.click(await screen.findByRole('button', { name: /^Not set up yet/ }))
    api.setOwnCredentials.mockResolvedValue(undefined)
    api.ownCredentials.mockRejectedValue(new Error('down'))
    api.getProviderCatalog.mockRejectedValue(new Error('down'))
    await fill()
    expect(await screen.findByRole('button', { name: /^Connects with your own client/ })).toBeVisible()
    await userEvent.click(screen.getByRole('button', { name: /^Pluggy/ }))
    expect(onSelect).toHaveBeenCalled()
  })

  it('has nothing to connect with once the only client is removed', async () => {
    show({ ...mine, shared_available: false })
    await userEvent.click(await screen.findByRole('button', { name: /Change/ }))
    await userEvent.click(screen.getByRole('button', { name: 'Remove' }))
    api.removeOwnCredentials.mockResolvedValue(undefined)
    api.ownCredentials.mockRejectedValue(new Error('down'))
    await userEvent.click(within(screen.getByRole('dialog', { name: 'Remove your Pluggy client?' })).getByRole('button', { name: 'Remove' }))
    expect(await screen.findByRole('button', { name: /^Not set up yet/ })).toBeVisible()
    expect(screen.queryByRole('button', { name: /^Pluggy/ })).not.toBeInTheDocument()
  })

  it('isn’t offered where nothing can be saved', async () => {
    show({ ...none, shared_available: false, can_store_secrets: false }, false)
    await waitFor(() => expect(screen.getAllByText(/Ask an administrator/)).toHaveLength(2))
    expect(screen.queryByText(/Use your own/)).not.toBeInTheDocument()
  })

  it('says when it can’t be read', async () => {
    show({ ...mine, invalid: true }, false)
    expect(await screen.findByRole('button', { name: /^Cannot be read/ })).toBeVisible()
  })

  it('leaves the picker as it was when it can’t be loaded', async () => {
    api.getProviderCatalog.mockResolvedValue({ providers: [pluggy], managed: false })
    api.ownCredentials.mockRejectedValue(new Error('down'))
    renderWithProviders(<ConnectorSelectDialog open onClose={vi.fn()} onSelect={vi.fn()} />)
    expect(await screen.findByRole('button', { name: /^Pluggy/ })).toBeVisible()
    expect(screen.queryByText(/client/)).not.toBeInTheDocument()
  })
})
