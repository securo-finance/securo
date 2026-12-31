import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, screen, waitFor, within } from '@testing-library/react'
import { toast } from 'sonner'
import { HoldingPriceHistory, PerformancePriceHistoryNotice } from '@/components/price-history-fill'
import { assets, priceHistory } from '@/lib/api'
import { renderWithProviders } from '@/test/utils'
import type { HoldingGap, PriceHistoryFillResult } from '@/types'

const display = vi.hoisted(() => ({ locale: 'en-US', settled: true }))
vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => display.locale,
  useDisplayLocaleSettled: () => display.settled,
}))
vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }))
vi.mock('@/lib/api', () => ({
  assets: { marketSearch: vi.fn() },
  priceHistory: { gaps: vi.fn(), fill: vi.fn(), remove: vi.fn() },
}))

const INDEXES = ['CDI', 'SELIC', 'IPCA']
const fixed: HoldingGap = {
  asset_id: 'fixed',
  name: 'Emergency fund',
  currency: 'BRL',
  start: '2026-08-25',
  end: '2026-09-24',
  query: 'CDB',
  symbol: null,
  has_filled_values: false,
  accrual: { rate: { annual_rate: 15.05, index: null, index_percent: 100 }, indexes: INDEXES },
}
const indexed: HoldingGap = {
  ...fixed,
  asset_id: 'indexed',
  name: 'Trip',
  accrual: { rate: { annual_rate: 0, index: 'CDI', index_percent: 102 }, indexes: INDEXES },
}
const market: HoldingGap = { ...fixed, asset_id: 'apple', name: 'Apple', currency: 'USD', symbol: 'AAPL', accrual: null }

function serve(...gaps: HoldingGap[]) {
  vi.mocked(priceHistory.gaps).mockResolvedValue({ gaps, filled_asset_ids: [], accrual_asset_ids: [] })
}

async function openFor(gap: HoldingGap) {
  serve(gap)
  const view = renderWithProviders(<HoldingPriceHistory assetId={gap.asset_id} canWrite dateLocale="en-US" />)
  fireEvent.click(await screen.findByRole('button', { name: 'Fill in from the interest rate' }))
  const dialog = await screen.findByRole('dialog')
  const fill = () => fireEvent.click(within(dialog).getByRole('button', { name: 'Fill in from the interest rate' }))
  const type = (label: string, value: string) =>
    fireEvent.change(within(dialog).getByLabelText(label), { target: { value } })
  return { ...view, dialog, fill, type }
}

async function openForAll(...gaps: HoldingGap[]) {
  serve(...gaps)
  renderWithProviders(
    <PerformancePriceHistoryNotice periodStart="2025-12-09" assetIds={gaps.map((g) => g.asset_id)} canWrite dateLocale="en-US" />,
  )
  fireEvent.click(await screen.findByRole('button', { name: 'Fill them in' }))
  return screen.findByRole('dialog')
}

describe('Fixed income filled in from its rate', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    display.locale = 'en-US'
    display.settled = true
    vi.mocked(priceHistory.fill).mockResolvedValue({ status: 'filled', filled: 21 })
  })

  it('fills with the rate its connection states', async () => {
    const { dialog, fill } = await openFor(fixed)
    expect(within(dialog).getByRole('heading', { name: 'Fill in from the interest rate' })).toBeInTheDocument()
    expect(screen.getByText(/They can be filled in from its interest rate/)).toBeInTheDocument()
    expect(within(dialog).getByLabelText('% a year')).toHaveValue('15.05')
    expect(within(dialog).getByText(/As the bank states it/)).toBeVisible()
    expect(assets.marketSearch).not.toHaveBeenCalled()

    fill()
    await waitFor(() =>
      expect(priceHistory.fill).toHaveBeenCalledWith('fixed', { annual_rate: 15.05, index: null, index_percent: 100 }),
    )
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    // Not "from market history": nothing here came from a market.
    expect(toast.success).toHaveBeenCalledWith('21 days filled in')
  })

  it('sends a percentage of an index and the rate on top, none when left empty', async () => {
    const { dialog, fill, type } = await openFor(indexed)
    expect(within(dialog).getByLabelText('% of the index')).toHaveValue('102')
    type('Plus % a year', '')
    fill()
    await waitFor(() =>
      expect(priceHistory.fill).toHaveBeenCalledWith('indexed', { annual_rate: 0, index: 'CDI', index_percent: 102 }),
    )
  })

  it('writes and reads a rate in the workspace number format', async () => {
    display.locale = 'pt-BR'
    const { dialog, fill, type } = await openFor(fixed)
    expect(within(dialog).getByLabelText('% a year')).toHaveValue('15,05')
    type('% a year', '14,8')
    // No longer what the bank states, until it is typed back.
    const hint = within(dialog).getByText(/As the bank states it/)
    expect(hint).toHaveClass('invisible')
    type('% a year', '15,05')
    expect(hint).not.toHaveClass('invisible')
    type('% a year', '14,8')
    fill()
    await waitFor(() =>
      expect(priceHistory.fill).toHaveBeenCalledWith('fixed', expect.objectContaining({ annual_rate: 14.8 })),
    )
  })

  it('keeps the rate closed until the number format is known, then writes it in that one', async () => {
    display.settled = false
    const { dialog, rerender } = await openFor(fixed)
    expect(within(dialog).getByLabelText('% a year')).toBeDisabled()
    expect(within(dialog).getByRole('button', { name: 'Fill in from the interest rate' })).toBeDisabled()
    display.settled = true
    display.locale = 'pt-BR'
    rerender(<HoldingPriceHistory assetId="fixed" canWrite dateLocale="en-US" />)
    expect(within(dialog).getByLabelText('% a year')).toBeEnabled()
    expect(within(dialog).getByLabelText('% a year')).toHaveValue('15,05')
  })

  it('keeps the number format the rate is being typed in', async () => {
    const { dialog, fill, type, rerender } = await openFor(fixed)
    // In pt-BR this would read as fifteen thousand.
    type('% a year', '15.125')
    display.locale = 'pt-BR'
    rerender(<HoldingPriceHistory assetId="fixed" canWrite dateLocale="en-US" />)
    expect(within(dialog).getByLabelText('% a year')).toHaveValue('15.125')
    fill()
    await waitFor(() =>
      expect(priceHistory.fill).toHaveBeenCalledWith('fixed', expect.objectContaining({ annual_rate: 15.125 })),
    )
  })

  it('keeps the rate a running fill was sent', async () => {
    let answer: (result: PriceHistoryFillResult) => void = () => {}
    vi.mocked(priceHistory.fill).mockReturnValue(new Promise((resolve) => { answer = resolve }))
    const { dialog, fill } = await openFor(indexed)
    fill()
    await waitFor(() => expect(within(dialog).getByLabelText('% of the index')).toBeDisabled())
    expect(within(dialog).getByLabelText('Plus % a year')).toBeDisabled()
    expect(within(dialog).getByRole('combobox', { name: 'Grows at' })).toBeDisabled()
    answer({ status: 'no_data', filled: 0 })
    await waitFor(() => expect(within(dialog).getByLabelText('% of the index')).toBeEnabled())
  })

  it.each([
    ['% of the index', '0', false],
    ['% of the index', '0.0000004', false],
    ['% of the index', '0.000001', true],
    ['% of the index', '1000', true],
    ['% of the index', '1000.5', false],
    ['Plus % a year', '-1', false],
    ['Plus % a year', '1000', true],
    ['Plus % a year', '1000.5', false],
    ['Plus % a year', 'abc', false],
  ])('refuses a number the server would, at its field: %s %s', async (label, typed, accepted) => {
    const { dialog, fill, type } = await openFor(indexed)
    type(label, typed)
    if (accepted) {
      expect(within(dialog).queryByRole('alert')).not.toBeInTheDocument()
    } else {
      expect(within(dialog).getByRole('alert')).toHaveTextContent('Enter a valid amount')
    }
    fill()
    await waitFor(() => expect(vi.mocked(priceHistory.fill).mock.calls.length).toBe(accepted ? 1 : 0))
  })

  it('asks for a rate the connection does not state, until one is typed', async () => {
    const { dialog, fill, type } = await openFor({ ...fixed, accrual: { rate: null, indexes: INDEXES } })
    expect(within(dialog).getByLabelText('% a year')).toHaveValue('')
    expect(within(dialog).queryByText(/As the bank states it/)).not.toBeInTheDocument()
    fill()
    expect(await within(dialog).findByRole('status')).toHaveTextContent('Enter a fixed rate or the % of the index first.')
    expect(priceHistory.fill).not.toHaveBeenCalled()
    type('% a year', '12')
    expect(within(dialog).queryByRole('status')).not.toBeInTheDocument()
  })

  it('keeps an answer with the rate it was for', async () => {
    vi.mocked(priceHistory.fill).mockResolvedValue({ status: 'trades_disagree', filled: 0, checked_from: '2026-09-25' })
    const { dialog, fill, type } = await openFor(fixed)
    const button = within(dialog).getByRole('button', { name: 'Fill in from the interest rate' })
    type('% a year', '30')
    fill()
    const answer = await within(dialog).findByRole('status')
    expect(answer).toHaveTextContent('Nothing before Sep 25, 2026 can be filled in: at this rate')
    expect(answer).not.toHaveTextContent('symbol')
    // The same rate would only say it again; another one may be right.
    expect(button).toBeDisabled()
    type('% a year', '15.05')
    expect(within(dialog).queryByRole('status')).not.toBeInTheDocument()
    expect(button).toBeEnabled()
    type('% a year', '30.0')
    expect(within(dialog).getByRole('status')).toBeInTheDocument()
    fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }))
    expect(await screen.findByRole('button', { name: 'Fill in from the interest rate' })).toBeInTheDocument()
  })

  it('starts the rate over when moving between a fixed rate and an index', async () => {
    const { user, dialog } = await openFor(fixed)
    expect(within(dialog).getByRole('group', { name: 'Emergency fund' })).toBeInTheDocument()
    await user.click(within(dialog).getByRole('combobox', { name: 'Grows at' }))
    await user.click(await screen.findByRole('option', { name: 'CDI' }))
    // 15.05% a year on top of the CDI is not what a fixed 15.05% meant.
    expect(within(dialog).getByLabelText('Plus % a year')).toHaveValue('')
    fireEvent.change(within(dialog).getByLabelText('Plus % a year'), { target: { value: '1' } })
    await user.click(within(dialog).getByRole('combobox', { name: 'Grows at' }))
    await user.click(await screen.findByRole('option', { name: 'IPCA' }))
    expect(within(dialog).getByLabelText('Plus % a year')).toHaveValue('1')
  })

  it.each([null, fixed.accrual!.rate])('offers only a fixed rate, and says why, when the server reads no index', async (rate) => {
    const { user, dialog } = await openFor({ ...fixed, accrual: { rate, indexes: [] } })
    expect(within(dialog).getByText(/Rates that follow an index are turned off on this server/)).toBeVisible()
    await user.click(within(dialog).getByRole('combobox', { name: 'Grows at' }))
    expect((await screen.findAllByRole('option')).map((option) => option.textContent)).toEqual(['Fixed rate'])
  })

  it.each([
    [{ status: 'no_data', filled: 0 } as const, "Couldn't load the index for these days."],
    [new Error('network'), "Couldn't fill it in."],
  ])('does not blame the market source for a fill that failed', async (answer, text) => {
    if (answer instanceof Error) vi.mocked(priceHistory.fill).mockRejectedValue(answer)
    else vi.mocked(priceHistory.fill).mockResolvedValue(answer)
    const { dialog, fill } = await openFor(indexed)
    fill()
    expect(await within(dialog).findByRole('status')).toHaveTextContent(text)
  })

  it('names values filled in from the rate and what removing them does', async () => {
    vi.mocked(priceHistory.gaps).mockResolvedValue({ gaps: [], filled_asset_ids: ['fixed'], accrual_asset_ids: ['fixed'] })
    renderWithProviders(<HoldingPriceHistory assetId="fixed" canWrite dateLocale="en-US" />)
    expect(await screen.findByText('Some values were filled in from its interest rate.')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Remove filled-in values' }))
    const confirm = await screen.findByRole('dialog')
    expect(within(confirm).getByText(/deletes every value filled in from this holding's interest rate/)).toBeInTheDocument()
    vi.mocked(priceHistory.remove).mockResolvedValue({ removed: 21 })
    serve()
    fireEvent.click(within(confirm).getByRole('button', { name: 'Delete' }))
    await waitFor(() => expect(priceHistory.remove).toHaveBeenCalledWith('fixed'))
    await waitFor(() => expect(screen.queryByTestId('holding-price-history')).not.toBeInTheDocument())
  })

  it('fills market holdings and fixed income together from the Performance tab', async () => {
    vi.mocked(priceHistory.fill).mockResolvedValue({ status: 'filled', filled: 10 })
    const dialog = await openForAll(market, fixed)
    expect(within(dialog).getByRole('heading', { name: 'Fill in the days before holdings were added' })).toBeInTheDocument()
    expect(within(dialog).getAllByTestId('price-history-row')).toHaveLength(2)
    fireEvent.click(within(dialog).getByRole('button', { name: 'Fill them in' }))
    await waitFor(() => expect(priceHistory.fill).toHaveBeenCalledTimes(2))
    expect(priceHistory.fill).toHaveBeenCalledWith('apple', 'AAPL')
    expect(priceHistory.fill).toHaveBeenCalledWith('fixed', { annual_rate: 15.05, index: null, index_percent: 100 })
    await waitFor(() => expect(toast.success).toHaveBeenCalledWith('20 days filled in'))
    expect(assets.marketSearch).not.toHaveBeenCalled()
  })
})
