import { screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { renderWithProviders, t } from '@/test/utils'
import type { BankConnection } from '@/types'

const api = vi.hoisted(() => ({
  updateSettings: vi.fn(),
}))

vi.mock('@/lib/api', () => ({
  connections: { updateSettings: api.updateSettings },
}))

vi.mock('sonner', () => ({
  toast: { success: vi.fn(), error: vi.fn() },
}))

import { ConnectionSettingsDialog } from './connection-settings-dialog'

function connection(settings: BankConnection['settings'] = {}): BankConnection {
  return {
    id: 'conn-1',
    provider: 'pluggy',
    institution_name: 'Mercado Pago',
    display_name: null,
    settings,
  } as BankConnection
}

describe('ConnectionSettingsDialog reserves switch', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    api.updateSettings.mockResolvedValue(connection())
  })

  it('is hidden for a connection without reserves', () => {
    renderWithProviders(
      <ConnectionSettingsDialog open onClose={vi.fn()} connection={connection()} />,
    )

    expect(screen.queryByLabelText(t('connections.reservesAsAssets'))).not.toBeInTheDocument()
  })

  it('starts off and saves the choice', async () => {
    const user = userEvent.setup()
    renderWithProviders(
      <ConnectionSettingsDialog open onClose={vi.fn()} connection={connection()} hasReservedBalances />,
    )

    const toggle = screen.getByLabelText(t('connections.reservesAsAssets'))
    expect(toggle).not.toBeChecked()
    await user.click(toggle)
    await user.click(screen.getByRole('button', { name: t('common.save') }))

    await waitFor(() =>
      expect(api.updateSettings).toHaveBeenCalledWith(
        'conn-1',
        expect.objectContaining({ reserves_as_assets: true }),
      ),
    )
  })

  it('stays visible once on, so it can be turned off', () => {
    renderWithProviders(
      <ConnectionSettingsDialog
        open
        onClose={vi.fn()}
        connection={connection({ reserves_as_assets: true })}
      />,
    )

    expect(screen.getByLabelText(t('connections.reservesAsAssets'))).toBeChecked()
  })
})
