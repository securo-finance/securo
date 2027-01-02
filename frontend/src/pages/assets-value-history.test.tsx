/**
 * The value history of a holding with trades.
 *
 * A holding whose cost comes from its trades opens with its first day's
 * buys, not with the cost of every buy dated at the first one. A value that
 * includes a later trade is marked as a purchase or a sale, and its change
 * leaves out the money the trade moved, so a buy does not read as a gain.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, within } from '@testing-library/react'

import AssetsPage from '@/pages/assets'
import { renderWithProviders, t } from '@/test/utils'
import type { Asset, AssetTransaction } from '@/types'

const api = vi.hoisted(() => ({
  assets: {
    list: vi.fn(),
    archivedCount: vi.fn(),
    portfolioTrend: vi.fn(),
    allTransactions: vi.fn(),
    transactions: vi.fn(),
    addTransaction: vi.fn(),
    updateTransaction: vi.fn(),
    deleteTransaction: vi.fn(),
    values: vi.fn(),
    valueTrend: vi.fn(),
    incomes: vi.fn(),
  },
  assetGroups: { list: vi.fn() },
  accounts: { list: vi.fn() },
  currencies: { list: vi.fn() },
  fxRates: { status: vi.fn() },
  priceHistory: { gaps: vi.fn(), fill: vi.fn(), remove: vi.fn() },
}))

vi.mock('@/lib/api', () => ({
  assets: api.assets,
  assetGroups: api.assetGroups,
  accounts: api.accounts,
  currencies: api.currencies,
  fxRates: api.fxRates,
  priceHistory: api.priceHistory,
}))

const display = vi.hoisted(() => ({ locale: 'en-US' }))

vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => display.locale,
  useDisplayLocaleSettled: () => true,
  useDateLocale: () => display.locale,
}))

vi.mock('@/hooks/use-privacy-mode', () => ({
  usePrivacyMode: () => ({ mask: (value: string) => value }),
}))
vi.mock('@/hooks/use-timezone', () => ({ useEffectiveTimezone: () => 'UTC' }))

vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { preferences: { currency_display: 'USD' } } }),
}))

vi.mock('@/contexts/workspace-context', () => ({
  useWorkspace: () => ({ canWrite: true }),
}))

vi.mock('@/contexts/collection-filter-context', () => ({
  useCollectionFilter: () => ({ activeWalletIds: null }),
}))

function makeHolding(overrides: Partial<Asset> = {}): Asset {
  return {
    id: 'asset-1',
    user_id: 'user-1',
    name: 'Apple Inc.',
    type: 'stock',
    currency: 'USD',
    units: 1.628024,
    valuation_method: 'market_price',
    purchase_date: '2025-01-15',
    purchase_price: 300,
    sell_date: null,
    is_sold: false,
    sell_price: null,
    growth_type: null,
    growth_rate: null,
    growth_frequency: null,
    growth_start_date: null,
    is_archived: false,
    position: 0,
    current_value: 489,
    current_value_primary: 489,
    gain_loss: 0,
    gain_loss_primary: 0,
    value_count: 1,
    source: 'manual',
    connection_id: null,
    isin: null,
    maturity_date: null,
    group_id: null,
    ticker: 'AAPL',
    ticker_exchange: null,
    last_price: 300,
    last_price_at: null,
    logo_url: null,
    provider_value_date: null,
    average_price: 300,
    total_invested: 489,
    realized_gain: 0,
    transaction_count: 2,
    ...overrides,
  }
}

function makeTransaction(overrides: Partial<AssetTransaction> = {}): AssetTransaction {
  return {
    id: 'tx-1',
    asset_id: 'asset-1',
    kind: 'buy',
    quantity: 10,
    price: 20,
    fee: 0,
    date: '2026-01-15',
    source: 'manual',
    notes: null,
    old_units: null,
    new_units: null,
    asset_name: 'Apple Inc.',
    ticker: 'AAPL',
    currency: 'USD',
    logo_url: null,
    ...overrides,
  }
}


const synced = makeHolding({
  name: 'Example Corp',
  valuation_method: 'manual',
  source: 'pluggy',
  units: 3,
  purchase_date: '2026-03-02',
  purchase_price: 31,
  current_value: 33,
  current_value_primary: 33,
  transaction_count: 2,
})

// Newest first, as the API returns them.
const values = [
  { id: 'v3', asset_id: 'asset-1', date: '2026-03-21', amount: 33, source: 'sync' },
  { id: 'v2', asset_id: 'asset-1', date: '2026-03-20', amount: 34.5, source: 'sync' },
  { id: 'v1', asset_id: 'asset-1', date: '2026-03-10', amount: 22, source: 'sync' },
]

async function openHistory(holding: Asset, trades: AssetTransaction[]) {
  api.assets.list.mockResolvedValue([holding])
  api.assets.transactions.mockResolvedValue(trades)
  const { user } = renderWithProviders(<AssetsPage />, { route: '/assets' })
  await user.click(await screen.findByText(holding.name))
  return screen.findByText(t('assets.valueHistory'))
}

function historyRow(amount: string): HTMLElement {
  const history = screen.getByText(t('assets.valueHistory')).parentElement!
  return within(history).getByText(amount).closest('[data-testid="asset-value-row"]') as HTMLElement
}

describe('Value history of a holding with trades', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    display.locale = 'en-US'
    // An expanded holding lists its payouts; none here.
    api.assets.incomes.mockResolvedValue({ asset_id: 'a', currency: 'USD', received_gross: null, received_net: null, items: [] })
    api.assets.archivedCount.mockResolvedValue({ count: 0 })
    api.assets.portfolioTrend.mockResolvedValue({ assets: [], trend: [], total: 0 })
    api.assets.values.mockResolvedValue(values)
    api.assets.valueTrend.mockResolvedValue([])
    api.assetGroups.list.mockResolvedValue([])
    api.accounts.list.mockResolvedValue([])
    api.currencies.list.mockResolvedValue([])
    api.priceHistory.gaps.mockResolvedValue({ gaps: [], filled_asset_ids: [], accrual_asset_ids: [] })
  })

  const trades = [
    makeTransaction({ id: 'b1', date: '2026-03-02', quantity: 2, price: 10, source: 'pluggy' }),
    makeTransaction({ id: 'b2', date: '2026-03-15', quantity: 1, price: 11, source: 'pluggy' }),
  ]

  it('keeps the opened detail inside the visible part of a narrow card', async () => {
    await openHistory(synced, trades)
    // The columns need 720px and scroll sideways on a phone; the detail is
    // pinned to the card's visible width (100cqw of the scrolling card).
    const panel = screen.getByTestId('asset-detail-panel')
    // start-0, so a right-to-left card keeps it on its own visible side.
    expect(panel).toHaveClass('sticky', 'start-0', 'w-[100cqw]')
    expect(panel).not.toHaveClass('left-0')
    expect(panel).toContainElement(screen.getByText(t('assets.valueHistory')))
    expect(panel.closest('.overflow-x-auto')).toHaveClass('@container')
  })

  it('stacks the history rows and the add value form on a phone, one line from sm up', async () => {
    await openHistory(makeHolding({ ...synced, source: 'manual', transaction_count: 0 }), [])
    const history = screen.getByText(t('assets.valueHistory')).parentElement!
    await within(history).findByText('$34.50')

    const row = historyRow('$34.50')
    expect(row).toHaveClass('flex-col', 'sm:flex-row', 'sm:items-center', 'sm:justify-between')
    // Amounts and change wrap instead of running under the badges.
    expect(row.firstElementChild).toHaveClass('flex-wrap', 'sm:flex-nowrap')

    const form = screen.getByTestId('asset-add-value-form')
    expect(form).toHaveClass('flex-col', 'sm:flex-row', 'sm:items-end')
    // Each field takes the card's width on a phone; the amount field grows
    // and the date keeps its width only from sm up.
    const amountField = within(form).getByPlaceholderText('0.00').parentElement!
    expect(amountField).toHaveClass('sm:flex-1')
    expect(amountField).not.toHaveClass('flex-1')
    expect(within(form).getByText(t('assets.date')).parentElement).toHaveClass('sm:w-36')
    expect(within(form).getByText(t('assets.date')).parentElement).not.toHaveClass('w-36')
  })

  it("opens with the first day's buys, not the cost of every buy", async () => {
    await openHistory(synced, trades)
    await screen.findByText('$22.00')

    const history = screen.getByText(t('assets.valueHistory')).parentElement!
    expect(within(history).queryByText('$31.00')).not.toBeInTheDocument()
    const opening = historyRow('$20.00')
    expect(opening).toHaveTextContent(t('assets.sourcePurchase'))
    expect(opening).toHaveTextContent('3/2/2026')
    // The first value moves from what the first buys cost.
    expect(historyRow('$22.00')).toHaveTextContent('+$2.00 (+10.00%)')
    expect(historyRow('$22.00')).not.toHaveTextContent(t('assets.sourcePurchase'))
  })

  it("writes each day's change in percent with the account's number format", async () => {
    // It was built with toFixed, so pt-BR read "+10.00%" next to "US$ 2,00".
    display.locale = 'pt-BR'
    await openHistory(synced, trades)
    const history = screen.getByText(t('assets.valueHistory')).parentElement!
    const amount = await within(history).findByText(/22,00/)
    const row = amount.closest('[data-testid="asset-value-row"]') as HTMLElement
    expect(row).toHaveTextContent('(+10,00%)')
    expect(row).not.toHaveTextContent('10.00%')
  })

  it('signs a day without change like the amount beside it', async () => {
    // The percent dropped its "+" at zero while the amount kept it.
    api.assets.values.mockResolvedValue([
      { id: 'v2', asset_id: 'asset-1', date: '2026-03-21', amount: 22, source: 'manual' },
      { id: 'v1', asset_id: 'asset-1', date: '2026-03-10', amount: 22, source: 'manual' },
    ])
    await openHistory(makeHolding({ ...synced, source: 'manual', transaction_count: 0 }), [])
    const history = screen.getByText(t('assets.valueHistory')).parentElement!
    await within(history).findAllByText('$22.00')

    const [newest] = within(history).getAllByTestId('asset-value-row')
    expect(newest).toHaveTextContent('+$0.00 (+0.00%)')
  })

  it('reads a flat day on a negative value as no change, not as minus zero', async () => {
    // 0 / -10 is -0, which Intl writes "-0.00%": the row read "+-0.00%".
    api.assets.values.mockResolvedValue([
      { id: 'v2', asset_id: 'asset-1', date: '2026-03-21', amount: -10, source: 'manual' },
      { id: 'v1', asset_id: 'asset-1', date: '2026-03-10', amount: -10, source: 'manual' },
    ])
    await openHistory(makeHolding({ ...synced, source: 'manual', transaction_count: 0 }), [])
    const history = screen.getByText(t('assets.valueHistory')).parentElement!
    await within(history).findAllByText('-$10.00')

    const [newest] = within(history).getAllByTestId('asset-value-row')
    expect(newest).toHaveTextContent('(+0.00%)')
    expect(newest).not.toHaveTextContent('-0.00%')
  })

  it("leaves a buy's money out of the day's change and says what was bought", async () => {
    await openHistory(synced, trades)
    await screen.findByText('$34.50')

    const row = historyRow('$34.50')
    // 34.50 - 22.00 - 11.00 bought: 1.50 on the 22.00 held before.
    expect(row).toHaveTextContent('+$1.50 (+6.82%)')
    expect(row).toHaveTextContent(t('assets.valueHistoryBought', { amount: '$11.00' }))
    expect(row).toHaveTextContent(t('assets.sourcePurchase'))
    expect(historyRow('$33.00')).toHaveTextContent('-$1.50 (-4.35%)')
    expect(historyRow('$33.00')).not.toHaveTextContent(t('assets.sourcePurchase'))
  })

  it("adds a sale's money back to the day's change", async () => {
    api.assets.values.mockResolvedValue([
      { id: 'v2', asset_id: 'asset-1', date: '2026-03-20', amount: 12, source: 'sync' },
      { id: 'v1', asset_id: 'asset-1', date: '2026-03-10', amount: 22, source: 'sync' },
    ])
    await openHistory(synced, [
      trades[0],
      makeTransaction({ id: 's1', kind: 'sell', date: '2026-03-15', quantity: 1, price: 11, fee: 0.5, source: 'pluggy' }),
    ])
    await screen.findByText('$12.00')

    // 12.00 - 22.00 + 10.50 received for the sale.
    const row = historyRow('$12.00')
    expect(row).toHaveTextContent('+$0.50 (+2.27%)')
    expect(row).toHaveTextContent(t('assets.valueHistorySold', { amount: '$10.50' }))
    expect(row).toHaveTextContent(t('assets.sourceSale'))
  })

  it('shows no history until the trades arrive', async () => {
    let deliver: (value: AssetTransaction[]) => void = () => {}
    api.assets.list.mockResolvedValue([synced])
    api.assets.transactions.mockReturnValue(new Promise<AssetTransaction[]>((resolve) => { deliver = resolve }))
    const { user } = renderWithProviders(<AssetsPage />, { route: '/assets' })
    await user.click(await screen.findByText(synced.name))
    await screen.findByText(t('assets.valueHistory'))
    await vi.waitFor(() => expect(api.assets.values).toHaveBeenCalled())

    // Without the trades, the buy would read as a gain on 20 Mar.
    const history = screen.getByText(t('assets.valueHistory')).parentElement!
    expect(within(history).queryByText('$34.50')).not.toBeInTheDocument()

    deliver(trades)
    expect(await within(history).findByText('$34.50')).toBeInTheDocument()
    expect(historyRow('$34.50')).toHaveTextContent('+$1.50 (+6.82%)')
  })

  it("says the trades could not load instead of showing the history without them", async () => {
    api.assets.list.mockResolvedValue([synced])
    api.assets.transactions.mockRejectedValueOnce(new Error('network'))
    const { user } = renderWithProviders(<AssetsPage />, { route: '/assets' })
    await user.click(await screen.findByText(synced.name))
    await screen.findByText(t('assets.valueHistory'))

    const history = screen.getByText(t('assets.valueHistory')).parentElement!
    expect(await within(history).findByText(t('assets.valueHistoryTradesFailed'))).toBeInTheDocument()
    expect(within(history).queryByText('$34.50')).not.toBeInTheDocument()

    api.assets.transactions.mockResolvedValue(trades)
    await user.click(within(history).getByRole('button', { name: t('common.retry') }))
    expect(await within(history).findByText('$34.50')).toBeInTheDocument()
    expect(historyRow('$34.50')).toHaveTextContent('+$1.50 (+6.82%)')
  })

  it("says a market-priced holding's trades could not load where its chart goes", async () => {
    const priced = makeHolding({ name: 'Example Market Corp' })
    api.assets.list.mockResolvedValue([priced])
    api.assets.transactions.mockRejectedValue(new Error('network'))
    const { user } = renderWithProviders(<AssetsPage />, { route: '/assets' })
    await user.click(await screen.findByText(priced.name))

    expect(await screen.findByText(t('assets.valueHistoryTradesFailed'))).toBeInTheDocument()

    api.assets.transactions.mockResolvedValue([makeTransaction()])
    await user.click(screen.getByRole('button', { name: t('common.retry') }))
    await vi.waitFor(() =>
      expect(screen.queryByText(t('assets.valueHistoryTradesFailed'))).not.toBeInTheDocument(),
    )
  })

  it('marks the oldest value as the purchase when it is on the first buy\'s day', async () => {
    // A value filled in from market history on the day of the first buy, and one from a rate.
    api.assets.values.mockResolvedValue([
      { id: 'v2', asset_id: 'asset-1', date: '2026-03-03', amount: 23, source: 'accrual' },
      { id: 'v1', asset_id: 'asset-1', date: '2026-03-02', amount: 21, source: 'history' },
    ])
    await openHistory(synced, trades)
    const oldest = historyRow('$21.00')
    expect(within(oldest).getByText(t('assets.sourcePurchase'))).toBeInTheDocument()
    expect(oldest).toHaveTextContent(t('assets.valueHistoryBought', { amount: '$20.00' }))
    expect(within(oldest).getByText(t('assets.sourceHistory'))).toBeInTheDocument()
    expect(within(historyRow('$23.00')).getByText(t('assets.sourceAccrual'))).toBeInTheDocument()
    expect(within(historyRow('$23.00')).queryByText(t('assets.sourcePurchase'))).not.toBeInTheDocument()
  })

  it('keeps a fill dialog open while the chart arrives under it', async () => {
    // A market-priced holding's detail is its chart; the notice under it is
    // the same component before and after the chart loads, so an open
    // dialog is not reset when it does.
    const priced = makeHolding({ name: 'Example Market Corp' })
    api.assets.list.mockResolvedValue([priced])
    api.assets.transactions.mockResolvedValue([makeTransaction({ date: '2026-01-15' })])
    api.priceHistory.gaps.mockResolvedValue({
      gaps: [{
        asset_id: priced.id, name: priced.name, currency: 'USD', start: '2026-01-15', end: '2026-05-31',
        query: 'AAPL', symbol: 'AAPL', has_filled_values: false, accrual: null,
      }],
      filled_asset_ids: [],
      accrual_asset_ids: [],
    })
    let deliver: (value: { date: string; amount: number }[]) => void = () => {}
    api.assets.valueTrend.mockReturnValue(new Promise((resolve) => { deliver = resolve }))
    const { user } = renderWithProviders(<AssetsPage />, { route: '/assets' })
    await user.click(await screen.findByText(priced.name))

    const notice = await screen.findByTestId('holding-price-history')
    await user.click(within(notice).getByRole('button', { name: t('assets.priceHistoryFill') }))
    const dialog = await screen.findByRole('dialog')

    deliver([{ date: '2026-06-01', amount: 200 }, { date: '2026-06-02', amount: 210 }])
    expect(await screen.findByText(t('assets.valueTrend'))).toBeInTheDocument()
    expect(dialog).toBeInTheDocument()
    expect(screen.getByRole('dialog')).toBe(dialog)
  })

  it('keeps the Purchase row of a holding without trades', async () => {
    await openHistory(makeHolding({ ...synced, source: 'manual', transaction_count: 0 }), [])

    const history = screen.getByText(t('assets.valueHistory')).parentElement!
    expect(await within(history).findByText(t('assets.sourcePurchase'))).toBeInTheDocument()
  })
})
