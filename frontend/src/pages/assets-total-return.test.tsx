import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, within } from '@testing-library/react'

import AssetsPage from '@/pages/assets'
import { renderWithProviders, t } from '@/test/utils'
import type { Asset } from '@/types'

const api = vi.hoisted(() => ({
  assets: { list: vi.fn(), archivedCount: vi.fn(), portfolioTrend: vi.fn() },
  assetGroups: { list: vi.fn() },
  currencies: { list: vi.fn() },
  fxRates: { status: vi.fn() },
}))

vi.mock('@/lib/api', () => api)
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
  useAuth: () => ({ user: { is_superuser: false, preferences: { currency_display: 'USD' } } }),
}))
vi.mock('@/contexts/workspace-context', () => ({
  useWorkspace: () => ({ canWrite: false }),
}))
vi.mock('@/contexts/collection-filter-context', () => ({
  useCollectionFilter: () => ({ activeWalletIds: null }),
}))
vi.mock('@/lib/page-chat-context', () => ({
  useRegisterPageChatContext: () => {},
}))

const PARTIALLY_SOLD: Asset = {
  id: 'asset-partial', user_id: 'user-1', name: 'Partial Holding', type: 'stock', currency: 'USD',
  units: 10, valuation_method: 'market_price', purchase_date: '2026-01-01', purchase_price: 2000,
  sell_date: null, sell_price: null, is_sold: false, growth_type: null, growth_rate: null,
  growth_frequency: null, growth_start_date: null, is_archived: false, position: 0,
  current_value: 2100, current_value_primary: 2100, gain_loss: 100, gain_loss_primary: 100,
  value_count: 1, source: 'manual', connection_id: null, isin: null, maturity_date: null,
  group_id: null, ticker: 'PART', ticker_exchange: null, last_price: 210, last_price_at: null,
  logo_url: null, provider_value_date: null, average_price: 200, total_invested: 2000,
  realized_gain: 100, transaction_count: 3, sold_cost: 2000,
}

beforeEach(() => {
  vi.clearAllMocks()
  api.assets.list.mockResolvedValue([PARTIALLY_SOLD])
  api.assets.archivedCount.mockResolvedValue({ count: 0, by_wallet: {}, ungrouped: 0 })
  api.assets.portfolioTrend.mockResolvedValue({ assets: [], trend: [], total: 0 })
  api.assetGroups.list.mockResolvedValue([])
  api.currencies.list.mockResolvedValue([])
  api.fxRates.status.mockResolvedValue({ configured: false })
})

describe('Holding total return', () => {
  it('shows realized plus unrealized return and exposes the unrealized part', async () => {
    renderWithProviders(<AssetsPage />)

    expect(await screen.findByText(t('assets.colTotalReturn'))).toBeVisible()
    const row = (await screen.findByText('Partial Holding')).closest('.grid') as HTMLElement
    expect(within(row).getByText('+$200.00')).toBeVisible()
    expect(within(row).getByText('+5.00%')).toBeVisible()
    expect(within(row).getByTestId('holding-unrealized')).toHaveTextContent(
      `${t('assets.unrealized')} +$100.00`,
    )
    expect(within(row).queryByTestId('holding-income')).not.toBeInTheDocument()
  })

  it('counts what the holding paid out and shows that part', async () => {
    api.assets.list.mockResolvedValue([{ ...PARTIALLY_SOLD, payout_total: 40 }])
    renderWithProviders(<AssetsPage />)

    const row = (await screen.findByText('Partial Holding')).closest('.grid') as HTMLElement
    expect(within(row).getByText('+$240.00')).toBeVisible()
    expect(within(row).getByText('+6.00%')).toBeVisible()
    expect(within(row).getByTestId('holding-income')).toHaveTextContent(
      `${t('assets.payouts')} +$40.00`,
    )
  })
})
