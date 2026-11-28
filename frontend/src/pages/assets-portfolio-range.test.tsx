import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, within } from '@testing-library/react'

import AssetsPage from '@/pages/assets'
import { renderWithProviders, t } from '@/test/utils'

const capturedChartData = vi.hoisted(() => ({ current: [] as Array<Record<string, unknown>> }))

vi.mock('recharts', async (importOriginal) => {
  const actual = await importOriginal<typeof import('recharts')>()
  return {
    ...actual,
    ResponsiveContainer: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
    AreaChart: ({ data, children }: { data: Array<Record<string, unknown>>; children: React.ReactNode }) => {
      capturedChartData.current = data
      return <div data-testid="portfolio-area-chart" data-points={data.length}>{children}</div>
    },
  }
})

const api = vi.hoisted(() => ({
  accounts: { list: vi.fn() },
  assets: { list: vi.fn(), portfolioTrend: vi.fn() },
  assetGroups: { list: vi.fn() },
  currencies: { list: vi.fn() },
  fxRates: { status: vi.fn() },
}))

vi.mock('@/lib/api', () => api)
vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => 'en-US',
  useDateLocale: () => 'en-US',
}))
vi.mock('@/hooks/use-privacy-mode', () => ({
  usePrivacyMode: () => ({ mask: (value: string) => value, privacyMode: false }),
}))
vi.mock('@/hooks/use-timezone', () => ({ useEffectiveTimezone: () => 'UTC' }))
vi.mock('@/lib/date-utils', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/date-utils')>()
  return {
    ...actual,
    todayInTimezone: () => '2026-11-28',
  }
})
vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { is_superuser: false, preferences: { currency_display: 'USD' } } }),
}))
vi.mock('@/contexts/workspace-context', () => ({
  useWorkspace: () => ({ canWrite: false, current: { id: 'ws-1', tax_jurisdiction: 'US' } }),
}))
vi.mock('@/contexts/collection-filter-context', () => ({
  useCollectionFilter: () => ({ activeWalletIds: null }),
}))
vi.mock('@/lib/page-chat-context', () => ({
  useRegisterPageChatContext: () => {},
}))

const TREND_DATA = {
  assets: [{ id: 'a1', name: 'Index ETF', type: 'etf', group_id: null }],
  trend: [
    { date: '2024-06-01', a1: 1000, _total: 1000 },
    { date: '2025-06-01', a1: 1500, _total: 1500 },
    { date: '2026-01-15', a1: 1800, _total: 1800 },
    { date: '2026-10-01', a1: 2100, _total: 2100 },
    { date: '2026-11-20', a1: 2500, _total: 2500 },
  ],
  total: 2500,
}

beforeEach(() => {
  vi.clearAllMocks()
  localStorage.clear()
  capturedChartData.current = []
  api.accounts.list.mockResolvedValue([])
  api.assets.list.mockResolvedValue([])
  api.assets.portfolioTrend.mockResolvedValue(TREND_DATA)
  api.assetGroups.list.mockResolvedValue([])
  api.currencies.list.mockResolvedValue([])
  api.fxRates.status.mockResolvedValue({ configured: false })
})

describe('Portfolio chart period selector', () => {
  it('defaults to All and filters the chart when a preset is clicked', async () => {
    const { user } = renderWithProviders(<AssetsPage />)

    const rangeBar = await screen.findByTestId('assets-range-bar')
    expect(within(rangeBar).getByRole('button', { name: t('assets.rangeAll') })).toHaveAttribute('aria-pressed', 'true')
    expect(capturedChartData.current.map((r) => r.date)).toEqual([
      '2024-06-01',
      '2025-06-01',
      '2026-01-15',
      '2026-10-01',
      '2026-11-20',
    ])

    await user.click(within(rangeBar).getByRole('button', { name: t('reports.rangeYtd') }))
    expect(within(rangeBar).getByRole('button', { name: t('reports.rangeYtd') })).toHaveAttribute('aria-pressed', 'true')
    expect(capturedChartData.current.map((r) => r.date)).toEqual([
      '2026-01-01',
      '2026-01-15',
      '2026-10-01',
      '2026-11-20',
    ])
    expect(capturedChartData.current[0]._total).toBe(1500)

    await user.click(within(rangeBar).getByRole('button', { name: t('reports.range3m') }))
    expect(capturedChartData.current.map((r) => r.date)).toEqual([
      '2026-08-28',
      '2026-10-01',
      '2026-11-20',
    ])
    expect(capturedChartData.current[0]._total).toBe(1800)
  })

  it('remembers the selected range across remounts', async () => {
    const { user, unmount } = renderWithProviders(<AssetsPage />)

    const rangeBar = await screen.findByTestId('assets-range-bar')
    await user.click(within(rangeBar).getByRole('button', { name: t('reports.range6m') }))
    expect(within(rangeBar).getByRole('button', { name: t('reports.range6m') })).toHaveAttribute('aria-pressed', 'true')

    unmount()
    renderWithProviders(<AssetsPage />)

    const nextRangeBar = await screen.findByTestId('assets-range-bar')
    expect(within(nextRangeBar).getByRole('button', { name: t('reports.range6m') })).toHaveAttribute('aria-pressed', 'true')
  })
})
