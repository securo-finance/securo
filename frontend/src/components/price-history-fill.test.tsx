import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, screen, waitFor, within } from '@testing-library/react'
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
  kind: 'market',
  model: null,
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
  kind: 'market',
  model: null,
}

function serve(gaps: PriceHistoryGaps) {
  vi.mocked(priceHistory.gaps).mockResolvedValue(gaps)
}

describe('HoldingPriceHistory', () => {
  beforeEach(() => vi.clearAllMocks())

  it('offers to fill a gap and fills it with the holding’s own symbol', async () => {
    serve({ gaps: [marketGap], filled_asset_ids: [], accrual_asset_ids: [] })
    vi.mocked(priceHistory.fill).mockResolvedValue({ status: 'filled', filled: 100 })
    renderWithProviders(<HoldingPriceHistory assetId="apple" canWrite locale="en-US" dateLocale="en-US" />)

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
    serve({ gaps: [marketGap], filled_asset_ids: [], accrual_asset_ids: [] })
    renderWithProviders(<HoldingPriceHistory assetId="other" canWrite locale="en-US" dateLocale="en-US" />)
    await waitFor(() => expect(priceHistory.gaps).toHaveBeenCalled())
    expect(screen.queryByTestId('holding-price-history')).not.toBeInTheDocument()
  })

  it('removes filled-in values', async () => {
    serve({ gaps: [], filled_asset_ids: ['apple'], accrual_asset_ids: [] })
    vi.mocked(priceHistory.remove).mockResolvedValue({ removed: 100 })
    renderWithProviders(<HoldingPriceHistory assetId="apple" canWrite locale="en-US" dateLocale="en-US" />)

    expect(await screen.findByText('Some values were filled in from market history.')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Remove filled-in values' }))
    const confirm = await screen.findByRole('dialog')
    expect(priceHistory.remove).not.toHaveBeenCalled()
    // The server has none left once they are removed.
    vi.mocked(priceHistory.gaps).mockResolvedValue({ gaps: [], filled_asset_ids: [], accrual_asset_ids: [] })
    fireEvent.click(within(confirm).getByRole('button', { name: 'Delete' }))
    await waitFor(() => expect(priceHistory.remove).toHaveBeenCalledWith('apple'))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    await waitFor(() => expect(screen.queryByTestId('holding-price-history')).not.toBeInTheDocument())
  })

  it('gives a viewer no action', async () => {
    serve({ gaps: [marketGap], filled_asset_ids: ['apple'], accrual_asset_ids: [] })
    renderWithProviders(<HoldingPriceHistory assetId="apple" canWrite={false} locale="en-US" dateLocale="en-US" />)
    expect(await screen.findByTestId('holding-price-history')).toBeInTheDocument()
    expect(screen.queryByRole('button')).not.toBeInTheDocument()
  })

  it('searches a synced holding’s symbol, picks the closest match and reports a mismatch', async () => {
    serve({ gaps: [syncedGap], filled_asset_ids: [], accrual_asset_ids: [] })
    vi.mocked(assets.marketSearch).mockResolvedValue([
      { symbol: 'PETR4.SA', name: 'Petrobras PN', exchange: 'São Paulo', quote_type: 'EQUITY' },
      { symbol: 'PBR', name: 'Petrobras ADR', exchange: 'NYSE', quote_type: 'EQUITY' },
    ])
    vi.mocked(priceHistory.fill).mockResolvedValue({ status: 'mismatch', filled: 0 })
    renderWithProviders(<HoldingPriceHistory assetId="petro" canWrite locale="en-US" dateLocale="en-US" />)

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
    serve({ gaps: [marketGap, old, filledBefore, outOfView], filled_asset_ids: ['filled'], accrual_asset_ids: [] })
    vi.mocked(assets.marketSearch).mockResolvedValue([])
    vi.mocked(priceHistory.fill).mockResolvedValue({ status: 'filled', filled: 10 })
    renderWithProviders(<PerformancePriceHistoryNotice periodStart="2025-12-09" assetIds={['apple', 'old', 'filled']} canWrite locale="en-US" dateLocale="en-US" />)

    expect(await screen.findByText(/1 holding has no values before it was added/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Fill them in' }))
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getAllByTestId('price-history-row')).toHaveLength(1)
    // Once filled, the server lists no gap for it any more.
    vi.mocked(priceHistory.gaps).mockResolvedValue({ gaps: [old, filledBefore, outOfView], filled_asset_ids: ['filled', 'apple'], accrual_asset_ids: [] })
    fireEvent.click(within(dialog).getByRole('button', { name: 'Fill in from market history' }))
    await waitFor(() => expect(priceHistory.fill).toHaveBeenCalledTimes(1))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    await waitFor(() => expect(screen.queryByText(/have no values before|has no values before/)).not.toBeInTheDocument())
  })
})

describe('PriceHistoryFillDialog', () => {
  beforeEach(() => vi.clearAllMocks())

  it('tells which holding still needs a symbol instead of skipping it', async () => {
    serve({ gaps: [syncedGap], filled_asset_ids: [], accrual_asset_ids: [] })
    vi.mocked(assets.marketSearch).mockResolvedValue([])
    renderWithProviders(<HoldingPriceHistory assetId="petro" canWrite locale="en-US" dateLocale="en-US" />)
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
    serve({ gaps, filled_asset_ids: [], accrual_asset_ids: [] })
    const searches = new Map<string, { promise: Promise<Matches>; resolve: (value: Matches) => void }>()
    vi.mocked(assets.marketSearch).mockImplementation((query) => {
      const d = deferred<Matches>()
      searches.set(query, d)
      return d.promise
    })
    renderWithProviders(<PerformancePriceHistoryNotice periodStart="2025-12-09" assetIds={gaps.map((g) => g.asset_id)} canWrite locale="en-US" dateLocale="en-US" />)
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
    serve({ gaps: [synced(1)], filled_asset_ids: [], accrual_asset_ids: [] })
    const later = deferred<Matches>()
    vi.mocked(assets.marketSearch).mockImplementation((query) =>
      query === 'Q1'
        ? Promise.resolve([{ symbol: 'FIRST', name: 'First', exchange: 'X', quote_type: 'EQUITY' }])
        : later.promise,
    )
    vi.mocked(priceHistory.fill).mockResolvedValue({ status: 'filled', filled: 10 })
    renderWithProviders(<PerformancePriceHistoryNotice periodStart="2025-12-09" assetIds={['h1']} canWrite locale="en-US" dateLocale="en-US" />)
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
    serve({ gaps, filled_asset_ids: [], accrual_asset_ids: [] })
    const fills: { promise: Promise<Fill>; resolve: (value: Fill) => void }[] = []
    vi.mocked(priceHistory.fill).mockImplementation(() => {
      const d = deferred<Fill>()
      fills.push(d)
      return d.promise
    })
    renderWithProviders(<PerformancePriceHistoryNotice periodStart="2025-12-09" assetIds={gaps.map((g) => g.asset_id)} canWrite locale="en-US" dateLocale="en-US" />)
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
    serve({ gaps: [syncedGap], filled_asset_ids: [], accrual_asset_ids: [] })
    vi.mocked(assets.marketSearch).mockImplementation(async (q: string) =>
      q === 'PETR4' ? [{ symbol: 'PETR4.SA', name: 'Petrobras PN', exchange: 'São Paulo', quote_type: 'EQUITY' }] : [],
    )
    renderWithProviders(<HoldingPriceHistory assetId="petro" canWrite locale="en-US" dateLocale="en-US" />)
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
    serve({ gaps: [marketGap], filled_asset_ids: [], accrual_asset_ids: [] })
    vi.mocked(priceHistory.fill).mockResolvedValue({ status: 'no_gap', filled: 0 })
    renderWithProviders(<HoldingPriceHistory assetId="apple" canWrite locale="en-US" dateLocale="en-US" />)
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
    serve({ gaps: [marketGap], filled_asset_ids: [], accrual_asset_ids: [] })
    vi.mocked(priceHistory.fill).mockRejectedValue({ isAxiosError: true, response: { status: 429 } })
    renderWithProviders(<HoldingPriceHistory assetId="apple" canWrite locale="en-US" dateLocale="en-US" />)
    fireEvent.click(await screen.findByRole('button', { name: 'Fill in from market history' }))
    const dialog = await screen.findByRole('dialog')
    fireEvent.click(within(dialog).getByRole('button', { name: 'Fill in from market history' }))
    expect(await within(dialog).findByRole('status')).toHaveTextContent('Try again in a minute.')
    expect(within(dialog).getByRole('button', { name: 'Fill in from market history' })).toBeEnabled()
  })
})

describe('Fixed income filled from its rate', () => {
  beforeEach(() => vi.clearAllMocks())

  const cdb: HoldingGap = {
    asset_id: 'cdb',
    name: 'CDB - BANCO C6',
    currency: 'BRL',
    start: '2026-08-25',
    end: '2026-09-24',
    query: 'CDB - BANCO C6',
    symbol: null,
    has_filled_values: false,
    kind: 'accrual',
    model: { kind: 'fixed', annual_rate: 15.05, index: null, index_percent: 100 },
  }
  const cdi: HoldingGap = {
    ...cdb,
    asset_id: 'cdi',
    name: 'CDB - BANCO BTG',
    model: { kind: 'indexed', annual_rate: 0, index: 'CDI', index_percent: 102 },
  }

  async function openFor(gap: HoldingGap, locale = 'en-US') {
    serve({ gaps: [gap], filled_asset_ids: [], accrual_asset_ids: [] })
    renderWithProviders(<HoldingPriceHistory assetId={gap.asset_id} canWrite locale={locale} dateLocale="en-US" />)
    expect(await screen.findByText(/They can be filled in by growing the purchase at its rate/)).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Fill in from its rate' }))
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByRole('heading', { name: 'Fill in from the rate' })).toBeInTheDocument()
    return dialog
  }

  it('fills with the rate its connection states', async () => {
    vi.mocked(priceHistory.fill).mockResolvedValue({ status: 'filled', filled: 21 })
    const dialog = await openFor(cdb)
    expect(within(dialog).getByLabelText('% a year')).toHaveValue('15.05')
    expect(within(dialog).getByText(/As the bank states it/)).toBeInTheDocument()
    expect(assets.marketSearch).not.toHaveBeenCalled()

    fireEvent.click(within(dialog).getByRole('button', { name: 'Fill in from its rate' }))
    await waitFor(() =>
      expect(priceHistory.fill).toHaveBeenCalledWith('cdb', { kind: 'fixed', annual_rate: '15.05', index: null, index_percent: '100' }),
    )
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
  })

  it('sends a percentage of an index and the rate on top', async () => {
    vi.mocked(priceHistory.fill).mockResolvedValue({ status: 'filled', filled: 21 })
    const dialog = await openFor(cdi)
    expect(within(dialog).getByLabelText('% of CDI')).toHaveValue('102')
    fireEvent.change(within(dialog).getByLabelText('Plus % a year'), { target: { value: '' } })
    fireEvent.click(within(dialog).getByRole('button', { name: 'Fill in from its rate' }))
    await waitFor(() =>
      expect(priceHistory.fill).toHaveBeenCalledWith('cdi', { kind: 'indexed', annual_rate: '0', index: 'CDI', index_percent: '102' }),
    )
  })

  it('reads a rate typed with the decimal comma of the number format', async () => {
    vi.mocked(priceHistory.fill).mockResolvedValue({ status: 'filled', filled: 21 })
    const dialog = await openFor(cdb, 'pt-BR')
    const rate = within(dialog).getByLabelText('% a year')
    expect(rate).toHaveValue('15,05')
    fireEvent.change(rate, { target: { value: '14,8' } })
    // No longer what the bank states.
    expect(within(dialog).queryByText(/As the bank states it/)).not.toBeInTheDocument()
    fireEvent.click(within(dialog).getByRole('button', { name: 'Fill in from its rate' }))
    await waitFor(() =>
      expect(priceHistory.fill).toHaveBeenCalledWith('cdb', { kind: 'fixed', annual_rate: '14.8', index: null, index_percent: '100' }),
    )
  })

  it('says what the rate gives against what the bank reported', async () => {
    vi.mocked(priceHistory.fill).mockResolvedValue({
      status: 'mismatch', filled: 0, on: '2026-09-25', expected: 2061.32, reported: 2024.62,
    })
    const dialog = await openFor(cdb)
    fireEvent.click(within(dialog).getByRole('button', { name: 'Fill in from its rate' }))
    const status = await within(dialog).findByRole('status')
    expect(status).toHaveTextContent('Sep 25, 2026')
    expect(status).toHaveTextContent(/R\$\s?2,061\.32/)
    expect(status).toHaveTextContent(/R\$\s?2,024\.62/)
    expect(screen.getByRole('dialog')).toBeInTheDocument()
  })

  it('asks for a rate the connection did not state', async () => {
    const dialog = await openFor({ ...cdb, model: null })
    expect(within(dialog).getByLabelText('% a year')).toHaveValue('')
    expect(within(dialog).queryByText(/As the bank states it/)).not.toBeInTheDocument()
    fireEvent.click(within(dialog).getByRole('button', { name: 'Fill in from its rate' }))
    expect(await within(dialog).findByRole('status')).toHaveTextContent('Enter the rate first.')
    expect(priceHistory.fill).not.toHaveBeenCalled()
  })

  it.each(['5000', '15,05,1', 'abc'])('says a rate it cannot use (%s) is one, not that it is missing', async (typed) => {
    const dialog = await openFor(cdb)
    fireEvent.change(within(dialog).getByLabelText('% a year'), { target: { value: typed } })
    fireEvent.click(within(dialog).getByRole('button', { name: 'Fill in from its rate' }))
    expect(await within(dialog).findByRole('status')).toHaveTextContent("This rate can't be used")
    expect(priceHistory.fill).not.toHaveBeenCalled()
  })

  it('reads a rate’s one separator as its decimal point in every number format', async () => {
    vi.mocked(priceHistory.fill).mockResolvedValue({ status: 'filled', filled: 21 })
    const dialog = await openFor(cdi, 'pt-BR')
    // "100.5" in pt-BR would be a thousand and five as an amount; as a rate it is 100.5%.
    fireEvent.change(within(dialog).getByLabelText('% of CDI'), { target: { value: '100.5' } })
    fireEvent.click(within(dialog).getByRole('button', { name: 'Fill in from its rate' }))
    await waitFor(() =>
      expect(priceHistory.fill).toHaveBeenCalledWith('cdi', { kind: 'indexed', annual_rate: '0', index: 'CDI', index_percent: '100.5' }),
    )
  })

  it('starts the rate over when moving between a fixed rate and an index', async () => {
    serve({ gaps: [cdb], filled_asset_ids: [], accrual_asset_ids: [] })
    const { user } = renderWithProviders(<HoldingPriceHistory assetId="cdb" canWrite locale="en-US" dateLocale="en-US" />)
    await user.click(await screen.findByRole('button', { name: 'Fill in from its rate' }))
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByRole('group', { name: 'CDB - BANCO C6' })).toBeInTheDocument()
    await user.click(within(dialog).getByRole('combobox', { name: 'Grows at' }))
    await user.click(await screen.findByRole('option', { name: 'CDI' }))
    // 15.05% a year on top of the CDI is not what a prefixed 15.05% meant.
    expect(within(dialog).getByLabelText('Plus % a year')).toHaveValue('')
    fireEvent.change(within(dialog).getByLabelText('Plus % a year'), { target: { value: '1' } })
    await user.click(within(dialog).getByRole('combobox', { name: 'Grows at' }))
    await user.click(await screen.findByRole('option', { name: 'IPCA' }))
    expect(within(dialog).getByLabelText('Plus % a year')).toHaveValue('1')
  })

  it('names a trade’s unit price and the rate’s, to the fraction of a cent', async () => {
    vi.mocked(priceHistory.fill).mockResolvedValue({
      status: 'mismatch', filled: 0, on: '2026-09-10', basis: 'trade', expected: 0.010237, reported: 0.0105,
    })
    const dialog = await openFor(cdi)
    fireEvent.click(within(dialog).getByRole('button', { name: 'Fill in from its rate' }))
    const status = await within(dialog).findByRole('status')
    expect(status).toHaveTextContent('a trade that day was made at')
    expect(status).toHaveTextContent(/0\.010237/)
    expect(status).toHaveTextContent(/0\.0105/)
  })

  it('says a request that failed failed, not the market data', async () => {
    vi.mocked(priceHistory.fill).mockRejectedValue(new Error('network'))
    const dialog = await openFor(cdb)
    fireEvent.click(within(dialog).getByRole('button', { name: 'Fill in from its rate' }))
    expect(await within(dialog).findByRole('status')).toHaveTextContent("Couldn't fill it in.")
  })

  it('says when the server reads no index', async () => {
    vi.mocked(priceHistory.fill).mockResolvedValue({ status: 'indexes_disabled', filled: 0 })
    const dialog = await openFor(cdi)
    fireEvent.click(within(dialog).getByRole('button', { name: 'Fill in from its rate' }))
    expect(await within(dialog).findByRole('status')).toHaveTextContent('only a fixed rate can be used')
  })

  it('names values filled in from the rate and removes them', async () => {
    serve({ gaps: [], filled_asset_ids: ['cdb'], accrual_asset_ids: ['cdb'] })
    vi.mocked(priceHistory.remove).mockResolvedValue({ removed: 21 })
    renderWithProviders(<HoldingPriceHistory assetId="cdb" canWrite locale="en-US" dateLocale="en-US" />)
    expect(await screen.findByText('Some values were filled in from its rate.')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Remove filled-in values' }))
    const confirm = await screen.findByRole('dialog')
    expect(within(confirm).getByText(/goes back to the purchase price/)).toBeInTheDocument()
  })

  it('still fills from the rate after the market source asks to wait', async () => {
    serve({ gaps: [marketGap, cdb], filled_asset_ids: [], accrual_asset_ids: [] })
    vi.mocked(priceHistory.fill).mockImplementation(async (assetId) => {
      if (assetId === 'apple') throw { isAxiosError: true, response: { status: 429 } }
      return { status: 'filled', filled: 21 }
    })
    renderWithProviders(
      <PerformancePriceHistoryNotice periodStart="2025-12-09" assetIds={['apple', 'cdb']} canWrite locale="en-US" dateLocale="en-US" />,
    )
    fireEvent.click(await screen.findByRole('button', { name: 'Fill them in' }))
    const dialog = await screen.findByRole('dialog')
    fireEvent.click(within(dialog).getByRole('button', { name: 'Fill them in' }))
    await waitFor(() => expect(priceHistory.fill).toHaveBeenCalledTimes(2))
    expect(priceHistory.fill).toHaveBeenLastCalledWith('cdb', expect.objectContaining({ kind: 'fixed' }))
  })

  it('fills market holdings and fixed income together from the Performance tab', async () => {
    serve({ gaps: [marketGap, cdb], filled_asset_ids: [], accrual_asset_ids: [] })
    vi.mocked(priceHistory.fill).mockResolvedValue({ status: 'filled', filled: 10 })
    renderWithProviders(
      <PerformancePriceHistoryNotice periodStart="2025-12-09" assetIds={['apple', 'cdb']} canWrite locale="en-US" dateLocale="en-US" />,
    )
    fireEvent.click(await screen.findByRole('button', { name: 'Fill them in' }))
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByRole('heading', { name: 'Fill in the days before holdings were added' })).toBeInTheDocument()
    expect(within(dialog).getAllByTestId('price-history-row')).toHaveLength(2)
    fireEvent.click(within(dialog).getByRole('button', { name: 'Fill them in' }))
    await waitFor(() => expect(priceHistory.fill).toHaveBeenCalledTimes(2))
    expect(priceHistory.fill).toHaveBeenCalledWith('apple', 'AAPL')
    expect(priceHistory.fill).toHaveBeenCalledWith('cdb', { kind: 'fixed', annual_rate: '15.05', index: null, index_percent: '100' })
    expect(assets.marketSearch).not.toHaveBeenCalled()
  })
})
