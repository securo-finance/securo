import { screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { renderWithProviders, t } from '@/test/utils'

const api = vi.hoisted(() => ({
  getConnectToken: vi.fn(),
  getReconnectToken: vi.fn(),
  handleCallback: vi.fn(),
  sync: vi.fn(),
  quotasMine: vi.fn(),
  toastSuccess: vi.fn(),
  toastWarning: vi.fn(),
  toastError: vi.fn(),
}))

vi.mock('@/lib/api', () => ({
  connections: {
    getConnectToken: api.getConnectToken,
    getReconnectToken: api.getReconnectToken,
    handleCallback: api.handleCallback,
    sync: api.sync,
  },
  quotas: {
    mine: api.quotasMine,
  },
}))

vi.mock('sonner', () => ({
  toast: {
    success: api.toastSuccess,
    warning: api.toastWarning,
    error: api.toastError,
  },
}))

vi.mock('react-pluggy-connect', () => ({
  PluggyConnect: ({ onSuccess }: { onSuccess: (data: { item: { id: string } }) => void }) => (
    <button type="button" onClick={() => onSuccess({ item: { id: 'item-1' } })}>
      Complete Pluggy
    </button>
  ),
}))

import { BankConnectDialog } from './bank-connect-dialog'

describe('BankConnectDialog reconnect sync timeout', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    api.getConnectToken.mockResolvedValue('tok-connect')
    api.getReconnectToken.mockResolvedValue('tok-1')
    api.handleCallback.mockResolvedValue({ id: 'conn-1', status: 'active' })
    api.quotasMine.mockResolvedValue({
      enforced: false,
      info_url: null,
      above: false,
      effective_at: null,
      in_effect: false,
      sync_paused: false,
      counters: [],
    })
  })

  it('warns of a timeout when post-reconnect sync returns 504', async () => {
    api.sync.mockRejectedValue(
      Object.assign(new Error('Request failed with status code 504'), {
        isAxiosError: true,
        response: { status: 504, data: '<html>504 Gateway Time-out</html>' },
      }),
    )
    const onClose = vi.fn()
    const { user } = renderWithProviders(
      <BankConnectDialog open onClose={onClose} reconnectConnectionId="conn-1" updateItemId="item-1" />,
    )

    await user.click(await screen.findByRole('button', { name: 'Complete Pluggy' }))

    await waitFor(() => expect(api.toastWarning).toHaveBeenCalledWith(t('accounts.syncTimedOut')))
    expect(api.toastError).not.toHaveBeenCalled()
    expect(onClose).toHaveBeenCalled()
  })

  it('still reports a connection error when post-reconnect sync fails with 500', async () => {
    api.sync.mockRejectedValue(
      Object.assign(new Error('Request failed with status code 500'), {
        isAxiosError: true,
        response: { status: 500, data: { detail: 'Sync failed' } },
      }),
    )
    const onClose = vi.fn()
    const { user } = renderWithProviders(
      <BankConnectDialog open onClose={onClose} reconnectConnectionId="conn-1" updateItemId="item-1" />,
    )

    await user.click(await screen.findByRole('button', { name: 'Complete Pluggy' }))

    await waitFor(() => expect(api.toastError).toHaveBeenCalledWith(t('accounts.connectError')))
    expect(api.toastWarning).not.toHaveBeenCalled()
    expect(onClose).toHaveBeenCalled()
  })

  it('says to connect the bank again when its client is gone', async () => {
    api.getReconnectToken.mockRejectedValue({ response: { status: 409, data: { detail: { code: 'connection_account_lost', message: 'gone' } } } })
    const onClose = vi.fn()
    renderWithProviders(<BankConnectDialog open onClose={onClose} reconnectConnectionId="conn-1" updateItemId="item-1" />)
    await waitFor(() => expect(api.toastError).toHaveBeenCalledWith(t('accounts.connectionAccountLost')))
    expect(onClose).toHaveBeenCalled()
  })

  it('shows the quota refusal notice when callback is refused for quota_exceeded', async () => {
    api.handleCallback.mockRejectedValue(
      Object.assign(new Error('Request failed with status code 403'), {
        isAxiosError: true,
        response: {
          status: 403,
          data: {
            detail: {
              code: 'quota_exceeded',
              counter: 'max_bank_connections',
              current: 2,
              maximum: 2,
            },
          },
        },
      }),
    )
    const onClose = vi.fn()
    const { user } = renderWithProviders(
      <BankConnectDialog open onClose={onClose} />,
    )

    await user.click(await screen.findByRole('button', { name: 'Complete Pluggy' }))

    await waitFor(() =>
      expect(api.toastError).toHaveBeenCalledWith(
        t('quota.reached.max_bank_connections', { maximum: 2, count: 2 }),
        undefined,
      ),
    )
    expect(api.toastError).not.toHaveBeenCalledWith(t('accounts.connectError'))
    expect(api.toastWarning).not.toHaveBeenCalled()
    expect(onClose).toHaveBeenCalled()
  })
})

describe('BankConnectDialog first connection', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    api.getConnectToken.mockResolvedValue('tok-connect')
    api.handleCallback.mockResolvedValue({ id: 'conn-new', status: 'active' })
  })

  it('opens the bank widget straight away and imports holdings by default', async () => {
    const { user } = renderWithProviders(
      <BankConnectDialog open onClose={vi.fn()} provider="pluggy" supportsAssetSync />,
    )

    // No options step stands between the picker and the bank's own screen.
    await user.click(await screen.findByRole('button', { name: 'Complete Pluggy' }))
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()

    await waitFor(() =>
      expect(api.handleCallback).toHaveBeenCalledWith('item-1', 'pluggy', undefined, { sync_assets: true }),
    )
  })

  it('sends no asset setting for a provider that imports no holdings', async () => {
    const { user } = renderWithProviders(<BankConnectDialog open onClose={vi.fn()} provider="pluggy" />)

    await user.click(await screen.findByRole('button', { name: 'Complete Pluggy' }))

    await waitFor(() =>
      expect(api.handleCallback).toHaveBeenCalledWith('item-1', 'pluggy', undefined, undefined),
    )
  })
})
