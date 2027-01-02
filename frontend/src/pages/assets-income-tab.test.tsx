import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor, within } from '@testing-library/react'

import AssetsPage from '@/pages/assets'
import { renderWithProviders, t } from '@/test/utils'

const api = vi.hoisted(() => ({
  assets: { list: vi.fn(), archivedCount: vi.fn(), portfolioTrend: vi.fn(), portfolioInvested: vi.fn(), performance: vi.fn(), incomeSummary: vi.fn() },
  assetGroups: { list: vi.fn() },
  accounts: { list: vi.fn() },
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
vi.mock('@/lib/date-utils', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/date-utils')>()),
  todayInTimezone: () => '2026-12-22',
}))
vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { is_superuser: false, preferences: { currency_display: 'USD' } } }),
}))
vi.mock('@/contexts/workspace-context', () => ({
  useWorkspace: () => ({ canWrite: false, current: { id: 'ws-1', tax_jurisdiction: 'US' } }),
}))
vi.mock('@/contexts/collection-filter-context', () => ({
  useCollectionFilter: () => ({ activeWalletIds: ['w1'] }),
}))
vi.mock('@/lib/page-chat-context', () => ({ useRegisterPageChatContext: () => {} }))

beforeEach(() => {
  vi.clearAllMocks()
  localStorage.clear()
  api.assets.list.mockResolvedValue([])
  api.assets.archivedCount.mockResolvedValue({ count: 1, by_wallet: { w1: 1 }, ungrouped: 0 })
  api.assets.portfolioTrend.mockResolvedValue({ assets: [], trend: [], total: 0 })
  api.assets.portfolioInvested.mockResolvedValue([])
  api.assets.performance.mockResolvedValue({ holdings: [] })
  api.assets.incomeSummary.mockResolvedValue({
    currency: 'USD', gross: '0', tax_withheld: '0', net: '0',
    months: [], by_type: [], by_holding: [], unconverted_currencies: [],
  })
  api.assetGroups.list.mockResolvedValue([])
  api.accounts.list.mockResolvedValue([])
  api.currencies.list.mockResolvedValue([])
  api.fxRates.status.mockResolvedValue({ configured: false })
})

describe('Income tab of the Assets page', () => {
  it('reads the collection it is opened on, for the period picked, and has no archived toggle', async () => {
    const { user } = renderWithProviders(<AssetsPage />)
    expect(await screen.findByRole('checkbox', { name: t('assets.showArchived') })).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: t('assets.tabIncome') }))

    expect(await screen.findByText(t('assetIncome.nonePeriod'))).toBeInTheDocument()
    expect(screen.queryByRole('checkbox', { name: t('assets.showArchived') })).not.toBeInTheDocument()
    expect(api.assets.incomeSummary).toHaveBeenCalledWith({ startDate: undefined, assetGroupIds: ['w1'], workspaceId: 'ws-1' })

    await user.click(screen.getByRole('button', { name: t('reports.range1y') }))
    await waitFor(() =>
      expect(api.assets.incomeSummary).toHaveBeenLastCalledWith({ startDate: '2026-01-01', assetGroupIds: ['w1'], workspaceId: 'ws-1' }),
    )
  })

  it('keeps the tabs on one row and brings the open one into view', async () => {
    const { user } = renderWithProviders(<AssetsPage />)
    const bar = await screen.findByTestId('assets-tab-bar')
    const tabs = within(bar).getAllByRole('button')
    expect(tabs.map((tab) => tab.textContent)).toEqual([
      t('assets.tabHoldings'), t('assets.tabTransactions'), t('assets.tabIncome'), t('assets.tabPerformance'),
    ])
    expect(bar).toHaveClass('overflow-x-auto')
    tabs.forEach((tab) => expect(tab).toHaveClass('shrink-0', 'whitespace-nowrap', 'min-h-11'))

    // The bar shows 300 px; Income ends 40 px past it.
    const scrolled = vi.mocked(Element.prototype.scrollIntoView)
    scrolled.mockClear()
    bar.getBoundingClientRect = () => new DOMRect(0, 0, 300, 44)
    tabs[2].getBoundingClientRect = () => new DOMRect(250, 0, 90, 44)
    await user.click(tabs[2])
    expect(bar.scrollLeft).toBe(40)
    tabs[0].getBoundingClientRect = () => new DOMRect(-40, 0, 80, 44)
    await user.click(tabs[0])
    expect(bar.scrollLeft).toBe(0)
    // Scrolling the page as well would put the bar under the header.
    expect(scrolled).not.toHaveBeenCalled()
  })
})
