import { beforeEach, describe, expect, it, vi } from 'vitest'
import { render, screen, within } from '@testing-library/react'

import AssetsPage from '@/pages/assets'
import { dateToTimestamp } from '@/lib/portfolio-performance-utils'
import { renderWithProviders, t } from '@/test/utils'

const captured = vi.hoisted(() => ({
  chartData: [] as Array<Record<string, unknown>>,
  xAxisProps: null as null | {
    domain?: unknown
    ticks?: number[]
    tickFormatter?: (value: number) => string
  },
  tooltipContent: null as null | ((props: {
    active?: boolean
    payload?: Array<{ payload: Record<string, unknown> }>
    label?: string | number
  }) => React.ReactNode),
}))

const workspaceMock = vi.hoisted(() => ({
  current: { id: 'ws-1', tax_jurisdiction: 'US' as string | null },
}))

vi.mock('recharts', async (importOriginal) => {
  const actual = await importOriginal<typeof import('recharts')>()
  return {
    ...actual,
    ResponsiveContainer: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
    AreaChart: ({ data, children }: { data: Array<Record<string, unknown>>; children: React.ReactNode }) => {
      captured.chartData = data
      return <div data-testid="portfolio-area-chart" data-points={data.length}>{children}</div>
    },
    XAxis: (props: { domain?: unknown; ticks?: number[]; tickFormatter?: (value: number) => string }) => {
      captured.xAxisProps = props
      return null
    },
    Tooltip: (props: {
      content?: (args: {
        active?: boolean
        payload?: Array<{ payload: Record<string, unknown> }>
        label?: string | number
      }) => React.ReactNode
    }) => {
      captured.tooltipContent = props.content ?? null
      return null
    },
  }
})

const api = vi.hoisted(() => ({
  accounts: { list: vi.fn() },
  assets: { list: vi.fn(), portfolioTrend: vi.fn(), portfolioInvested: vi.fn() },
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
  useWorkspace: () => ({ canWrite: false, current: workspaceMock.current }),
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
  captured.chartData = []
  captured.xAxisProps = null
  captured.tooltipContent = null
  workspaceMock.current = { id: 'ws-1', tax_jurisdiction: 'US' }
  api.accounts.list.mockResolvedValue([])
  api.assets.list.mockResolvedValue([])
  api.assets.portfolioTrend.mockResolvedValue(TREND_DATA)
  api.assets.portfolioInvested.mockResolvedValue([])
  api.assetGroups.list.mockResolvedValue([])
  api.currencies.list.mockResolvedValue([])
  api.fxRates.status.mockResolvedValue({ configured: false })
})

describe('Portfolio chart period selector', () => {
  it('defaults to All without writing to localStorage and filters when a preset is clicked', async () => {
    const { user } = renderWithProviders(<AssetsPage />)

    const rangeBar = await screen.findByTestId('assets-range-bar')
    expect(within(rangeBar).getByRole('button', { name: t('assets.rangeAll') })).toHaveAttribute('aria-pressed', 'true')
    expect(localStorage.getItem('securo:assets:portfolioRange')).toBeNull()
    expect(screen.getByTestId('portfolio-chart-total')).toHaveTextContent('$2,500.00')
    expect(captured.chartData.map((r) => r.date)).toEqual([
      '2024-06-01',
      '2025-06-01',
      '2026-01-15',
      '2026-10-01',
      '2026-11-20',
    ])

    await user.click(within(rangeBar).getByRole('button', { name: t('reports.rangeYtd') }))
    expect(within(rangeBar).getByRole('button', { name: t('reports.rangeYtd') })).toHaveAttribute('aria-pressed', 'true')
    expect(localStorage.getItem('securo:assets:portfolioRange')).toBe('ytd')
    expect(captured.chartData.map((r) => r.date)).toEqual([
      '2026-01-01',
      '2026-01-15',
      '2026-10-01',
      '2026-11-20',
      '2026-11-28',
    ])
    expect(captured.chartData[0]._total).toBe(1500)
    expect(captured.chartData[captured.chartData.length - 1]._total).toBe(2500)

    await user.click(within(rangeBar).getByRole('button', { name: t('reports.range1m') }))
    expect(localStorage.getItem('securo:assets:portfolioRange')).toBe('1m')
    expect(captured.chartData.map((r) => r.date)).toEqual([
      '2026-10-28',
      '2026-11-20',
      '2026-11-28',
    ])
    expect(captured.chartData[0]._total).toBe(2100)

    await user.click(within(rangeBar).getByRole('button', { name: t('reports.range3m') }))
    expect(captured.chartData.map((r) => r.date)).toEqual([
      '2026-08-28',
      '2026-10-01',
      '2026-11-20',
      '2026-11-28',
    ])
    expect(captured.chartData[0]._total).toBe(1800)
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

  it('uses April financial year start for YTD in Indian workspaces', async () => {
    workspaceMock.current = { id: 'ws-in', tax_jurisdiction: 'IN' }
    const { user } = renderWithProviders(<AssetsPage />)

    const rangeBar = await screen.findByTestId('assets-range-bar')
    await user.click(within(rangeBar).getByRole('button', { name: t('reports.rangeYtd') }))
    expect(captured.chartData.map((r) => r.date)).toEqual([
      '2026-04-01',
      '2026-10-01',
      '2026-11-20',
      '2026-11-28',
    ])
    expect(captured.chartData[0]._total).toBe(1800)
  })

  it('pads the time axis domain and formats the day for a 1-point series', async () => {
    api.assets.portfolioTrend.mockResolvedValue({
      assets: [{ id: 'a1', name: 'Index ETF', type: 'etf', group_id: null }],
      trend: [{ date: '2026-11-28', a1: 3200, _total: 3200 }],
      total: 3200,
    })
    renderWithProviders(<AssetsPage />)

    await screen.findByTestId('portfolio-area-chart')
    const ts = dateToTimestamp('2026-11-28')
    expect(captured.xAxisProps?.domain).toEqual([ts - 86_400_000, ts + 86_400_000])
    expect(captured.xAxisProps?.ticks).toEqual([ts])
    expect(captured.xAxisProps?.tickFormatter?.(ts)).toContain('28')
  })

  it('hides the legend and shows empty state when no points fall in the selected period', async () => {
    api.assets.portfolioTrend.mockResolvedValue({
      assets: [{ id: 'a1', name: 'Index ETF', type: 'etf', group_id: null }],
      trend: [{ date: '2027-01-15', a1: 4000, _total: 4000 }],
      total: 4000,
    })
    const { user } = renderWithProviders(<AssetsPage />)

    const rangeBar = await screen.findByTestId('assets-range-bar')
    await user.click(screen.getByRole('button', { name: t('assets.chartByAsset') }))
    expect(screen.getByText('Index ETF')).toBeVisible()

    await user.click(within(rangeBar).getByRole('button', { name: t('reports.range3m') }))
    expect(screen.getByText(t('reports.noData'))).toBeVisible()
    expect(screen.getByTestId('portfolio-chart-total')).toHaveTextContent('$0.00')
    expect(screen.queryByText('Index ETF')).not.toBeInTheDocument()
  })

  it('recomputes _invested at synthetic window boundary dates', async () => {
    api.assets.portfolioInvested.mockResolvedValue([
      { date: '2025-06-01', amount: 1200 },
      { date: '2025-09-01', amount: 1600 },
      { date: '2026-10-01', amount: 1900 },
    ])
    const { user } = renderWithProviders(<AssetsPage />)

    const rangeBar = await screen.findByTestId('assets-range-bar')
    await user.click(within(rangeBar).getByRole('button', { name: t('reports.rangeYtd') }))
    // 2026-01-01 boundary row copies 2025-06-01's valuation (1500),
    // but must pick up the 2025-09-01 invested amount (1600).
    expect(captured.chartData[0]).toMatchObject({ date: '2026-01-01', _total: 1500, _invested: 1600 })
    expect(captured.chartData[captured.chartData.length - 1]).toMatchObject({
      date: '2026-11-28',
      _total: 2500,
      _invested: 1900,
    })
  })

  it('derives headline gain/loss from the filtered period endpoint', async () => {
    api.assets.portfolioTrend.mockResolvedValue({
      assets: [{ id: 'a1', name: 'Index ETF', type: 'etf', group_id: null }],
      trend: [
        { date: '2026-11-20', a1: 2500, _total: 2500 },
        { date: '2027-01-15', a1: 4000, _total: 4000 },
      ],
      total: 4000,
    })
    api.assets.portfolioInvested.mockResolvedValue([{ date: '2026-01-01', amount: 500 }])
    const { user } = renderWithProviders(<AssetsPage />)

    const rangeBar = await screen.findByTestId('assets-range-bar')
    await user.click(within(rangeBar).getByRole('button', { name: t('reports.range3m') }))
    expect(screen.getByTestId('portfolio-chart-total')).toHaveTextContent('$2,500.00')
    expect(screen.getByText('+$2,000.00')).toBeVisible()
  })

  it('reads tooltip data from payload[0].payload even when label is a string', async () => {
    renderWithProviders(<AssetsPage />)
    await screen.findByTestId('portfolio-area-chart')

    const row = captured.chartData[captured.chartData.length - 1]
    const node = captured.tooltipContent?.({
      active: true,
      payload: [{ payload: row }],
      label: String(row.time),
    })
    expect(node).not.toBeNull()
    const { container } = render(<>{node}</>)
    expect(within(container).getByText('November 20, 2026')).toBeVisible()
    expect(within(container).getByText('$2,500.00')).toBeVisible()
  })
})
