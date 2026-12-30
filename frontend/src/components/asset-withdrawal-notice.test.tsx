import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, screen, waitFor, within } from '@testing-library/react'

import { WithdrawalNotice } from '@/components/asset-withdrawal-notice'
import { renderWithProviders, t } from '@/test/utils'
import type { Asset } from '@/types'

const api = vi.hoisted(() => ({ assets: { update: vi.fn() } }))
const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn() }))
const display = vi.hoisted(() => ({ locale: 'en-US' }))

vi.mock('@/lib/api', () => ({ assets: api.assets }))
vi.mock('sonner', () => ({ toast }))
vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => display.locale,
  useDisplayLocaleSettled: () => true,
  useDateLocale: () => 'en-US',
}))
vi.mock('@/hooks/use-timezone', () => ({ useEffectiveTimezone: () => 'UTC' }))
vi.mock('@/lib/date-utils', async (original) => ({
  ...(await original<typeof import('@/lib/date-utils')>()),
  todayInTimezone: () => '2026-12-17',
}))

const held = { id: 'asset-1', currency: 'BRL', purchase_date: null, unconfirmed_withdrawal: true } as Asset
const onChanged = vi.fn()
const confirmLabel = t('assets.unconfirmedWithdrawal.confirm')

function renderNotice(asset: Asset = held, canWrite = true) {
  return renderWithProviders(
    <WithdrawalNotice asset={asset} canWrite={canWrite} onChanged={onChanged} />,
  )
}

function openDialog() {
  fireEvent.click(screen.getByRole('button', { name: confirmLabel }))
  return within(screen.getByRole('dialog'))
}

beforeEach(() => {
  vi.clearAllMocks()
  display.locale = 'en-US'
  api.assets.update.mockResolvedValue(held)
})

describe('WithdrawalNotice', () => {
  it('shows nothing for a holding the provider still reports', () => {
    renderNotice({ ...held, unconfirmed_withdrawal: false })
    expect(screen.queryByTestId('unconfirmed-withdrawal')).not.toBeInTheDocument()
  })

  it('tells a view-only member, without the action', () => {
    renderNotice(held, false)
    expect(screen.getByTestId('unconfirmed-withdrawal')).toHaveTextContent(
      t('assets.unconfirmedWithdrawal.title'),
    )
    expect(screen.queryByText(t('assets.unconfirmedWithdrawal.countedTwice'))).not.toBeInTheDocument()
    expect(screen.queryByRole('button')).not.toBeInTheDocument()
  })

  it('confirms with today and no amount by default, once', async () => {
    renderNotice()
    expect(screen.getByText(t('assets.unconfirmedWithdrawal.countedTwice'))).toBeVisible()
    const send = openDialog().getByRole('button', { name: confirmLabel })
    fireEvent.click(send)
    fireEvent.click(send)

    await waitFor(() => expect(onChanged).toHaveBeenCalledOnce())
    expect(api.assets.update).toHaveBeenCalledExactlyOnceWith('asset-1', { sell_date: '2026-12-17' })
    expect(toast.success).toHaveBeenCalledWith(t('assets.unconfirmedWithdrawal.confirmed'))
  })

  it('sends the chosen day and the amount typed in the display format', async () => {
    display.locale = 'pt-BR'
    renderNotice()
    const dialog = openDialog()
    fireEvent.change(dialog.getByLabelText(t('assets.unconfirmedWithdrawal.amountReceived')), {
      target: { value: '1.234,56' },
    })
    fireEvent.click(dialog.getByRole('button', { name: /Sell Date/ }))
    // A sale that has not happened yet can't be confirmed.
    expect(screen.getByRole('button', { name: '18' })).toBeDisabled()
    fireEvent.click(screen.getByRole('button', { name: '10' }))
    fireEvent.click(dialog.getByRole('button', { name: confirmLabel }))

    await waitFor(() =>
      expect(api.assets.update).toHaveBeenCalledWith('asset-1', {
        sell_date: '2026-12-10',
        sell_price: 1234.56,
      }),
    )
  })

  it('reads the amount in the format it was typed in, even if another loads', async () => {
    const { rerender } = renderNotice()
    const dialog = openDialog()
    fireEvent.change(dialog.getByLabelText(t('assets.unconfirmedWithdrawal.amountReceived')), {
      target: { value: '1.000' },
    })
    display.locale = 'pt-BR'
    rerender(<WithdrawalNotice asset={{ ...held }} canWrite onChanged={onChanged} />)
    fireEvent.click(dialog.getByRole('button', { name: confirmLabel }))

    await waitFor(() =>
      expect(api.assets.update).toHaveBeenCalledWith('asset-1', { sell_date: '2026-12-17', sell_price: 1 }),
    )
  })

  it.each(['abc', '-5'])('does not send %s as the amount received', (typed) => {
    renderNotice()
    const dialog = openDialog()
    fireEvent.change(dialog.getByLabelText(t('assets.unconfirmedWithdrawal.amountReceived')), {
      target: { value: typed },
    })
    expect(dialog.getByRole('alert')).toBeVisible()
    expect(dialog.getByRole('button', { name: confirmLabel })).toBeDisabled()
  })

  it('can be sent again after an error', async () => {
    api.assets.update.mockRejectedValueOnce(new Error('offline'))
    renderNotice()
    const dialog = openDialog()
    fireEvent.click(dialog.getByRole('button', { name: confirmLabel }))
    await waitFor(() => expect(toast.error).toHaveBeenCalled())
    await waitFor(() => expect(dialog.getByRole('button', { name: confirmLabel })).toBeEnabled())
    fireEvent.click(dialog.getByRole('button', { name: confirmLabel }))
    await waitFor(() => expect(onChanged).toHaveBeenCalledOnce())
  })
})
