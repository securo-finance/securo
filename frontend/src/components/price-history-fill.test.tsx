import { beforeEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, screen, waitFor, within } from '@testing-library/react'
import { HoldingPriceHistory, PerformancePriceHistoryNotice } from '@/components/price-history-fill'
import { assets, info, priceHistory } from '@/lib/api'
import { renderWithProviders } from '@/test/utils'
import type { HoldingGap, PriceHistoryGaps } from '@/types'

vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }))
vi.mock('@/lib/api', () => ({
  assets: { marketSearch: vi.fn() },
  priceHistory: { gaps: vi.fn(), fill: vi.fn(), remove: vi.fn() },
  info: { get: vi.fn() },
}))

const marketGap: HoldingGap = {
  asset_id: 'apple',
  name: 'Apple',
  currency: 'USD',
  start: '2026-01-05',
  end: '2026-05-31',
  query: 'AAPL',
  symbol: 'AAPL',
  has_filled_values: false,
}
const syncedGap: HoldingGap = {
  asset_id: 'petro',
  name: 'PETROBRAS PN',
  currency: 'BRL',
  start: '2026-01-05',
  end: '2026-05-31',
  query: 'PETR4',
  symbol: null,
  has_filled_values: false,
}

function serve(gaps: PriceHistoryGaps, enabled = true) {
  vi.mocked(info.get).mockResolvedValue({ features: { agents: false, price_history_backfill: enabled } })
  vi.mocked(priceHistory.gaps).mockResolvedValue(gaps)
}

describe('HoldingPriceHistory', () => {
  beforeEach(() => vi.clearAllMocks())

  it('offers to fill a gap and fills it with the holding’s own symbol', async () => {
    serve({ gaps: [marketGap], filled_asset_ids: [] })
    vi.mocked(priceHistory.fill).mockResolvedValue({ status: 'filled', filled: 100 })
    renderWithProviders(<HoldingPriceHistory assetId="apple" canWrite dateLocale="en-US" />)

    expect(await screen.findByText(/No values before Jun 1, 2026/)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Remove filled-in values' })).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Fill in from market history' }))
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText('Symbol: AAPL')).toBeInTheDocument()
    fireEvent.click(within(dialog).getByRole('button', { name: 'Fill in from market history' }))

    await waitFor(() => expect(priceHistory.fill).toHaveBeenCalledWith('apple', 'AAPL'))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
  })

  it('shows nothing for a holding without a gap or filled-in values, and nothing when switched off', async () => {
    serve({ gaps: [marketGap], filled_asset_ids: [] })
    const { unmount } = renderWithProviders(<HoldingPriceHistory assetId="other" canWrite dateLocale="en-US" />)
    await waitFor(() => expect(priceHistory.gaps).toHaveBeenCalled())
    expect(screen.queryByTestId('holding-price-history')).not.toBeInTheDocument()
    unmount()

    vi.clearAllMocks()
    serve({ gaps: [marketGap], filled_asset_ids: [] }, false)
    renderWithProviders(<HoldingPriceHistory assetId="apple" canWrite dateLocale="en-US" />)
    await waitFor(() => expect(info.get).toHaveBeenCalled())
    // Let the resolved flags reach the component before asserting nothing was asked.
    await act(async () => {
      await vi.mocked(info.get).mock.results[0].value
    })
    expect(priceHistory.gaps).not.toHaveBeenCalled()
    expect(screen.queryByTestId('holding-price-history')).not.toBeInTheDocument()
  })

  it('removes filled-in values', async () => {
    serve({ gaps: [], filled_asset_ids: ['apple'] })
    vi.mocked(priceHistory.remove).mockResolvedValue({ removed: 100 })
    renderWithProviders(<HoldingPriceHistory assetId="apple" canWrite dateLocale="en-US" />)

    expect(await screen.findByText('Some values were filled in from market history.')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Remove filled-in values' }))
    const confirm = await screen.findByRole('dialog')
    expect(priceHistory.remove).not.toHaveBeenCalled()
    fireEvent.click(within(confirm).getByRole('button', { name: 'Delete' }))
    await waitFor(() => expect(priceHistory.remove).toHaveBeenCalledWith('apple'))
  })

  it('gives a viewer no action', async () => {
    serve({ gaps: [marketGap], filled_asset_ids: ['apple'] })
    renderWithProviders(<HoldingPriceHistory assetId="apple" canWrite={false} dateLocale="en-US" />)
    expect(await screen.findByTestId('holding-price-history')).toBeInTheDocument()
    expect(screen.queryByRole('button')).not.toBeInTheDocument()
  })

  it('searches a synced holding’s symbol, picks the closest match and reports a mismatch', async () => {
    serve({ gaps: [syncedGap], filled_asset_ids: [] })
    vi.mocked(assets.marketSearch).mockResolvedValue([
      { symbol: 'PETR4.SA', name: 'Petrobras PN', exchange: 'São Paulo', quote_type: 'EQUITY' },
      { symbol: 'PBR', name: 'Petrobras ADR', exchange: 'NYSE', quote_type: 'EQUITY' },
    ])
    vi.mocked(priceHistory.fill).mockResolvedValue({ status: 'mismatch', filled: 0 })
    renderWithProviders(<HoldingPriceHistory assetId="petro" canWrite dateLocale="en-US" />)

    fireEvent.click(await screen.findByRole('button', { name: 'Fill in from market history' }))
    const dialog = await screen.findByRole('dialog')
    const closest = await within(dialog).findByRole('radio', { name: /PETR4\.SA/ })
    await waitFor(() => expect(closest).toBeChecked())
    expect(assets.marketSearch).toHaveBeenCalledWith('PETR4', 6, 'BRL')

    fireEvent.click(within(dialog).getByRole('radio', { name: /PBR/ }))
    fireEvent.click(within(dialog).getByRole('button', { name: 'Fill in from market history' }))
    await waitFor(() => expect(priceHistory.fill).toHaveBeenCalledWith('petro', 'PBR'))
    expect(await within(dialog).findByRole('status')).toHaveTextContent("don't match")
  })
})

describe('PerformancePriceHistoryNotice', () => {
  beforeEach(() => vi.clearAllMocks())

  it('counts the holdings whose gap the period reaches and fills them all', async () => {
    const old = { ...syncedGap, asset_id: 'old', name: 'Old', end: '2024-12-31' }
    const filledBefore = { ...syncedGap, asset_id: 'filled', name: 'Filled', has_filled_values: true }
    const outOfView = { ...marketGap, asset_id: 'elsewhere', name: 'Elsewhere' }
    serve({ gaps: [marketGap, old, filledBefore, outOfView], filled_asset_ids: ['filled'] })
    vi.mocked(assets.marketSearch).mockResolvedValue([])
    vi.mocked(priceHistory.fill).mockResolvedValue({ status: 'filled', filled: 10 })
    renderWithProviders(<PerformancePriceHistoryNotice periodStart="2025-12-09" assetIds={['apple', 'old', 'filled']} canWrite dateLocale="en-US" />)

    expect(await screen.findByText(/1 holding has no values before it was added/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Fill them in' }))
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getAllByTestId('price-history-row')).toHaveLength(1)
    fireEvent.click(within(dialog).getByRole('button', { name: 'Fill in from market history' }))
    await waitFor(() => expect(priceHistory.fill).toHaveBeenCalledTimes(1))
  })
})

describe('PriceHistoryFillDialog', () => {
  beforeEach(() => vi.clearAllMocks())

  it('tells which holding still needs a symbol instead of skipping it', async () => {
    serve({ gaps: [syncedGap], filled_asset_ids: [] })
    vi.mocked(assets.marketSearch).mockResolvedValue([])
    renderWithProviders(<HoldingPriceHistory assetId="petro" canWrite dateLocale="en-US" />)
    fireEvent.click(await screen.findByRole('button', { name: 'Fill in from market history' }))
    const dialog = await screen.findByRole('dialog')
    await within(dialog).findByText(/No symbols found/)
    fireEvent.click(within(dialog).getByRole('button', { name: 'Fill in from market history' }))
    expect(await within(dialog).findByRole('status')).toHaveTextContent('Pick a symbol first.')
    expect(priceHistory.fill).not.toHaveBeenCalled()
  })
})

describe('SymbolPicker', () => {
  beforeEach(() => vi.clearAllMocks())

  it('drops the pick when a new search finds nothing', async () => {
    serve({ gaps: [syncedGap], filled_asset_ids: [] })
    vi.mocked(assets.marketSearch).mockImplementation(async (q: string) =>
      q === 'PETR4' ? [{ symbol: 'PETR4.SA', name: 'Petrobras PN', exchange: 'São Paulo', quote_type: 'EQUITY' }] : [],
    )
    renderWithProviders(<HoldingPriceHistory assetId="petro" canWrite dateLocale="en-US" />)
    fireEvent.click(await screen.findByRole('button', { name: 'Fill in from market history' }))
    const dialog = await screen.findByRole('dialog')
    await waitFor(() => expect(within(dialog).getByRole('radio', { name: /PETR4\.SA/ })).toBeChecked())

    fireEvent.change(within(dialog).getByRole('textbox'), { target: { value: 'nothing here' } })
    await within(dialog).findByText(/No symbols found/)
    fireEvent.click(within(dialog).getByRole('button', { name: 'Fill in from market history' }))
    expect(await within(dialog).findByRole('status')).toHaveTextContent('Pick a symbol first.')
    expect(priceHistory.fill).not.toHaveBeenCalled()
  })
})

describe('Finished results', () => {
  beforeEach(() => vi.clearAllMocks())

  it('treats nothing left to fill as done and closes', async () => {
    serve({ gaps: [marketGap], filled_asset_ids: [] })
    vi.mocked(priceHistory.fill).mockResolvedValue({ status: 'no_gap', filled: 0 })
    renderWithProviders(<HoldingPriceHistory assetId="apple" canWrite dateLocale="en-US" />)
    fireEvent.click(await screen.findByRole('button', { name: 'Fill in from market history' }))
    const dialog = await screen.findByRole('dialog')
    fireEvent.click(within(dialog).getByRole('button', { name: 'Fill in from market history' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(priceHistory.gaps).toHaveBeenCalledTimes(2)
  })
})

describe('Rate limits', () => {
  beforeEach(() => vi.clearAllMocks())

  it('says to try again later and keeps the row to fill', async () => {
    serve({ gaps: [marketGap], filled_asset_ids: [] })
    vi.mocked(priceHistory.fill).mockRejectedValue({ isAxiosError: true, response: { status: 429 } })
    renderWithProviders(<HoldingPriceHistory assetId="apple" canWrite dateLocale="en-US" />)
    fireEvent.click(await screen.findByRole('button', { name: 'Fill in from market history' }))
    const dialog = await screen.findByRole('dialog')
    fireEvent.click(within(dialog).getByRole('button', { name: 'Fill in from market history' }))
    expect(await within(dialog).findByRole('status')).toHaveTextContent('Try again in a minute.')
    expect(within(dialog).getByRole('button', { name: 'Fill in from market history' })).toBeEnabled()
  })
})
