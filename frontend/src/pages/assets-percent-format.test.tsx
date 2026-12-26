/**
 * The holdings list writes each holding's return and its share of the
 * portfolio with the account's number format and two decimals, the same text
 * the Performance tab's return on cost shows for that holding. It used to
 * build them with toFixed(1), so pt-BR read "+200.0%" next to "+200,00%".
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, screen, within } from '@testing-library/react'

import AssetsPage from '@/pages/assets'
import { formatPercent } from '@/lib/format'
import { renderWithProviders } from '@/test/utils'
import type { Asset, HoldingPerformance } from '@/types'

const api = vi.hoisted(() => ({
  assets: {
    list: vi.fn(),
    archivedCount: vi.fn(),
    portfolioTrend: vi.fn(),
    allTransactions: vi.fn(),
    performance: vi.fn(),
    transactions: vi.fn(),
    values: vi.fn(),
    valueTrend: vi.fn(),
  },
  assetGroups: { list: vi.fn() },
  accounts: { list: vi.fn() },
  currencies: { list: vi.fn() },
  fxRates: { status: vi.fn() },
}))

const display = vi.hoisted(() => ({ locale: 'en-US' }))

vi.mock('@/lib/api', () => ({
  assets: api.assets,
  assetGroups: api.assetGroups,
  accounts: api.accounts,
  currencies: api.currencies,
  fxRates: api.fxRates,
}))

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
  useWorkspace: () => ({ canWrite: true, current: { id: 'workspace-1' } }),
}))

vi.mock('@/contexts/collection-filter-context', () => ({
  useCollectionFilter: () => ({ activeWalletIds: null }),
}))

function makeHolding(overrides: Partial<Asset> = {}): Asset {
  return {
    id: 'asset-1',
    user_id: 'user-1',
    name: 'Acme',
    type: 'stock',
    currency: 'USD',
    units: 10,
    valuation_method: 'market_price',
    purchase_date: '2025-01-15',
    purchase_price: 10,
    sell_date: null,
    sell_price: null,
    growth_type: null,
    growth_rate: null,
    growth_frequency: null,
    growth_start_date: null,
    is_archived: false,
    position: 0,
    current_value: 300,
    current_value_primary: 300,
    gain_loss: 200,
    gain_loss_primary: 200,
    value_count: 1,
    source: 'manual',
    connection_id: null,
    isin: null,
    maturity_date: null,
    group_id: null,
    ticker: 'ACME',
    ticker_exchange: null,
    last_price: 30,
    last_price_at: null,
    logo_url: null,
    provider_value_date: null,
    average_price: 10,
    total_invested: 100,
    realized_gain: 0,
    transaction_count: 1,
    is_sold: false,
    ...overrides,
  }
}

beforeEach(() => {
  vi.clearAllMocks()
  display.locale = 'en-US'
  api.assets.archivedCount.mockResolvedValue({ count: 0, by_wallet: {}, ungrouped: 0 })
  api.assets.portfolioTrend.mockResolvedValue({ assets: [], trend: [], total: 0 })
  api.assets.allTransactions.mockResolvedValue([])
  api.assets.performance.mockResolvedValue({ start_date: '2026-01-01', holdings: [] })
  api.assets.values.mockResolvedValue([])
  api.assets.valueTrend.mockResolvedValue([])
  api.assetGroups.list.mockResolvedValue([])
  api.accounts.list.mockResolvedValue([])
  api.currencies.list.mockResolvedValue([])
  api.fxRates.status.mockResolvedValue({ configured: true })
})

describe('Holdings list percentages', () => {
  it.each([
    ['pt-BR', '+200,00%', '100,00%'],
    ['en-US', '+200.00%', '100.00%'],
  ])('writes the return and the share of the portfolio in %s', async (locale, profit, share) => {
    display.locale = locale
    api.assets.list.mockResolvedValue([makeHolding()])
    renderWithProviders(<AssetsPage />, { route: '/assets' })

    await screen.findByText('Acme')
    expect(screen.getByText(profit)).toBeInTheDocument()
    expect(screen.getByText(share)).toBeInTheDocument()
    expect(document.body).not.toHaveTextContent('200.0%')
  })

  it('writes a loss with its sign', async () => {
    display.locale = 'pt-BR'
    api.assets.list.mockResolvedValue([
      makeHolding({ current_value: 75, current_value_primary: 75, gain_loss: -25, gain_loss_primary: -25 }),
    ])
    renderWithProviders(<AssetsPage />, { route: '/assets' })

    await screen.findByText('Acme')
    expect(screen.getByText('-25,00%')).toBeInTheDocument()
  })
})

describe('Period return', () => {
  function mockPeriod(overrides: Partial<HoldingPerformance> = {}) {
    // Manual value: the detail then shows only the cards and the value history.
    api.assets.list.mockResolvedValue([makeHolding({ valuation_method: 'manual', ticker: null })])
    api.assets.performance.mockResolvedValue({
      start_date: '2026-01-01',
      holdings: [
        {
          asset_id: 'asset-1',
          name: 'Acme',
          ticker: null,
          currency: 'USD',
          start_date: '2026-01-01',
          end_date: '2026-06-01',
          coverage_reason: 'period_start',
          period_return_pct: 47,
          contribution_pct: 4.25,
          weight_start_pct: 34,
          weight_end_pct: 36.5,
          ...overrides,
        },
      ],
    })
  }

  /** Opens the holding and returns its period cards. */
  async function openCards() {
    fireEvent.click(await screen.findByText('Acme'))
    const panel = await screen.findByTestId('asset-detail-panel')
    const label = await within(panel).findByText('Period return')
    return label.parentElement!.parentElement!
  }

  afterEach(() => {
    document.documentElement.removeAttribute('dir')
  })

  it.each([
    ['pt-BR', '+47,00%', '36,50%'],
    ['en-US', '+47.00%', '36.50%'],
  ])('uses the number format of %s in the column and the cards', async (locale, period, weight) => {
    display.locale = locale
    mockPeriod()
    renderWithProviders(<AssetsPage />, { route: '/assets' })

    expect(await screen.findByText(period)).toBeInTheDocument()
    const cards = await openCards()
    expect(within(cards).getByText(period)).toHaveClass('text-emerald-600')
    expect(within(cards).getByText(weight)).toBeInTheDocument()
  })

  it('keeps the sign in front of the number on a right-to-left page', async () => {
    document.documentElement.dir = 'rtl'
    mockPeriod()
    renderWithProviders(<AssetsPage />, { route: '/assets' })

    // The isolate stops the bidi algorithm from moving the "+" to the end.
    expect(await screen.findByText('\u2066+47.00%\u2069')).toBeInTheDocument()
    const cards = await openCards()
    expect(within(cards).getByText('\u2066+47.00%\u2069')).toBeInTheDocument()
    expect(within(cards).getByText('\u2066+4.25\u2069 pp')).toBeInTheDocument()
  })

  it('shows a missing return in the neutral color, not as a loss', async () => {
    mockPeriod({ period_return_pct: null })
    renderWithProviders(<AssetsPage />, { route: '/assets' })

    const cards = await openCards()
    const dash = within(cards).getByText('—')
    expect(dash).toHaveClass('text-muted-foreground')
    expect(dash).not.toHaveClass('text-rose-500')
  })
})

describe('formatPercent', () => {
  it.each([
    [200, 'pt-BR', true, '+200,00%'],
    [200, 'en-US', true, '+200.00%'],
    [-12.345, 'pt-BR', true, '-12,35%'],
    [0, 'en-US', true, '0.00%'],
    [37.5, 'pt-BR', false, '37,50%'],
  ])('writes %s in %s (signed: %s) as %s', (value, locale, signed, expected) => {
    expect(formatPercent(value, locale, { signed }).replace(/\u00a0/g, ' ')).toBe(expected)
  })

  // Screens that show fewer decimals (goals, savings rate, shares of a total)
  // keep them, in the reader's format.
  it.each([
    [12.5, 'pt-BR', 1, '12,5%'],
    [12.5, 'en-US', 1, '12.5%'],
    [66.6, 'pt-BR', 0, '67%'],
    [7, 'en-US', 0, '7%'],
  ])('writes %s in %s with %s decimals as %s', (value, locale, digits, expected) => {
    expect(formatPercent(value, locale, { digits }).replace(/\u00a0/g, ' ')).toBe(expected)
  })
})
