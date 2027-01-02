import { screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { renderWithProviders, t } from '@/test/utils'
import type { BankConnection } from '@/types'

const api = vi.hoisted(() => ({
  updateSettings: vi.fn(),
  invalidateSyncedRecords: vi.fn(),
}))

vi.mock('@/lib/api', () => ({
  connections: { updateSettings: api.updateSettings },
}))

vi.mock('@/lib/invalidate-queries', () => ({
  invalidateSyncedRecords: api.invalidateSyncedRecords,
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

  it('stays visible when a sync drops the last reserve mid-edit', async () => {
    const user = userEvent.setup()
    const conn = connection()
    const { rerender } = renderWithProviders(
      <ConnectionSettingsDialog open onClose={vi.fn()} connection={conn} hasReservedBalances />,
    )
    await user.click(screen.getByLabelText(t('connections.reservesAsAssets')))

    rerender(<ConnectionSettingsDialog open onClose={vi.fn()} connection={conn} />)
    expect(screen.getByLabelText(t('connections.reservesAsAssets'))).toBeChecked()
    await user.click(screen.getByRole('button', { name: t('common.save') }))

    await waitFor(() =>
      expect(api.updateSettings).toHaveBeenCalledWith(
        'conn-1',
        expect.objectContaining({ reserves_as_assets: true }),
      ),
    )
  })

  it('stays visible once on, so it can be turned off', async () => {
    const user = userEvent.setup()
    renderWithProviders(
      <ConnectionSettingsDialog
        open
        onClose={vi.fn()}
        connection={connection({ reserves_as_assets: true })}
      />,
    )

    const toggle = screen.getByLabelText(t('connections.reservesAsAssets'))
    expect(toggle).toBeChecked()
    await user.click(toggle)
    await user.click(screen.getByRole('button', { name: t('common.save') }))

    await waitFor(() =>
      expect(api.updateSettings).toHaveBeenCalledWith(
        'conn-1',
        expect.objectContaining({ reserves_as_assets: false }),
      ),
    )
  })

  it('refreshes the assets from what the server saved, not the form', async () => {
    const user = userEvent.setup()
    // Saved off, yet the server answers on (another save won meanwhile).
    api.updateSettings.mockResolvedValue(connection({ reserves_as_assets: true }))
    renderWithProviders(
      <ConnectionSettingsDialog open onClose={vi.fn()} connection={connection()} hasReservedBalances />,
    )

    await user.click(screen.getByRole('button', { name: t('common.save') }))

    expect(api.updateSettings).toHaveBeenCalledWith(
      'conn-1',
      expect.objectContaining({ reserves_as_assets: false }),
    )
    await waitFor(() => expect(api.invalidateSyncedRecords).toHaveBeenCalled())
  })

  it('refreshes the assets when the dialog closes before the save returns', async () => {
    const user = userEvent.setup()
    let resolve: (value: BankConnection) => void = () => {}
    api.updateSettings.mockReturnValue(new Promise<BankConnection>((r) => { resolve = r }))
    const on = connection({ reserves_as_assets: true })
    const { rerender } = renderWithProviders(
      <ConnectionSettingsDialog open onClose={vi.fn()} connection={on} />,
    )

    await user.click(screen.getByLabelText(t('connections.reservesAsAssets')))
    await user.click(screen.getByRole('button', { name: t('common.save') }))
    rerender(<ConnectionSettingsDialog open={false} onClose={vi.fn()} connection={null} />)
    resolve(connection({ reserves_as_assets: false }))

    await waitFor(() => expect(api.invalidateSyncedRecords).toHaveBeenCalled())
  })

  it('leaves the assets alone when the switch did not change', async () => {
    const user = userEvent.setup()
    const onClose = vi.fn()
    renderWithProviders(
      <ConnectionSettingsDialog open onClose={onClose} connection={connection()} hasReservedBalances />,
    )

    await user.click(screen.getByRole('button', { name: t('common.save') }))

    // The save has finished once the dialog closes itself.
    await waitFor(() => expect(onClose).toHaveBeenCalled())
    expect(api.invalidateSyncedRecords).not.toHaveBeenCalled()
  })
})
