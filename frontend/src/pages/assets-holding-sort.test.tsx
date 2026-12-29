import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, screen, waitFor } from '@testing-library/react'

import AssetsPage from '@/pages/assets'
import { renderWithProviders, t } from '@/test/utils'
import type { Asset } from '@/types'

const api = vi.hoisted(() => ({
  assets: { list: vi.fn(), portfolioTrend: vi.fn(), reorder: vi.fn(), values: vi.fn() },
  assetGroups: { list: vi.fn(), reorder: vi.fn() },
  accounts: { list: vi.fn() },
  currencies: { list: vi.fn() },
  fxRates: { status: vi.fn() },
}))

vi.mock('@/lib/api', () => api)
vi.mock('sonner', () => ({ toast: { success: vi.fn(), info: vi.fn(), error: vi.fn() } }))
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
  useWorkspace: () => ({ canWrite: true }),
}))
vi.mock('@/contexts/collection-filter-context', () => ({
  useCollectionFilter: () => ({ activeWalletIds: null }),
}))
vi.mock('@/lib/page-chat-context', () => ({
  useRegisterPageChatContext: () => {},
}))

function holding(name: string, overrides: Partial<Asset> = {}): Asset {
  return {
    id: name.toLowerCase(), user_id: 'user-1', name, type: 'investment', currency: 'USD',
    units: null, valuation_method: 'manual', purchase_date: null, purchase_price: null,
    sell_date: null, sell_price: null, is_sold: false, growth_type: null, growth_rate: null,
    growth_frequency: null, growth_start_date: null, is_archived: false, position: 0,
    current_value: 100, current_value_primary: 100, gain_loss: null, gain_loss_primary: null,
    value_count: 1, source: 'manual', connection_id: null, isin: null, maturity_date: null,
    group_id: null, ticker: null, ticker_exchange: null, last_price: null, last_price_at: null,
    logo_url: null, provider_value_date: null, average_price: null, total_invested: null,
    realized_gain: null, transaction_count: 0,
    ...overrides,
  }
}

// Manual order Alpha, Beta, Gamma; by balance Beta > Gamma > Alpha.
const HOLDINGS = [
  holding('Alpha', { current_value: 100, current_value_primary: 100 }),
  holding('Beta', { current_value: 900, current_value_primary: 900 }),
  holding('Gamma', { current_value: 300, current_value_primary: 300 }),
]

const shownOrder = () =>
  screen.getAllByRole('button', { name: new RegExp(`^${t('common.more')}: `) })
    .map((button) => button.getAttribute('aria-label')?.split(': ')[1])
// The label, then the sort direction a screen reader hears once the column is sorted.
const header = (key: string) =>
  screen.getByRole('button', { name: new RegExp(`^${t(`assets.${key}`)}\\s*(${t('transactions.sortAsc')}|${t('transactions.sortDesc')})?$`) })
const columnHeader = (key: string) => header(key).closest('[role="columnheader"]')!
/** The text cue the sorted header adds for screen readers, or none. */
const sortHint = (key: string) => header(key).querySelector('.sr-only')?.textContent ?? null
const handle = (name: string) => screen.queryByRole('button', { name: t('assets.reorder', { name }) })

async function renderPage() {
  renderWithProviders(<AssetsPage />)
  await screen.findByText('Alpha')
}

beforeEach(() => {
  vi.clearAllMocks()
  localStorage.clear()
  api.assets.list.mockResolvedValue(HOLDINGS)
  api.assets.portfolioTrend.mockResolvedValue({ assets: [], trend: [], total: 0 })
  api.assets.values.mockResolvedValue([])
  api.assetGroups.list.mockResolvedValue([])
  api.accounts.list.mockResolvedValue([])
  api.currencies.list.mockResolvedValue([])
  api.fxRates.status.mockResolvedValue({ configured: false })
})

describe('Sorting holdings by a column header', () => {
  it('shows the period return column without a sort button', async () => {
    await renderPage()
    expect(screen.getByRole('columnheader', { name: t('assets.colPeriodReturn') })).not.toHaveAttribute('aria-sort')
    expect(screen.queryByRole('button', { name: new RegExp(`^${t('assets.colPeriodReturn')}`) })).toBeNull()
  })

  it('cycles a number column descending, ascending, then back to the manual order', async () => {
    await renderPage()
    expect(shownOrder()).toEqual(['Alpha', 'Beta', 'Gamma'])
    expect(columnHeader('colBalance')).toHaveAttribute('aria-sort', 'none')
    expect(sortHint('colBalance')).toBeNull()

    fireEvent.click(header('colBalance'))
    expect(shownOrder()).toEqual(['Beta', 'Gamma', 'Alpha'])
    expect(columnHeader('colBalance')).toHaveAttribute('aria-sort', 'descending')
    expect(sortHint('colBalance')).toBe(t('transactions.sortDesc'))

    fireEvent.click(header('colBalance'))
    expect(shownOrder()).toEqual(['Alpha', 'Gamma', 'Beta'])
    expect(columnHeader('colBalance')).toHaveAttribute('aria-sort', 'ascending')
    expect(sortHint('colBalance')).toBe(t('transactions.sortAsc'))

    fireEvent.click(header('colBalance'))
    expect(shownOrder()).toEqual(['Alpha', 'Beta', 'Gamma'])
    expect(columnHeader('colBalance')).toHaveAttribute('aria-sort', 'none')
    expect(sortHint('colBalance')).toBeNull()
  })

  it('starts the asset column ascending and marks only the sorted header', async () => {
    api.assets.list.mockResolvedValue([HOLDINGS[1], HOLDINGS[2], HOLDINGS[0]])
    await renderPage()

    fireEvent.click(header('colAsset'))
    expect(shownOrder()).toEqual(['Alpha', 'Beta', 'Gamma'])
    expect(columnHeader('colAsset')).toHaveAttribute('aria-sort', 'ascending')
    expect(sortHint('colAsset')).toBe(t('transactions.sortAsc'))
    expect(columnHeader('colBalance')).toHaveAttribute('aria-sort', 'none')
    expect(sortHint('colBalance')).toBeNull()

    fireEvent.click(header('colAsset'))
    expect(shownOrder()).toEqual(['Gamma', 'Beta', 'Alpha'])
    expect(columnHeader('colAsset')).toHaveAttribute('aria-sort', 'descending')
    expect(sortHint('colAsset')).toBe(t('transactions.sortDesc'))

    fireEvent.click(header('colBalance'))
    expect(columnHeader('colAsset')).toHaveAttribute('aria-sort', 'none')
    expect(sortHint('colAsset')).toBeNull()
    expect(columnHeader('colBalance')).toHaveAttribute('aria-sort', 'descending')
    expect(sortHint('colBalance')).toBe(t('transactions.sortDesc'))
  })

  it('offers no drag handle or Move up / Move down while sorted', async () => {
    await renderPage()
    expect(handle('Alpha')).toBeInTheDocument()

    fireEvent.click(header('colBalance'))
    expect(handle('Alpha')).not.toBeInTheDocument()
    fireEvent.pointerDown(screen.getByRole('button', { name: `${t('common.more')}: Alpha` }), {
      button: 0, ctrlKey: false, pointerType: 'mouse',
    })
    await screen.findByRole('menu')
    expect(screen.queryByRole('menuitem', { name: t('assets.moveUp') })).not.toBeInTheDocument()
    expect(screen.queryByRole('menuitem', { name: t('assets.moveDown') })).not.toBeInTheDocument()
    expect(api.assets.reorder).not.toHaveBeenCalled()
  })

  it('remembers the sort across visits', async () => {
    const { unmount } = renderWithProviders(<AssetsPage />)
    await screen.findByText('Alpha')
    fireEvent.click(header('colBalance'))
    await waitFor(() => expect(localStorage.getItem('securo:assets:holdingSort')).not.toBeNull())
    unmount()

    await renderPage()
    expect(shownOrder()).toEqual(['Beta', 'Gamma', 'Alpha'])
    expect(columnHeader('colBalance')).toHaveAttribute('aria-sort', 'descending')
    expect(sortHint('colBalance')).toBe(t('transactions.sortDesc'))
  })

  it('sorts the sold table on its own', async () => {
    localStorage.setItem('securo:assets:showSold', '1')
    api.assets.list.mockResolvedValue([
      ...HOLDINGS,
      holding('Early', { is_sold: true, sell_date: '2025-01-10', sale_proceeds: 10 }),
      holding('Late', { is_sold: true, sell_date: '2025-09-10', sale_proceeds: 5 }),
    ])
    await renderPage()
    await screen.findByText('Early')

    fireEvent.click(header('colDates'))
    const order = screen.getAllByRole('button', { name: new RegExp(`^${t('common.more')}: (Early|Late)`) })
      .map((button) => button.getAttribute('aria-label')?.split(': ')[1])
    expect(order).toEqual(['Late', 'Early'])
    expect(localStorage.getItem('securo:assets:soldSort')).toContain('dates')
    expect(localStorage.getItem('securo:assets:holdingSort')).toBeNull()
    expect(columnHeader('colDates')).toHaveAttribute('aria-sort', 'descending')
    expect(sortHint('colDates')).toBe(t('transactions.sortDesc'))
    // The holdings table is untouched.
    expect(columnHeader('colBalance')).toHaveAttribute('aria-sort', 'none')
    expect(sortHint('colBalance')).toBeNull()
  })
})
