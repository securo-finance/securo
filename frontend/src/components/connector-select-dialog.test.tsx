import { screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, expect, it, vi } from 'vitest'
import { renderWithProviders } from '@/test/utils'
import { ConnectorSelectDialog } from './connector-select-dialog'

const api = vi.hoisted(() => ({ getProviderCatalog: vi.fn() }))
const authState = vi.hoisted(() => ({ isAdmin: false }))
vi.mock('@/lib/api', () => ({ connections: api, plugins: { catalog: vi.fn() } }))
vi.mock('@/contexts/auth-context', () => ({ useAuth: () => ({ user: { is_superuser: authState.isAdmin } }) }))

const pluggy = { name: 'pluggy', display_name: 'Pluggy', description: 'Bank connection', flow_type: 'widget', configured: true }
const enableBanking = { name: 'enable_banking', display_name: 'Enable Banking', description: 'Bank connection', flow_type: 'oauth', configured: true }
const simplefin = { name: 'simplefin', display_name: 'SimpleFIN', description: 'Bank connection', flow_type: 'token', configured: false }

beforeEach(() => { vi.resetAllMocks(); authState.isAdmin = false })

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
