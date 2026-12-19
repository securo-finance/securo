import { beforeEach, describe, expect, it, vi } from 'vitest'
import { act, screen, waitFor, within } from '@testing-library/react'

import AssetsPage from '@/pages/assets'
import { renderWithProviders, t } from '@/test/utils'

const api = vi.hoisted(() => ({
  assets: {
    list: vi.fn(),
    archivedCount: vi.fn(),
    portfolioTrend: vi.fn(),
    marketSearch: vi.fn(),
    marketQuote: vi.fn(),
  },
  assetGroups: { list: vi.fn() },
  currencies: { list: vi.fn() },
  fxRates: { status: vi.fn() },
}))

const toast = vi.hoisted(() => ({ success: vi.fn(), info: vi.fn(), error: vi.fn() }))

vi.mock('@/lib/api', () => api)
vi.mock('sonner', () => ({ toast }))
vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => 'en-US',
  useDisplayLocaleSettled: () => true,
  useDateLocale: () => 'en-US',
}))
vi.mock('@/hooks/use-privacy-mode', () => ({
  usePrivacyMode: () => ({ mask: (value: string) => value, privacyMode: false }),
}))
vi.mock('@/hooks/use-timezone', () => ({ useEffectiveTimezone: () => 'UTC' }))
vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { is_superuser: false, preferences: { currency_display: 'BRL' } } }),
}))
vi.mock('@/contexts/workspace-context', () => ({
  useWorkspace: () => ({ canWrite: true }),
}))
vi.mock('@/contexts/collection-filter-context', () => ({
  useCollectionFilter: () => ({ activeWalletIds: null }),
}))
vi.mock('@/lib/page-chat-context', () => ({
  useRegisterPageChatContext: () => {},
}))

beforeEach(() => {
  vi.clearAllMocks()
  localStorage.clear()
  api.assets.list.mockResolvedValue([])
  api.assets.archivedCount.mockResolvedValue({ count: 0, by_wallet: {}, ungrouped: 0 })
  api.assets.portfolioTrend.mockResolvedValue({ assets: [], trend: [], total: 0 })
  api.assets.marketSearch.mockResolvedValue([])
  api.assetGroups.list.mockResolvedValue([])
  api.currencies.list.mockResolvedValue([])
  api.fxRates.status.mockResolvedValue({ configured: false })
})

describe('Ticker search on the Assets page', () => {
  it('asks the API to prefer the pair in the user currency (issue #621)', async () => {
    const { user } = renderWithProviders(<AssetsPage />)

    await user.click(await screen.findByRole('button', { name: t('assets.addAsset') }))
    await user.click(await screen.findByRole('button', { name: t('assets.marketPrice') }))
    await user.type(screen.getByPlaceholderText(t('assets.tickerPlaceholder')), 'cronos')

    // The display currency travels with the debounced search so the backend
    // can rank the coin's pair in BRL first.
    await waitFor(() =>
      expect(api.assets.marketSearch).toHaveBeenCalledWith('cronos', 10, 'BRL'),
    )
  })

  it('ignores a response for a query that was already replaced (issue #621)', async () => {
    const { user } = renderWithProviders(<AssetsPage />)

    await user.click(await screen.findByRole('button', { name: t('assets.addAsset') }))
    await user.click(await screen.findByRole('button', { name: t('assets.marketPrice') }))

    let resolveOld: (rows: unknown[]) => void = () => {}
    let resolveNew: (rows: unknown[]) => void = () => {}
    api.assets.marketSearch
      .mockReturnValueOnce(new Promise(resolve => { resolveOld = resolve }))
      .mockReturnValueOnce(new Promise(resolve => { resolveNew = resolve }))

    const input = screen.getByPlaceholderText(t('assets.tickerPlaceholder'))
    await user.type(input, 'cro')
    await waitFor(() => expect(api.assets.marketSearch).toHaveBeenCalledTimes(1), {
      timeout: 2000,
    })
    await user.type(input, 'nos')
    await waitFor(() => expect(api.assets.marketSearch).toHaveBeenCalledTimes(2), {
      timeout: 2000,
    })

    // The newer query answers first; the older one must not overwrite it when
    // it lands afterwards.
    await act(async () => {
      resolveNew([
        { symbol: 'CRO-BRL', name: 'Cronos', exchange: 'CCC', quote_type: 'CRYPTOCURRENCY' },
      ])
    })
    await screen.findByText('CRO-BRL')

    await act(async () => {
      resolveOld([
        { symbol: 'STALE-USD', name: 'Stale Cronos', exchange: 'CCC', quote_type: 'CRYPTOCURRENCY' },
      ])
    })
    expect(screen.queryByText('STALE-USD')).not.toBeInTheDocument()
    expect(screen.getByText('CRO-BRL')).toBeInTheDocument()
  })

  it('clears the spinner when the input is emptied mid-search (issue #621)', async () => {
    const { user } = renderWithProviders(<AssetsPage />)

    await user.click(await screen.findByRole('button', { name: t('assets.addAsset') }))
    await user.click(await screen.findByRole('button', { name: t('assets.marketPrice') }))

    let resolveSearch: (rows: unknown[]) => void = () => {}
    api.assets.marketSearch.mockReturnValueOnce(
      new Promise(resolve => {
        resolveSearch = resolve
      }),
    )

    const input = screen.getByPlaceholderText(t('assets.tickerPlaceholder'))
    const tickerBox = input.parentElement as HTMLElement
    await user.type(input, 'cro')

    // The label shows while the debounced request is on the wire.
    await waitFor(() => expect(within(tickerBox).getByText(t('common.loading'))).toBeInTheDocument())
    await waitFor(() => expect(api.assets.marketSearch).toHaveBeenCalledTimes(1), {
      timeout: 2000,
    })

    // Emptying the query abandons the request; the abandoned `finally` never
    // runs, so the effect's own branches have to drop the label.
    await user.clear(input)
    await waitFor(() =>
      expect(within(tickerBox).queryByText(t('common.loading'))).not.toBeInTheDocument(),
    )

    // The late response of the abandoned query must not revive it either.
    await act(async () => {
      resolveSearch([
        { symbol: 'CRO-BRL', name: 'Cronos', exchange: 'CCC', quote_type: 'CRYPTOCURRENCY' },
      ])
    })
    expect(within(tickerBox).queryByText(t('common.loading'))).not.toBeInTheDocument()
    expect(screen.queryByText('CRO-BRL')).not.toBeInTheDocument()
  })

  it('drops a quote that lands after the dialog was reopened (issue #2606)', async () => {
    const { user } = renderWithProviders(<AssetsPage />)

    await user.click(await screen.findByRole('button', { name: t('assets.addAsset') }))
    await user.click(await screen.findByRole('button', { name: t('assets.marketPrice') }))

    api.assets.marketSearch.mockResolvedValue([
      { symbol: 'PETR4.SA', name: 'Petrobras', exchange: 'SAO', quote_type: 'EQUITY' },
    ])
    let resolveQuote: (quote: unknown) => void = () => {}
    api.assets.marketQuote.mockReturnValueOnce(
      new Promise(resolve => {
        resolveQuote = resolve
      }),
    )

    await user.type(screen.getByPlaceholderText(t('assets.tickerPlaceholder')), 'petr')
    await user.click(await screen.findByText('PETR4.SA', {}, { timeout: 2000 }))
    expect(api.assets.marketQuote).toHaveBeenCalledWith('PETR4.SA')

    // Close the dialog and open it again for another asset while the quote
    // is still on the wire.
    await user.click(screen.getByRole('button', { name: t('common.cancel') }))
    await user.click(await screen.findByRole('button', { name: t('assets.addAsset') }))

    // Resolve before touching the new dialog, so only the reset can drop it.
    await act(async () => {
      resolveQuote({
        symbol: 'PETR4.SA',
        name: 'Petrobras',
        price: 39.42,
        currency: 'BRL',
        quote_type: 'EQUITY',
      })
    })

    // The late answer for the first dialog leaves the new one alone.
    expect(screen.queryByDisplayValue('Petrobras')).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: t('assets.marketPrice') }))
    expect(screen.getByPlaceholderText(t('assets.tickerPlaceholder'))).toHaveValue('')
    expect(screen.getByLabelText(t('assets.unitPrice'))).toHaveValue('')
    expect(screen.queryByDisplayValue('Petrobras')).not.toBeInTheDocument()
  })

  it('keeps a pending quote when the selected method is clicked again', async () => {
    const { user } = renderWithProviders(<AssetsPage />)

    await user.click(await screen.findByRole('button', { name: t('assets.addAsset') }))
    await user.click(await screen.findByRole('button', { name: t('assets.marketPrice') }))

    api.assets.marketSearch.mockResolvedValue([
      { symbol: 'PETR4.SA', name: 'Petrobras', exchange: 'SAO', quote_type: 'EQUITY' },
    ])
    let resolveQuote: (quote: unknown) => void = () => {}
    api.assets.marketQuote.mockReturnValueOnce(
      new Promise(resolve => {
        resolveQuote = resolve
      }),
    )

    await user.type(screen.getByPlaceholderText(t('assets.tickerPlaceholder')), 'petr')
    await user.click(await screen.findByText('PETR4.SA', {}, { timeout: 2000 }))

    // Clicking the method already selected changes nothing.
    await user.click(screen.getByRole('button', { name: t('assets.marketPrice') }))

    await act(async () => {
      resolveQuote({
        symbol: 'PETR4.SA',
        name: 'Petrobras',
        price: 39.42,
        currency: 'BRL',
        quote_type: 'EQUITY',
      })
    })

    expect(screen.getByLabelText(t('assets.unitPrice'))).not.toHaveValue('')
    expect(screen.getByDisplayValue('Petrobras')).toBeInTheDocument()
  })

  it('drops a quote that lands after the valuation method changed', async () => {
    const { user } = renderWithProviders(<AssetsPage />)

    await user.click(await screen.findByRole('button', { name: t('assets.addAsset') }))
    await user.click(await screen.findByRole('button', { name: t('assets.marketPrice') }))

    api.assets.marketSearch.mockResolvedValue([
      { symbol: 'PETR4.SA', name: 'Petrobras', exchange: 'SAO', quote_type: 'EQUITY' },
    ])
    let resolveQuote: (quote: unknown) => void = () => {}
    api.assets.marketQuote.mockReturnValueOnce(
      new Promise(resolve => {
        resolveQuote = resolve
      }),
    )

    await user.type(screen.getByPlaceholderText(t('assets.tickerPlaceholder')), 'petr')
    await user.click(await screen.findByText('PETR4.SA', {}, { timeout: 2000 }))
    expect(api.assets.marketQuote).toHaveBeenCalledWith('PETR4.SA')

    // The person switches to a manual asset while the quote is on the wire.
    await user.click(screen.getByRole('button', { name: t('assets.manual') }))

    await act(async () => {
      resolveQuote({
        symbol: 'PETR4.SA',
        name: 'Petrobras',
        price: 39.42,
        currency: 'USD',
        quote_type: 'EQUITY',
      })
    })

    expect(screen.queryByDisplayValue('Petrobras')).not.toBeInTheDocument()
  })

  it('drops a quote that lands after the ticker text was edited', async () => {
    const { user } = renderWithProviders(<AssetsPage />)

    await user.click(await screen.findByRole('button', { name: t('assets.addAsset') }))
    await user.click(await screen.findByRole('button', { name: t('assets.marketPrice') }))

    api.assets.marketSearch.mockResolvedValue([
      { symbol: 'PETR4.SA', name: 'Petrobras', exchange: 'SAO', quote_type: 'EQUITY' },
    ])
    let resolveQuote: (quote: unknown) => void = () => {}
    api.assets.marketQuote.mockReturnValueOnce(
      new Promise(resolve => {
        resolveQuote = resolve
      }),
    )

    const ticker = screen.getByPlaceholderText(t('assets.tickerPlaceholder'))
    await user.type(ticker, 'petr')
    await user.click(await screen.findByText('PETR4.SA', {}, { timeout: 2000 }))
    expect(api.assets.marketQuote).toHaveBeenCalledWith('PETR4.SA')

    // The person changes the symbol while the quote is still on the wire.
    await user.clear(ticker)
    await user.type(ticker, 'VALE3.SA')

    await act(async () => {
      resolveQuote({
        symbol: 'PETR4.SA',
        name: 'Petrobras',
        price: 39.42,
        currency: 'BRL',
        quote_type: 'EQUITY',
      })
    })

    expect(ticker).toHaveValue('VALE3.SA')
    expect(screen.getByLabelText(t('assets.unitPrice'))).toHaveValue('')
    expect(screen.queryByDisplayValue('Petrobras')).not.toBeInTheDocument()
  })

  it('drops a quote that fails after the dialog was cancelled', async () => {
    const { user } = renderWithProviders(<AssetsPage />)

    await user.click(await screen.findByRole('button', { name: t('assets.addAsset') }))
    await user.click(await screen.findByRole('button', { name: t('assets.marketPrice') }))

    api.assets.marketSearch.mockResolvedValue([
      { symbol: 'PETR4.SA', name: 'Petrobras', exchange: 'SAO', quote_type: 'EQUITY' },
    ])
    let rejectQuote: (error: Error) => void = () => {}
    api.assets.marketQuote.mockReturnValueOnce(
      new Promise((_resolve, reject) => {
        rejectQuote = reject
      }),
    )

    await user.type(screen.getByPlaceholderText(t('assets.tickerPlaceholder')), 'petr')
    await user.click(await screen.findByText('PETR4.SA', {}, { timeout: 2000 }))
    await user.click(screen.getByRole('button', { name: t('common.cancel') }))

    // The dialog is gone: its quote failing later must not toast on the page.
    await act(async () => {
      rejectQuote(new Error('quote unavailable'))
    })
    expect(toast.error).not.toHaveBeenCalled()
  })
})
