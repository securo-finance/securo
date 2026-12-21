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

function holding(id: string, name: string, currentValue: number, over: Partial<Asset> = {}): Asset {
  return {
    id, user_id: 'user-1', name, type: 'other', currency: 'USD',
    units: null, valuation_method: 'manual', purchase_date: null, purchase_price: null,
    sell_date: null, sell_price: null, is_sold: false, growth_type: null, growth_rate: null,
    growth_frequency: null, growth_start_date: null, is_archived: false, position: 0,
    current_value: currentValue, current_value_primary: null, gain_loss: null, gain_loss_primary: null,
    value_count: 0, source: 'manual', connection_id: null, isin: null, maturity_date: null,
    group_id: null, ticker: null, ticker_exchange: null, last_price: null, last_price_at: null,
    logo_url: null, provider_value_date: null, average_price: null, total_invested: null,
    realized_gain: null, transaction_count: 0,
    ...over,
  }
}

// The API says whether the sale date has come; the date itself is in the future here.
const HELD = holding('asset-held', 'Held Fund', 100)
const SELLING = holding('asset-selling', 'Scheduled Sale', 77, { sell_date: '2099-12-20', sell_price: 80 })
const SOLD = holding('asset-sold', 'Old Sale', 0, {
  sell_date: '2025-03-20', sell_price: 50, is_sold: true, current_value: null,
})

beforeEach(() => {
  vi.clearAllMocks()
  localStorage.clear()
  api.assets.list.mockResolvedValue([HELD, SELLING, SOLD])
  api.assets.archivedCount.mockResolvedValue({ count: 0, by_wallet: {}, ungrouped: 0 })
  api.assets.portfolioTrend.mockResolvedValue({ assets: [], trend: [], total: 0 })
  api.assetGroups.list.mockResolvedValue([])
  api.currencies.list.mockResolvedValue([])
  api.fxRates.status.mockResolvedValue({ configured: false })
})

describe('A sale scheduled for a future date on the Assets page', () => {
  it('keeps the holding active and in the portfolio share until the sale day', async () => {
    renderWithProviders(<AssetsPage />)

    // Active rows show without opening the collapsed Sold section.
    const sellingRow = (await screen.findByText('Scheduled Sale')).closest('.grid') as HTMLElement
    expect(sellingRow).not.toBeNull()
    expect(within(sellingRow).queryByText(t('assets.sold'))).not.toBeInTheDocument()
    // 77 of a 177 portfolio, and the other holding the rest.
    expect(within(sellingRow).getByText('43.50%')).toBeVisible()
    expect(screen.getByText('56.50%')).toBeVisible()

    // Only the holding whose sale date has come is under Sold.
    const soldHeader = screen.getByRole('button', { name: new RegExp(t('assets.soldAssets')) })
    expect(within(soldHeader).getByText(new RegExp(`1 ${t('assets.itemsCount')}`))).toBeVisible()
    expect(screen.queryByText('Old Sale')).not.toBeInTheDocument()
  })
})
