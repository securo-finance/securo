import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen } from '@testing-library/react'

import AssetsPage from '@/pages/assets'
import { renderWithProviders, t } from '@/test/utils'
import type { Asset } from '@/types'

const api = vi.hoisted(() => ({
  assets: { list: vi.fn(), archivedCount: vi.fn(), portfolioTrend: vi.fn(), values: vi.fn(), valueTrend: vi.fn() },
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
  useAuth: () => ({ user: { is_superuser: true, preferences: { currency_display: 'USD' } } }),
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

const TITLE = t('assets.stalledQuote.title', { date: 'Dec 24, 2026' })
const BODY = t('assets.stalledQuote.body', { ticker: 'XPIN11.SA', price: '$62.04', since: 'Jul 6, 2026' })

function onBrokerValue(overrides: Partial<Asset> = {}): Asset {
  return {
    id: 'asset-1', user_id: 'user-1', name: 'Idle Fund', type: 'investment', currency: 'USD',
    units: 10, valuation_method: 'market_price', purchase_date: null, purchase_price: null,
    sell_date: null, sell_price: null, is_sold: false, growth_type: null, growth_rate: null,
    growth_frequency: null, growth_start_date: null, is_archived: false, position: 0,
    current_value: 300, current_value_primary: 300, gain_loss: null, gain_loss_primary: null,
    value_count: 0, source: 'pluggy', connection_id: 'conn-1', isin: null, maturity_date: null,
    group_id: null, ticker: 'XPIN11.SA', ticker_exchange: null, last_price: 30, last_price_at: null,
    logo_url: null, provider_value_date: null, average_price: null, total_invested: null,
    realized_gain: null, transaction_count: 0,
    stalled_quote: { price: 62.04, since: '2026-07-06', value_date: '2026-12-24' },
    ...overrides,
  }
}

beforeEach(() => {
  vi.clearAllMocks()
  localStorage.clear()
  api.assets.archivedCount.mockResolvedValue({ count: 0, by_wallet: {}, ungrouped: 0 })
  api.assets.portfolioTrend.mockResolvedValue({ assets: [], trend: [], total: 0 })
  api.assets.values.mockResolvedValue([])
  api.assets.valueTrend.mockResolvedValue([])
  api.assetGroups.list.mockResolvedValue([])
  api.currencies.list.mockResolvedValue([])
  api.fxRates.status.mockResolvedValue({ configured: true })
})

describe("The broker's value behind an info icon on the row", () => {
  it('leaves the holding closed when the icon or its text is clicked', async () => {
    api.assets.list.mockResolvedValue([onBrokerValue()])
    const { user } = renderWithProviders(<AssetsPage />)

    await user.click(await screen.findByRole('button', { name: TITLE }))
    expect(screen.queryByTestId('asset-detail-panel')).not.toBeInTheDocument()
    await user.click(await screen.findByText(BODY))
    expect(screen.queryByTestId('asset-detail-panel')).not.toBeInTheDocument()

    await user.click(screen.getByText('Idle Fund'))
    expect(await screen.findByTestId('asset-detail-panel')).toBeInTheDocument()
  })

  it('stays on an archived holding whose bank was disconnected', async () => {
    const archived = onBrokerValue({ is_archived: true, connection_id: null })
    api.assets.list.mockImplementation((all: boolean) => Promise.resolve(all ? [archived] : []))
    api.assets.archivedCount.mockResolvedValue({ count: 1, by_wallet: {}, ungrouped: 1 })
    const { user } = renderWithProviders(<AssetsPage />)

    await user.click(await screen.findByRole('button', { name: t('assets.showArchived') }))
    expect(await screen.findByRole('button', { name: TITLE })).toBeInTheDocument()
  })
})
