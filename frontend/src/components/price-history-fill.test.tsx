import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, screen, waitFor, within } from '@testing-library/react'
import { focusManager } from '@tanstack/react-query'
import { HoldingPriceHistory, PerformancePriceHistoryNotice } from '@/components/price-history-fill'
import { assets, priceHistory } from '@/lib/api'
import { renderWithProviders } from '@/test/utils'
import type { HoldingGap, PriceHistoryFillStatus, PriceHistoryGaps } from '@/types'

vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }))
vi.mock('@/lib/api', () => ({
  assets: { marketSearch: vi.fn() },
  priceHistory: { gaps: vi.fn(), fill: vi.fn(), remove: vi.fn() },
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

function serve(gaps: PriceHistoryGaps) {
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

  it('shows nothing for a holding without a gap or filled-in values', async () => {
    serve({ gaps: [marketGap], filled_asset_ids: [] })
    renderWithProviders(<HoldingPriceHistory assetId="other" canWrite dateLocale="en-US" />)
    await waitFor(() => expect(priceHistory.gaps).toHaveBeenCalled())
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
    // The server has none left once they are removed.
    vi.mocked(priceHistory.gaps).mockResolvedValue({ gaps: [], filled_asset_ids: [] })
    fireEvent.click(within(confirm).getByRole('button', { name: 'Delete' }))
    await waitFor(() => expect(priceHistory.remove).toHaveBeenCalledWith('apple'))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    await waitFor(() => expect(screen.queryByTestId('holding-price-history')).not.toBeInTheDocument())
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
    // Once filled, the server lists no gap for it any more.
    vi.mocked(priceHistory.gaps).mockResolvedValue({ gaps: [old, filledBefore, outOfView], filled_asset_ids: ['filled', 'apple'] })
    fireEvent.click(within(dialog).getByRole('button', { name: 'Fill in from market history' }))
    await waitFor(() => expect(priceHistory.fill).toHaveBeenCalledTimes(1))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    await waitFor(() => expect(screen.queryByText(/have no values before|has no values before/)).not.toBeInTheDocument())
  })

  it('keeps the dialog and its answer once the notice goes', async () => {
    serve({ gaps: [marketGap], filled_asset_ids: [] })
    vi.mocked(priceHistory.fill).mockResolvedValue({ status: 'trades_disagree', filled: 40, checked_from: '2026-03-16' })
    renderWithProviders(<PerformancePriceHistoryNotice periodStart="2025-12-09" assetIds={['apple']} canWrite dateLocale="en-US" />)
    fireEvent.click(await screen.findByRole('button', { name: 'Fill them in' }))
    const dialog = await screen.findByRole('dialog')
    // Filled from 16 March: the holding has filled-in values now, so the
    // notice leaves it to its own page and has nothing left to show.
    vi.mocked(priceHistory.gaps).mockResolvedValue({
      gaps: [{ ...marketGap, end: '2026-03-15', has_filled_values: true }],
      filled_asset_ids: ['apple'],
    })
    fireEvent.click(within(dialog).getByRole('button', { name: 'Fill in from market history' }))
    await waitFor(() => expect(priceHistory.gaps).toHaveBeenCalledTimes(2))
    await waitFor(() => expect(screen.queryByText(/has no values before/)).not.toBeInTheDocument())
    expect(within(screen.getByRole('dialog')).getByRole('status')).toHaveTextContent(/Nothing before Mar 16, 2026/)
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

describe('PriceHistoryFillDialog with many holdings', () => {
  beforeEach(() => vi.clearAllMocks())

  type Matches = Awaited<ReturnType<typeof assets.marketSearch>>
  type Fill = { status: PriceHistoryFillStatus; filled: number }
  const synced = (i: number): HoldingGap => ({ ...syncedGap, asset_id: `h${i}`, name: `Holding ${i}`, query: `Q${i}` })

  function deferred<T>() {
    let resolve!: (value: T) => void
    const promise = new Promise<T>((r) => { resolve = r })
    return { promise, resolve }
  }

  it('searches the synced holdings two at a time and fills once each has its match', async () => {
    const gaps = [1, 2, 3, 4, 5].map(synced)
    serve({ gaps, filled_asset_ids: [] })
    const searches = new Map<string, { promise: Promise<Matches>; resolve: (value: Matches) => void }>()
    vi.mocked(assets.marketSearch).mockImplementation((query) => {
      const d = deferred<Matches>()
      searches.set(query, d)
      return d.promise
    })
    renderWithProviders(<PerformancePriceHistoryNotice periodStart="2025-12-09" assetIds={gaps.map((g) => g.asset_id)} canWrite dateLocale="en-US" />)
    fireEvent.click(await screen.findByRole('button', { name: 'Fill them in' }))
    const dialog = await screen.findByRole('dialog')

    await waitFor(() => expect(assets.marketSearch).toHaveBeenCalledTimes(2))
    expect([...searches.keys()]).toEqual(['Q1', 'Q2'])
    expect(within(dialog).getByText('Finding symbols: 0 of 5')).toBeInTheDocument()
    const fill = within(dialog).getByRole('button', { name: 'Fill in from market history' })
    expect(fill).toBeDisabled()

    // Each answer lets the next row search, until every row has its match.
    for (let i = 1; i <= 5; i++) {
      await waitFor(() => expect(searches.has(`Q${i}`)).toBe(true))
      expect(searches.size).toBeLessThanOrEqual(i + 1)
      searches.get(`Q${i}`)!.resolve([{ symbol: `S${i}`, name: `Stock ${i}`, exchange: 'X', quote_type: 'EQUITY' }])
    }
    await waitFor(() => expect(fill).toBeEnabled())
    expect(assets.marketSearch).toHaveBeenCalledTimes(5)
    expect(within(dialog).queryByText(/Finding symbols/)).not.toBeInTheDocument()
  })

  it('waits for a search typed after the first one before filling', async () => {
    serve({ gaps: [synced(1)], filled_asset_ids: [] })
    const later = deferred<Matches>()
    vi.mocked(assets.marketSearch).mockImplementation((query) =>
      query === 'Q1'
        ? Promise.resolve([{ symbol: 'FIRST', name: 'First', exchange: 'X', quote_type: 'EQUITY' }])
        : later.promise,
    )
    vi.mocked(priceHistory.fill).mockResolvedValue({ status: 'filled', filled: 10 })
    renderWithProviders(<PerformancePriceHistoryNotice periodStart="2025-12-09" assetIds={['h1']} canWrite dateLocale="en-US" />)
    fireEvent.click(await screen.findByRole('button', { name: 'Fill them in' }))
    const dialog = await screen.findByRole('dialog')
    const fill = within(dialog).getByRole('button', { name: 'Fill in from market history' })
    await waitFor(() => expect(fill).toBeEnabled())

    fireEvent.change(within(dialog).getByRole('textbox'), { target: { value: 'another' } })
    expect(fill).toBeDisabled()
    await waitFor(() => expect(assets.marketSearch).toHaveBeenCalledWith('another', 6, 'BRL'))
    expect(fill).toBeDisabled()
    later.resolve([{ symbol: 'SECOND', name: 'Second', exchange: 'X', quote_type: 'EQUITY' }])
    await waitFor(() => expect(fill).toBeEnabled())
    fireEvent.click(fill)
    await waitFor(() => expect(priceHistory.fill).toHaveBeenCalledWith('h1', 'SECOND'))
  })

  it('says which holding it is filling, counted from the start of the batch', async () => {
    const gaps = [1, 2, 3].map((i) => ({ ...marketGap, asset_id: `m${i}`, name: `Market ${i}`, symbol: `M${i}` }))
    serve({ gaps, filled_asset_ids: [] })
    const fills: { promise: Promise<Fill>; resolve: (value: Fill) => void }[] = []
    vi.mocked(priceHistory.fill).mockImplementation(() => {
      const d = deferred<Fill>()
      fills.push(d)
      return d.promise
    })
    renderWithProviders(<PerformancePriceHistoryNotice periodStart="2025-12-09" assetIds={gaps.map((g) => g.asset_id)} canWrite dateLocale="en-US" />)
    fireEvent.click(await screen.findByRole('button', { name: 'Fill them in' }))
    const dialog = await screen.findByRole('dialog')
    fireEvent.click(within(dialog).getByRole('button', { name: 'Fill in from market history' }))

    for (let i = 1; i <= 3; i++) {
      expect(await within(dialog).findByText(`Filling ${i} of 3…`)).toBeInTheDocument()
      await waitFor(() => expect(fills).toHaveLength(i))
      fills[i - 1].resolve({ status: 'filled', filled: 10 })
    }
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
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

  it('says from when a holding could be filled, and stays open so it is read', async () => {
    const { toast } = await import('sonner')
    serve({ gaps: [marketGap], filled_asset_ids: [] })
    vi.mocked(priceHistory.fill).mockResolvedValue({ status: 'trades_disagree', filled: 40, checked_from: '2026-03-16' })
    renderWithProviders(<HoldingPriceHistory assetId="apple" canWrite dateLocale="en-US" />)
    fireEvent.click(await screen.findByRole('button', { name: 'Fill in from market history' }))
    const dialog = await screen.findByRole('dialog')
    fireEvent.click(within(dialog).getByRole('button', { name: 'Fill in from market history' }))

    expect(await within(dialog).findByRole('status')).toHaveTextContent(
      /Nothing before Mar 16, 2026 can be filled in: .*such as a rights issue\./,
    )
    // What was filled is shown, and another fill would only repeat the answer.
    await waitFor(() => expect(toast.success).toHaveBeenCalled())
    expect(priceHistory.gaps).toHaveBeenCalledTimes(2)
    expect(within(dialog).getByRole('button', { name: 'Fill in from market history' })).toBeDisabled()
    expect(screen.getByRole('dialog')).toBeInTheDocument()
  })

  it('lets another symbol be tried after one whose prices match no trade', async () => {
    serve({ gaps: [syncedGap], filled_asset_ids: [] })
    vi.mocked(assets.marketSearch).mockResolvedValue([
      { symbol: 'PETR4.SA', name: 'Petrobras PN', exchange: 'São Paulo', quote_type: 'EQUITY' },
      { symbol: 'PBR', name: 'Petrobras ADR', exchange: 'NYSE', quote_type: 'EQUITY' },
    ])
    vi.mocked(priceHistory.fill).mockResolvedValue({ status: 'trades_disagree', filled: 0, checked_from: '2026-06-01' })
    renderWithProviders(<HoldingPriceHistory assetId="petro" canWrite dateLocale="en-US" />)
    fireEvent.click(await screen.findByRole('button', { name: 'Fill in from market history' }))
    const dialog = await screen.findByRole('dialog')
    await waitFor(() => expect(within(dialog).getByRole('radio', { name: /PETR4\.SA/ })).toBeChecked())
    const fill = within(dialog).getByRole('button', { name: 'Fill in from market history' })
    fireEvent.click(fill)
    expect(await within(dialog).findByRole('status')).toHaveTextContent(/Nothing before Jun 1, 2026/)

    // The same symbol would only give the same answer; another one may fit,
    // and has no answer until it is filled.
    await waitFor(() => expect(fill).toBeDisabled())
    const other = within(dialog).getByRole('radio', { name: /PBR/ })
    expect(other).toBeEnabled()
    fireEvent.click(other)
    await waitFor(() => expect(fill).toBeEnabled())
    expect(within(dialog).queryByRole('status')).not.toBeInTheDocument()
    // Back to the first: its answer stands again.
    fireEvent.click(within(dialog).getByRole('radio', { name: /PETR4\.SA/ }))
    expect(await within(dialog).findByRole('status')).toHaveTextContent(/Nothing before Jun 1, 2026/)
    expect(fill).toBeDisabled()
    fireEvent.click(other)
    vi.mocked(priceHistory.fill).mockResolvedValue({ status: 'filled', filled: 100, checked_from: null })
    fireEvent.click(fill)
    await waitFor(() => expect(priceHistory.fill).toHaveBeenLastCalledWith('petro', 'PBR'))
  })
})

describe('After the trades disagree', () => {
  beforeEach(() => vi.clearAllMocks())

  async function fillOnce() {
    fireEvent.click(await screen.findByRole('button', { name: /Fill in from market history|Fill them in/ }))
    const dialog = await screen.findByRole('dialog')
    fireEvent.click(within(dialog).getByRole('button', { name: 'Fill in from market history' }))
    expect(await within(dialog).findByRole('status')).toHaveTextContent(/Nothing before/)
    fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
  }

  it('stops offering a market-priced holding a fill that would only repeat the answer', async () => {
    serve({ gaps: [marketGap], filled_asset_ids: [] })
    vi.mocked(priceHistory.fill).mockResolvedValue({ status: 'trades_disagree', filled: 0, checked_from: '2026-06-01' })
    renderWithProviders(<HoldingPriceHistory assetId="apple" canWrite dateLocale="en-US" />)
    expect(await screen.findByText(/They can be filled in from market history/)).toBeInTheDocument()
    await fillOnce()

    const notice = screen.getByTestId('holding-price-history')
    expect(notice).toHaveTextContent(
      "No values before Jun 1, 2026. This symbol's prices before then don't match the holding's trades, so they can't be filled in from market history.",
    )
    expect(within(notice).queryByRole('button', { name: 'Fill in from market history' })).not.toBeInTheDocument()
  })

  it('says so for the gap left once the days the trades allow are filled', async () => {
    serve({ gaps: [marketGap], filled_asset_ids: [] })
    vi.mocked(priceHistory.fill).mockImplementation(async () => {
      // The server keeps the days from checked_from on: the gap now ends the day before.
      serve({ gaps: [{ ...marketGap, end: '2026-03-15', has_filled_values: true }], filled_asset_ids: ['apple'] })
      return { status: 'trades_disagree', filled: 40, checked_from: '2026-03-16' }
    })
    renderWithProviders(<HoldingPriceHistory assetId="apple" canWrite dateLocale="en-US" />)
    await fillOnce()

    const notice = screen.getByTestId('holding-price-history')
    await waitFor(() => expect(notice).toHaveTextContent(/No values before Mar 16, 2026\. .* can't be filled in/))
    expect(within(notice).queryByRole('button', { name: 'Fill in from market history' })).not.toBeInTheDocument()
    expect(within(notice).getByRole('button', { name: 'Remove filled-in values' })).toBeInTheDocument()
  })

  it('keeps offering a fill while the gap reaches past the day checked from', async () => {
    serve({ gaps: [marketGap], filled_asset_ids: [] })
    vi.mocked(priceHistory.fill).mockResolvedValue({ status: 'trades_disagree', filled: 0, checked_from: '2026-03-16' })
    renderWithProviders(<HoldingPriceHistory assetId="apple" canWrite dateLocale="en-US" />)
    await fillOnce()
    expect(screen.getByTestId('holding-price-history')).toHaveTextContent(/They can be filled in from market history/)
    expect(screen.getByRole('button', { name: 'Fill in from market history' })).toBeInTheDocument()
  })

  it('offers the fill again once the holding is linked to another symbol', async () => {
    serve({ gaps: [marketGap], filled_asset_ids: [] })
    vi.mocked(priceHistory.fill).mockResolvedValue({ status: 'trades_disagree', filled: 0, checked_from: '2026-06-01' })
    const { queryClient } = renderWithProviders(<HoldingPriceHistory assetId="apple" canWrite dateLocale="en-US" />)
    await fillOnce()
    expect(screen.queryByRole('button', { name: 'Fill in from market history' })).not.toBeInTheDocument()

    // Relinked: its gap now carries the new symbol, which was never tried.
    serve({ gaps: [{ ...marketGap, symbol: 'APC.DE' }], filled_asset_ids: [] })
    await queryClient.invalidateQueries({ queryKey: ['price-history', 'gaps'] })
    expect(await screen.findByRole('button', { name: 'Fill in from market history' })).toBeInTheDocument()
    expect(screen.getByTestId('holding-price-history')).toHaveTextContent(/They can be filled in from market history/)
  })

  it('keeps offering a synced holding a fill, since another symbol may fit', async () => {
    serve({ gaps: [syncedGap], filled_asset_ids: [] })
    vi.mocked(assets.marketSearch).mockResolvedValue([
      { symbol: 'PETR4.SA', name: 'Petrobras PN', exchange: 'São Paulo', quote_type: 'EQUITY' },
    ])
    vi.mocked(priceHistory.fill).mockResolvedValue({ status: 'trades_disagree', filled: 0, checked_from: '2026-06-01' })
    renderWithProviders(<HoldingPriceHistory assetId="petro" canWrite dateLocale="en-US" />)
    fireEvent.click(await screen.findByRole('button', { name: 'Fill in from market history' }))
    const dialog = await screen.findByRole('dialog')
    await waitFor(() => expect(within(dialog).getByRole('radio', { name: /PETR4\.SA/ })).toBeChecked())
    fireEvent.click(within(dialog).getByRole('button', { name: 'Fill in from market history' }))
    expect(await within(dialog).findByRole('status')).toHaveTextContent(/Nothing before/)
    fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(screen.getByTestId('holding-price-history')).toHaveTextContent(/They can be filled in from market history/)
    expect(screen.getByRole('button', { name: 'Fill in from market history' })).toBeInTheDocument()
  })

  it('takes the holding off the Performance notice', async () => {
    serve({ gaps: [marketGap], filled_asset_ids: [] })
    vi.mocked(priceHistory.fill).mockResolvedValue({ status: 'trades_disagree', filled: 0, checked_from: '2026-06-01' })
    renderWithProviders(<PerformancePriceHistoryNotice periodStart="2025-12-09" assetIds={['apple']} canWrite dateLocale="en-US" />)
    expect(await screen.findByText(/1 holding has no values before it was added/)).toBeInTheDocument()
    await fillOnce()
    expect(screen.queryByTestId('performance-price-history')).not.toBeInTheDocument()
  })
})

describe('Searches fetched again', () => {
  beforeEach(() => vi.clearAllMocks())
  afterEach(() => focusManager.setFocused(undefined))

  it('keeps the pick and its answer while the same search is fetched again', async () => {
    serve({ gaps: [syncedGap], filled_asset_ids: [] })
    vi.mocked(assets.marketSearch).mockResolvedValue([
      { symbol: 'PETR4.SA', name: 'Petrobras PN', exchange: 'São Paulo', quote_type: 'EQUITY' },
    ])
    vi.mocked(priceHistory.fill).mockResolvedValue({ status: 'trades_disagree', filled: 0, checked_from: '2026-06-01' })
    renderWithProviders(<HoldingPriceHistory assetId="petro" canWrite dateLocale="en-US" />)
    fireEvent.click(await screen.findByRole('button', { name: 'Fill in from market history' }))
    const dialog = await screen.findByRole('dialog')
    await waitFor(() => expect(within(dialog).getByRole('radio', { name: /PETR4\.SA/ })).toBeChecked())
    fireEvent.click(within(dialog).getByRole('button', { name: 'Fill in from market history' }))
    expect(await within(dialog).findByRole('status')).toHaveTextContent(/Nothing before Jun 1, 2026/)

    // The window comes back into focus and the search is fetched again, slowly.
    vi.mocked(assets.marketSearch).mockReturnValue(new Promise(() => {}))
    const calls = vi.mocked(assets.marketSearch).mock.calls.length
    focusManager.setFocused(false)
    focusManager.setFocused(true)
    await waitFor(() => expect(vi.mocked(assets.marketSearch).mock.calls.length).toBeGreaterThan(calls))
    expect(within(dialog).getByRole('radio', { name: /PETR4\.SA/ })).toBeChecked()
    expect(within(dialog).getByRole('status')).toHaveTextContent(/Nothing before Jun 1, 2026/)
    expect(within(dialog).getByRole('button', { name: 'Fill in from market history' })).toBeDisabled()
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
