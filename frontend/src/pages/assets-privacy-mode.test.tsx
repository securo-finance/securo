/**
 * Privacy mode hides a holding's return and its share of the portfolio.
 *
 * #2358 masked percentages across the app, but the holdings list still showed
 * each asset's return ("+25.00%") and "% port." next to masked amounts. With a
 * holding's name and its purchase price from another screen, that is enough to
 * work out the position.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, screen, within } from '@testing-library/react'

import AssetsPage from '@/pages/assets'
import { renderWithProviders, t } from '@/test/utils'
import type { Asset } from '@/types'

const api = vi.hoisted(() => ({
  assets: {
    list: vi.fn(),
    archivedCount: vi.fn(),
    portfolioTrend: vi.fn(),
    allTransactions: vi.fn(),
    transactions: vi.fn(),
    values: vi.fn(),
    valueTrend: vi.fn(),
    performance: vi.fn(),
  },
  assetGroups: { list: vi.fn() },
  accounts: { list: vi.fn() },
  currencies: { list: vi.fn() },
  fxRates: { status: vi.fn() },
}))

const privacy = vi.hoisted(() => ({ on: false }))

vi.mock('@/lib/api', () => ({
  assets: api.assets,
  assetGroups: api.assetGroups,
  accounts: api.accounts,
  currencies: api.currencies,
  fxRates: api.fxRates,
}))
vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => 'en-US',
  useDisplayLocaleSettled: () => true,
  useDateLocale: () => 'en-US',
}))
vi.mock('@/hooks/use-privacy-mode', () => ({
  usePrivacyMode: () => ({
    mask: (value: string) => (privacy.on ? '•••••' : value),
    privacyMode: privacy.on,
    MASK: '•••••',
  }),
}))
vi.mock('@/hooks/use-timezone', () => ({ useEffectiveTimezone: () => 'UTC' }))
vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { preferences: { currency_display: 'USD' } } }),
}))
vi.mock('@/contexts/workspace-context', () => ({
  useWorkspace: () => ({
    canWrite: true,
    current: { id: 'workspace-1' },
  }),
}))
vi.mock('@/contexts/collection-filter-context', () => ({
  useCollectionFilter: () => ({ activeWalletIds: null }),
}))

function holding(overrides: Partial<Asset> = {}): Asset {
  return {
    id: 'asset-1',
    user_id: 'user-1',
    name: 'Index Fund',
    type: 'stock',
    currency: 'USD',
    units: 10,
    valuation_method: 'manual',
    purchase_date: '2025-01-15',
    purchase_price: 1000,
    sell_date: null,
    sell_price: null,
    growth_type: null,
    growth_rate: null,
    growth_frequency: null,
    growth_start_date: null,
    is_archived: false,
    position: 0,
    current_value: 1250,
    current_value_primary: 1250,
    gain_loss: 250,
    gain_loss_primary: 250,
    value_count: 2,
    source: 'manual',
    connection_id: null,
    isin: null,
    maturity_date: null,
    group_id: null,
    ticker: null,
    ticker_exchange: null,
    last_price: null,
    last_price_at: null,
    logo_url: null,
    provider_value_date: null,
    average_price: null,
    total_invested: 1000,
    realized_gain: 0,
    transaction_count: 0,
    is_sold: false,
    ...overrides,
  }
}

const sold = holding({
  id: 'asset-2',
  name: 'Old Shares',
  current_value: 0,
  current_value_primary: 0,
  sell_date: '2026-06-01',
  sell_price: 600,
  purchase_price: 400,
  total_invested: null,
  realized_gain: 200,
  sold_cost: 400,
  sale_proceeds: 600,
  is_sold: true,
})

beforeEach(() => {
  vi.clearAllMocks()
  window.localStorage.setItem('securo.assetsTab', 'holdings')
  privacy.on = false
  api.assets.list.mockResolvedValue([holding(), sold])
  api.assets.archivedCount.mockResolvedValue({ count: 0, by_wallet: {}, ungrouped: 0 })
  api.assets.portfolioTrend.mockResolvedValue({ assets: [], trend: [], total: 0 })
  api.assets.allTransactions.mockResolvedValue([])
  api.assets.transactions.mockResolvedValue([])
  api.assets.values.mockResolvedValue([])
  api.assets.valueTrend.mockResolvedValue([])
  api.assets.performance.mockResolvedValue({
    start_date: '2026-01-01',
    holdings: [
      {
        asset_id: 'asset-1',
        name: 'Index Fund',
        ticker: null,
        currency: 'USD',
        start_date: '2026-01-01',
        end_date: '2026-06-01',
        coverage_reason: 'period_start',
        period_return_pct: 12.5,
        contribution_pct: 4.25,
        weight_start_pct: 34,
        weight_end_pct: 36,
      },
    ],
  })
  api.assetGroups.list.mockResolvedValue([])
  api.accounts.list.mockResolvedValue([])
  api.currencies.list.mockResolvedValue([])
  api.fxRates.status.mockResolvedValue({ configured: true })
})

afterEach(() => {
  privacy.on = false
})

describe('holdings list in privacy mode', () => {
  it('shows the return and the share of the portfolio when privacy mode is off', async () => {
    renderWithProviders(<AssetsPage />, { route: '/assets' })

    await screen.findByText('Index Fund')
    expect(screen.getByText('+25.00%')).toBeInTheDocument()
    expect(screen.getByText('100.00%')).toBeInTheDocument()
  })

  it('masks the return and the share of the portfolio when privacy mode is on', async () => {
    privacy.on = true
    renderWithProviders(<AssetsPage />, { route: '/assets' })

    await screen.findByText('Index Fund')
    expect(screen.queryByText('+25.00%')).not.toBeInTheDocument()
    expect(screen.queryByText('100.00%')).not.toBeInTheDocument()
    expect(document.body).not.toHaveTextContent(/\d%/)
  })

  it('masks new period performance values in the row and detail', async () => {
    privacy.on = true
    renderWithProviders(<AssetsPage />, { route: '/assets' })

    await screen.findByText('Index Fund')
    expect(api.assets.performance).toHaveBeenCalled()
    expect(screen.queryByText('+12.50%')).not.toBeInTheDocument()
    expect(screen.queryByText('+4.3 pp')).not.toBeInTheDocument()

    fireEvent.click(screen.getByText('Index Fund'))
    const detail = await screen.findByTestId('asset-detail-panel')
    expect(within(detail).getByText(t('assets.colPeriodReturn'))).toBeInTheDocument()
    expect(document.body).not.toHaveTextContent(/\d(?:\.\d+)?%/)
  })
})
