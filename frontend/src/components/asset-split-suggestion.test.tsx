import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, screen, waitFor, within } from '@testing-library/react'

import { SplitSuggestionNotice } from '@/components/asset-split-suggestion'
import { renderWithProviders, t } from '@/test/utils'
import type { Asset, AssetSplitSuggestion } from '@/types'

const api = vi.hoisted(() => ({
  assets: {
    splitSuggestions: vi.fn(),
    acceptSplitSuggestion: vi.fn(),
    dismissSplitSuggestion: vi.fn(),
  },
}))
const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn() }))

vi.mock('@/lib/api', () => ({ assets: api.assets }))
vi.mock('sonner', () => ({ toast }))
vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => 'en-US',
  useDisplayLocaleSettled: () => true,
  useDateLocale: () => 'en-US',
}))

const holding = { id: 'asset-1', currency: 'EUR' } as Asset

const estimated: AssetSplitSuggestion = {
  id: 'sug-1',
  asset_id: 'asset-1',
  date: '2026-10-27',
  old_units: 1,
  new_units: 100,
  source: 'estimated',
  price_before: 497.92,
  price_after: 5,
  units_before: 1.63,
  units_after: 163,
  average_price_before: 462,
  average_price_after: 4.62,
}
const listed: AssetSplitSuggestion = { ...estimated, id: 'sug-2', source: 'listed' }

function renderNotice(options: { canWrite?: boolean; mask?: (v: string) => string } = {}) {
  return renderWithProviders(
    <SplitSuggestionNotice
      asset={holding}
      canWrite={options.canWrite ?? true}
      locale="en-US"
      dateLocale="en-US"
      mask={options.mask ?? ((value) => value)}
      onChanged={onChanged}
    />,
  )
}

const onChanged = vi.fn()

beforeEach(() => {
  vi.clearAllMocks()
  api.assets.splitSuggestions.mockResolvedValue([estimated])
  api.assets.acceptSplitSuggestion.mockResolvedValue(holding)
  api.assets.dismissSplitSuggestion.mockResolvedValue(undefined)
})

describe('SplitSuggestionNotice', () => {
  it('shows the ratio, the date, the figures and the price change', async () => {
    renderNotice()

    const block = await screen.findByTestId('split-suggestion')
    expect(block).toHaveTextContent('Possible split 1 → 100 on Oct 27, 2026')
    expect(block).toHaveTextContent('Units 1.63 → 163 · average price €462.00 → €4.62')
    expect(block).toHaveTextContent('The price went from €497.92 to €5.00.')
    expect(block).toHaveTextContent(t('assets.splitSuggestion.alreadyInNewUnits'))
  })

  it('says whether the market source lists the split or it is estimated', async () => {
    api.assets.splitSuggestions.mockResolvedValue([estimated, listed])
    renderNotice()

    const blocks = await screen.findAllByTestId('split-suggestion')
    expect(blocks).toHaveLength(2)
    expect(blocks[0]).toHaveTextContent(t('assets.splitSuggestion.sourceEstimated'))
    expect(blocks[1]).toHaveTextContent(t('assets.splitSuggestion.sourceListed'))
  })

  it('shows nothing for another holding', async () => {
    api.assets.splitSuggestions.mockResolvedValue([{ ...estimated, asset_id: 'other' }])
    renderNotice()

    await waitFor(() => expect(api.assets.splitSuggestions).toHaveBeenCalled())
    expect(screen.queryByTestId('split-suggestion')).not.toBeInTheDocument()
  })

  it('leaves out the figures the server could not work out', async () => {
    api.assets.splitSuggestions.mockResolvedValue([
      { ...estimated, units_before: null, units_after: null, average_price_before: null, average_price_after: null },
    ])
    renderNotice()

    const block = await screen.findByTestId('split-suggestion')
    expect(block).not.toHaveTextContent('Units')
    expect(block).not.toHaveTextContent('average price')
  })

  it('confirms the split as suggested and refreshes what the dialog does, and the list', async () => {
    const { user } = renderNotice()

    await user.click(await screen.findByRole('button', { name: t('assets.splitSuggestion.confirm') }))

    await waitFor(() => expect(api.assets.acceptSplitSuggestion).toHaveBeenCalledExactlyOnceWith('sug-1', undefined))
    await waitFor(() => expect(onChanged).toHaveBeenCalledTimes(1))
    // Fetched at first, and again after the answer.
    await waitFor(() => expect(api.assets.splitSuggestions.mock.calls.length).toBeGreaterThanOrEqual(2))
    expect(toast.success).toHaveBeenCalledWith(t('assets.txSaved'))
  })

  it('accepts another ratio and date from the edit dialog', async () => {
    const { user } = renderNotice()

    await user.click(await screen.findByRole('button', { name: t('assets.splitSuggestion.edit') }))
    const dialog = await screen.findByRole('dialog')
    const oldUnits = within(dialog).getByLabelText(t('assets.splitOldUnits'))
    const newUnits = within(dialog).getByLabelText(t('assets.splitNewUnits'))
    expect(oldUnits).toHaveValue(1)
    expect(newUnits).toHaveValue(100)

    await user.clear(newUnits)
    await user.type(newUnits, '50')
    // The date picker opens a calendar; pick the 20th of the month shown.
    await user.click(within(dialog).getByRole('button', { name: /Oct 27, 2026|10\/27\/2026/ }))
    await user.click(await screen.findByRole('button', { name: /^20$/ }))
    await user.click(within(dialog).getByRole('button', { name: t('common.save') }))

    await waitFor(() =>
      expect(api.assets.acceptSplitSuggestion).toHaveBeenCalledExactlyOnceWith('sug-1', {
        old_units: 1,
        new_units: 50,
        date: '2026-10-20',
      }),
    )
  })

  it('does not save an invalid ratio', async () => {
    const { user } = renderNotice()

    await user.click(await screen.findByRole('button', { name: t('assets.splitSuggestion.edit') }))
    const dialog = await screen.findByRole('dialog')
    const newUnits = within(dialog).getByLabelText(t('assets.splitNewUnits'))
    await user.clear(newUnits)
    await user.type(newUnits, '1')

    expect(within(dialog).getByText(t('assets.splitInvalid'))).toBeInTheDocument()
    expect(within(dialog).getByRole('button', { name: t('common.save') })).toBeDisabled()
    expect(api.assets.acceptSplitSuggestion).not.toHaveBeenCalled()
  })

  it('dismisses the suggestion and takes the notice away', async () => {
    api.assets.dismissSplitSuggestion.mockImplementation(async () => {
      api.assets.splitSuggestions.mockResolvedValue([])
    })
    const { user } = renderNotice()

    await user.click(await screen.findByRole('button', { name: t('assets.splitSuggestion.dismiss') }))

    await waitFor(() => expect(screen.queryByTestId('split-suggestion')).not.toBeInTheDocument())
    expect(api.assets.dismissSplitSuggestion).toHaveBeenCalledExactlyOnceWith('sug-1')
    expect(api.assets.acceptSplitSuggestion).not.toHaveBeenCalled()
  })

  it.each([
    ['confirm', 'acceptSplitSuggestion'],
    ['dismiss', 'dismissSplitSuggestion'],
  ] as const)('sends one request when %s is double clicked', async (label, request) => {
    renderNotice()
    const button = await screen.findByRole('button', { name: t(`assets.splitSuggestion.${label}`) })

    // Both before React draws the button as disabled.
    fireEvent.click(button)
    fireEvent.click(button)

    await waitFor(() => expect(toast.success).toHaveBeenCalled())
    expect(api.assets[request]).toHaveBeenCalledTimes(1)
    expect(toast.error).not.toHaveBeenCalled()
    // Answered, and the refreshed list hasn't taken it away yet.
    expect(button).toBeDisabled()
  })

  it('sends one request when Save is double clicked', async () => {
    const { user } = renderNotice()
    await user.click(await screen.findByRole('button', { name: t('assets.splitSuggestion.edit') }))
    const save = within(await screen.findByRole('dialog')).getByRole('button', { name: t('common.save') })

    fireEvent.click(save)
    fireEvent.click(save)

    await waitFor(() => expect(toast.success).toHaveBeenCalled())
    expect(api.assets.acceptSplitSuggestion).toHaveBeenCalledTimes(1)
  })

  it('can be answered again after a failure', async () => {
    api.assets.acceptSplitSuggestion.mockRejectedValueOnce(new Error('network'))
    const { user } = renderNotice()
    const button = await screen.findByRole('button', { name: t('assets.splitSuggestion.confirm') })

    await user.click(button)
    await waitFor(() => expect(toast.error).toHaveBeenCalled())
    await waitFor(() => expect(button).toBeEnabled())
    await user.click(button)

    await waitFor(() => expect(toast.success).toHaveBeenCalled())
    expect(api.assets.acceptSplitSuggestion).toHaveBeenCalledTimes(2)
  })

  it('gives a viewer the notice without its buttons', async () => {
    renderNotice({ canWrite: false })

    const block = await screen.findByTestId('split-suggestion')
    expect(block).toHaveTextContent('Possible split 1 → 100')
    expect(screen.queryByRole('button')).not.toBeInTheDocument()
  })

  it('masks the figures in privacy mode', async () => {
    renderNotice({ mask: () => '•••' })

    const block = await screen.findByTestId('split-suggestion')
    expect(block).toHaveTextContent('Units ••• → ••• · average price ••• → •••')
    expect(block).toHaveTextContent('The price went from ••• to •••.')
    expect(block).not.toHaveTextContent('462')
    expect(block).not.toHaveTextContent('497')
  })

  it('shows the translated message when it was answered meanwhile, and asks the list again', async () => {
    api.assets.acceptSplitSuggestion.mockRejectedValue({
      response: { status: 409, data: { detail: 'This split suggestion was already answered.' } },
    })
    const { user } = renderNotice()

    await user.click(await screen.findByRole('button', { name: t('assets.splitSuggestion.confirm') }))

    await waitFor(() => expect(toast.error).toHaveBeenCalledWith(t('assets.splitSuggestion.answered')))
    await waitFor(() => expect(api.assets.splitSuggestions.mock.calls.length).toBeGreaterThanOrEqual(2))
    // Accepted in another tab, the holding has other units now.
    expect(onChanged).toHaveBeenCalled()
  })
})
