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

const UNAVAILABLE = 'Unavailable right now. Please try again later.'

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

it('on a hosted instance shows the other regions as unavailable, configured or not', async () => {
  authState.isAdmin = true
  hosted([pluggy, enableBanking, simplefin])
  renderWithProviders(<ConnectorSelectDialog open onClose={vi.fn()} onSelect={vi.fn()} />)

  expect(await screen.findByText('European banks')).toBeVisible()
  expect(screen.getByText('US and Canadian banks')).toBeVisible()
  expect(screen.getAllByText(UNAVAILABLE)).toHaveLength(2)
  // Only Brazil can be picked; nothing points anyone to the admin screen.
  expect(screen.getAllByRole('button', { name: /banks/ })).toEqual([
    screen.getByRole('button', { name: /Brazilian banks/ }),
  ])
  expect(screen.queryByRole('link')).not.toBeInTheDocument()
  expect(screen.queryByText(/administrator|credentials/i)).not.toBeInTheDocument()
})

it('on a hosted instance an unconfigured Brazil is unavailable too', async () => {
  hosted([{ ...pluggy, configured: false }])
  renderWithProviders(<ConnectorSelectDialog open onClose={vi.fn()} onSelect={vi.fn()} />)

  expect(await screen.findByText('Brazilian banks')).toBeVisible()
  expect(screen.getByText(UNAVAILABLE)).toBeVisible()
  expect(screen.queryByRole('button', { name: /Brazilian banks/ })).not.toBeInTheDocument()
  expect(screen.queryByText(/administrator/i)).not.toBeInTheDocument()
})

it('a self-hosted instance keeps the provider names and admin guidance', async () => {
  api.getProviderCatalog.mockResolvedValue({ providers: [pluggy, simplefin], managed: false })
  renderWithProviders(<ConnectorSelectDialog open onClose={vi.fn()} onSelect={vi.fn()} />)

  expect(await screen.findByRole('button', { name: /Pluggy/ })).toBeVisible()
  expect(screen.getByText('SimpleFIN')).toBeVisible()
  expect(screen.getByText(/Ask an administrator to configure it/)).toBeVisible()
  expect(screen.queryByText('Brazilian banks')).not.toBeInTheDocument()
  expect(screen.queryByText(UNAVAILABLE)).not.toBeInTheDocument()
})
