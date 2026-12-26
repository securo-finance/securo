import { beforeEach, describe, expect, it, vi } from 'vitest'
import userEvent from '@testing-library/user-event'
import { act, fireEvent, screen, waitFor, within } from '@testing-library/react'

import { PortfolioPerformance, type PerformanceInventory } from '@/components/portfolio-performance'
import { assets, auth, connections, info } from '@/lib/api'
import {
  readBenchmarkSelections,
  readLastSelection,
  writeBenchmarkSelections,
  writeLastSelection,
} from '@/lib/portfolio-performance-utils'
import { createTestQueryClient, i18n, renderWithProviders } from '@/test/utils'
import type {
  Asset,
  AssetGroup,
  BenchmarkMatch,
  CustomBenchmark,
  PortfolioPerformance as PerformanceData,
  User,
} from '@/types'

const authState = vi.hoisted(() => ({
  user: { preferences: {} } as { preferences: Record<string, unknown> },
  updateUser: (() => undefined) as (user: unknown) => void,
}))
vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => authState,
}))

const toastMock = vi.hoisted(() => ({
  success: vi.fn(),
  info: vi.fn(),
  warning: vi.fn(),
  error: vi.fn(),
}))
vi.mock('sonner', () => ({ toast: toastMock }))

vi.mock('@/lib/api', () => ({
  assets: {
    performance: vi.fn(),
    benchmarkSearch: vi.fn(),
    listCustomBenchmarks: vi.fn(),
    createCustomBenchmark: vi.fn(),
    updateCustomBenchmark: vi.fn(),
    deleteCustomBenchmark: vi.fn(),
    tradeImport: vi.fn(),
    enableTradeImport: vi.fn(),
  },
  connections: { sync: vi.fn() },
  auth: { updateMe: vi.fn(), me: vi.fn() },
  info: { get: vi.fn() },
}))

const workspaceId = 'performance-workspace'
const benchmarks: BenchmarkMatch[] = [
  { provider: 'yahoo', symbol: '^GSPC', name: 'S&P 500', exchange: 'SNP' },
  {
    provider: 'yahoo',
    symbol: '^IXIC',
    name: 'Nasdaq Composite',
    exchange: 'NASDAQ',
  },
  { provider: 'yahoo', symbol: '^DJI', name: 'Dow Jones', exchange: 'DJI' },
  { provider: 'yahoo', symbol: '^FTSE', name: 'FTSE 100', exchange: 'FTSE' },
  { provider: 'b3', symbol: 'IBOV', name: 'Ibovespa', exchange: 'B3' },
]
const performanceData: PerformanceData = {
  benchmark_symbol: '^GSPC',
  benchmark_provider: 'yahoo',
  method: 'twr',
  period: '1y',
  start_date: '2026-01-07',
  end_date: '2026-09-29',
  portfolio_return: 12.5,
  benchmark_return: 8.25,
  excess_return: 4.25,
  // The API is allowed to return metrics in a different order to selection.
  benchmarks: [
    {
      key: 'yahoo:^IXIC',
      symbol: '^IXIC',
      provider: 'yahoo',
      benchmark_return: 15.75,
      excess_return: -3.25,
      start_date: '2026-01-07',
    },
    {
      key: 'yahoo:^GSPC',
      symbol: '^GSPC',
      provider: 'yahoo',
      benchmark_return: 8.25,
      excess_return: 4.25,
      start_date: '2026-01-07',
    },
  ],
  points: [
    {
      date: '2026-01-07',
      portfolio: 0,
      benchmark: 0,
      benchmarks: { 'yahoo:^GSPC': 0, 'yahoo:^IXIC': 0 },
    },
    {
      date: '2026-09-29',
      portfolio: 12.5,
      benchmark: 8.25,
      benchmarks: { 'yahoo:^GSPC': 8.25, 'yahoo:^IXIC': 15.75 },
    },
  ],
}

const holdings = [
  { id: 'apple', group_id: 'brokerage', name: 'Apple', ticker: 'AAPL' },
  { id: 'cash', group_id: null, name: 'Cash reserve', ticker: null },
] as Asset[]
const wallets = [{ id: 'brokerage', name: 'Brokerage', color: '#6366f1' }] as AssetGroup[]

function renderPerformance(
  options: {
    mask?: (value: string) => string
    assetGroupIds?: string[] | null
    holdings?: Asset[]
    wallets?: AssetGroup[]
    inventory?: PerformanceInventory | null
    inventoryError?: boolean
    onRetryInventory?: () => void
    canWrite?: boolean
    canManage?: boolean
    queryClient?: ReturnType<typeof createTestQueryClient>
  } = {},
) {
  const queryClient = options.queryClient ?? createTestQueryClient()
  queryClient.setQueryDefaults(['asset-performance'], { retryDelay: 0 })
  const shownHoldings = options.holdings ?? holdings
  const shownWallets = options.wallets ?? wallets
  const element = (inventory: PerformanceInventory | null) => (
    <PortfolioPerformance
      workspaceId={workspaceId}
      assetGroupIds={options.assetGroupIds ?? null}
      holdings={shownHoldings}
      wallets={shownWallets}
      inventory={inventory}
      inventoryError={options.inventoryError}
      onRetryInventory={options.onRetryInventory}
      locale="en-US"
      dateLocale="en-US"
      mask={options.mask ?? ((value) => value)}
      canWrite={options.canWrite}
      canManage={options.canManage}
    />
  )
  const result = renderWithProviders(
    element(
      options.inventory !== undefined
        ? options.inventory
        : {
            walletIds: shownWallets.map((wallet) => wallet.id),
            assetIds: shownHoldings.map((holding) => holding.id),
          },
    ),
    { queryClient },
  )
  return {
    ...result,
    loadInventory: (inventory: PerformanceInventory) => result.rerender(element(inventory)),
  }
}

/** The return shown under the "Selected period" label. */
function selectedReturn() {
  const labelRow = screen.getByText('Selected period').closest('p')!.parentElement!
  return labelRow.nextElementSibling!.querySelector('[aria-live]')
}

/** Point at the chart. jsdom has no layout, so the chart gets a size first. */
function hoverChart(container: HTMLElement, clientX: number) {
  const chart = container.querySelector<HTMLElement>('.recharts-wrapper')!
  vi.spyOn(chart, 'getBoundingClientRect').mockReturnValue(
    DOMRect.fromRect({ width: 800, height: 300 }),
  )
  Object.defineProperty(chart, 'offsetWidth', { configurable: true, value: 800 })
  Object.defineProperty(chart, 'offsetHeight', { configurable: true, value: 300 })
  fireEvent.mouseMove(chart, { clientX, clientY: 150 })
}

describe('PortfolioPerformance', () => {
  beforeEach(async () => {
    vi.resetAllMocks()
    localStorage.clear()
    await i18n.changeLanguage('en')
    vi.mocked(assets.performance).mockResolvedValue(performanceData)
    vi.mocked(assets.benchmarkSearch).mockResolvedValue([benchmarks[4]])
    vi.mocked(assets.listCustomBenchmarks).mockResolvedValue([])
    vi.mocked(info.get).mockResolvedValue({ features: { agents: false } })
    authState.user = { preferences: {} }
    authState.updateUser = () => undefined
  })

  const costHoldings = [
    // Bought at 10, worth 30 now: +200% on cost, whatever the period shows.
    { ...holdings[0], currency: 'USD', total_invested: 10, gain_loss: 20, value_count: 1 },
    { ...holdings[1], currency: 'USD', total_invested: 100, gain_loss: -10, value_count: 1 },
  ] as Asset[]

  it('shows return on cost for the scope and each holding', async () => {
    const { user } = renderPerformance({ holdings: costHoldings })

    const heading = await screen.findByRole('heading', { name: /Return on cost/ })
    const section = heading.closest('div')!.parentElement!
    // (20 - 10) / (10 + 100)
    expect(within(section).getByTestId('return-on-cost-total')).toHaveTextContent('+9.09%')
    expect(
      within(heading).getByRole('button', {
        name: /^Profit over what was paid, since the first purchase/,
      }),
    ).toBeInTheDocument()

    await user.click(within(section).getByText('By holding (2)'))
    const rows = within(section).getAllByRole('listitem')
    expect(rows[0]).toHaveTextContent('Apple · AAPL')
    expect(rows[0]).toHaveTextContent('+200.00%')
    expect(rows[1]).toHaveTextContent('Cash reserve')
    expect(rows[1]).toHaveTextContent('-10.00%')
  })

  it('takes return on cost from the selected holdings only', async () => {
    writeLastSelection(workspaceId, {
      scope: 'custom',
      walletIds: [],
      assetIds: ['apple'],
      period: '5y',
      method: 'twr',
    })
    renderPerformance({ holdings: costHoldings })

    expect(await screen.findByTestId('return-on-cost-total')).toHaveTextContent('+200.00%')
    expect(screen.getByText('By holding (1)')).toBeInTheDocument()
  })

  it('gives each currency its own return on cost, never converted', async () => {
    renderPerformance({
      holdings: [costHoldings[0], { ...costHoldings[1], currency: 'EUR' }] as Asset[],
    })

    const totals = await screen.findAllByTestId('return-on-cost-total')
    expect(totals.map((total) => total.parentElement!.textContent)).toEqual([
      'EUR-10.00%',
      'USD+200.00%',
    ])
  })

  it('leaves out return on cost when no holding has a cost', async () => {
    renderPerformance()
    await screen.findByText('+12.50%')

    expect(screen.queryByRole('heading', { name: /Return on cost/ })).not.toBeInTheDocument()
  })

  it('says the headline return measures the period, not the price paid', async () => {
    renderPerformance()

    const help = await screen.findByRole('button', {
      name: /^The change in value within the selected period plus the income paid out, net of buys and sells\./,
    })
    expect(help.closest('p')).toHaveTextContent('Gross return in the period')
    fireEvent.click(help)
    expect(
      await screen.findByText(/the price paid before it is not counted\.$/, {
        selector: '[data-slot="popover-content"]',
      }),
    ).toBeInTheDocument()
  })

  it('says the returns include the income paid', async () => {
    renderPerformance()

    expect(
      await screen.findByText(
        'Returns include the dividends, interest and other income recorded on your holdings, before tax.',
      ),
    ).toBeInTheDocument()
  })

  it('asks for the whole history with the All period', async () => {
    const { user } = renderPerformance()
    const periods = await screen.findByRole('group', { name: 'Time period' })

    await user.click(within(periods).getByRole('button', { name: 'All' }))

    await waitFor(() =>
      expect(vi.mocked(assets.performance).mock.calls.at(-1)?.[1]).toBe('max'),
    )
    expect(within(periods).getByRole('button', { name: 'All' })).toHaveAttribute(
      'aria-pressed',
      'true',
    )
  })

  it('does not call the All period limited by valuations', async () => {
    vi.mocked(assets.performance).mockResolvedValue({
      ...performanceData,
      period: 'max',
      // The day before the first trade; the first valuation is the next day.
      start_date: '2023-09-28',
      risk: {
        start_date: '2023-09-29',
        observations: 36,
        annualized_return: 0.0712,
        annualized_volatility: 0.0805,
        max_drawdown: -0.041,
        current_drawdown: 0,
        sharpe: null,
        sortino: null,
        calmar: null,
      },
    })
    renderPerformance()

    await screen.findByRole('table', { name: 'Risk' })
    expect(screen.queryByText(/limited by available valuations/)).not.toBeInTheDocument()
  })

  it('masks return on cost in privacy mode', async () => {
    const mask = vi.fn(() => '••••')
    const { container, user } = renderPerformance({ holdings: costHoldings, mask })
    await user.click(await screen.findByText('By holding (2)'))

    for (const value of ['+9.09%', '+200.00%', '-10.00%']) {
      expect(mask).toHaveBeenCalledWith(value)
      expect(container).not.toHaveTextContent(value)
    }
    // A gain or loss colour would still tell the hidden result apart.
    const figures = [
      ...screen.getAllByTestId('return-on-cost-total'),
      ...screen.getAllByTestId('return-on-cost-holding'),
    ]
    expect(figures).toHaveLength(3)
    for (const figure of figures) {
      expect(figure.className).not.toMatch(/emerald|rose/)
    }
  })

  it('lets only an owner turn on trade import', async () => {
    vi.mocked(assets.tradeImport).mockResolvedValue({
      available: true,
      enabled: false,
      issues: [],
    })
    vi.mocked(assets.enableTradeImport).mockResolvedValue({
      available: true,
      enabled: true,
      issues: [],
    })
    const { user, unmount } = renderPerformance({ canManage: true })

    expect(
      await screen.findByText(/fills each connected holding's trade history/i),
    ).toHaveTextContent(/returns use these trades where they add up/i)
    await user.click(screen.getByRole('button', { name: 'Import trade history' }))

    // The request names the workspace it was clicked in.
    expect(assets.enableTradeImport).toHaveBeenCalledTimes(1)
    expect(assets.enableTradeImport).toHaveBeenCalledWith(workspaceId)
    expect(assets.tradeImport).toHaveBeenCalledWith(workspaceId)
    await waitFor(() => {
      expect(screen.queryByRole('button', { name: 'Import trade history' })).not.toBeInTheDocument()
    })
    unmount()

    renderPerformance()
    await screen.findByText('+12.50%')
    expect(assets.tradeImport).toHaveBeenCalledTimes(1)
    expect(screen.queryByRole('button', { name: 'Import trade history' })).not.toBeInTheDocument()
  })

  it('shows risk for the same observed window as the returns', async () => {
    vi.mocked(assets.performance).mockResolvedValue({
      ...performanceData,
      risk: {
        start_date: '2026-01-07',
        observations: 60,
        annualized_return: 0.125,
        annualized_volatility: 0.081,
        max_drawdown: -0.032,
        current_drawdown: -0.011,
        sharpe: 1.2,
        sortino: 1.8,
        calmar: 3.9,
      },
      benchmarks: performanceData.benchmarks.map((benchmark) =>
        benchmark.symbol === '^IXIC'
          ? {
              ...benchmark,
              risk: {
                start_date: '2026-01-07',
                observations: 60,
                annualized_return: 0.0425,
                annualized_volatility: 0.125,
                max_drawdown: -0.064,
                current_drawdown: -0.022,
                sharpe: null,
                sortino: null,
                calmar: null,
              },
            }
          : benchmark,
      ),
    })
    renderPerformance()

    const table = await screen.findByRole('table', { name: 'Risk' })
    expect(
      screen.getByText(
        'Observed from Jan 7, 2026 to Sep 29, 2026 (60 returns). The period is limited by available valuations; Sharpe, Sortino and Calmar need at least 60 returns.',
      ),
    ).toBeInTheDocument()
    expect(
      screen.getByText('Portfolio and benchmarks use the same observation dates.'),
    ).toBeInTheDocument()
    expect(within(table).getAllByRole('row')).toHaveLength(3)
    expect(
      within(within(table).getByRole('row', { name: /Portfolio/ }))
        .getAllByRole('cell')
        .map((cell) => cell.textContent),
    ).toEqual([
      'Portfolio',
      '60',
      '+12.50%',
      '8.10%',
      '-3.20%',
      '1.20',
      '1.80',
      '3.90',
    ])
    expect(
      within(within(table).getByRole('row', { name: /\^IXIC/ }))
        .getAllByRole('cell')
        .map((cell) => cell.textContent),
    ).toEqual(['^IXIC', '60', '+4.25%', '12.50%', '-6.40%', '—', '—', '—'])
  })

  it('explains each risk column with a hint that also opens on click', async () => {
    vi.mocked(assets.performance).mockResolvedValue({
      ...performanceData,
      risk: {
        start_date: '2026-01-07',
        observations: 60,
        annualized_return: 0.125,
        annualized_volatility: 0.081,
        max_drawdown: -0.032,
        current_drawdown: -0.011,
        sharpe: 1.2,
        sortino: 1.8,
        calmar: 3.9,
      },
    })
    renderPerformance()

    const table = await screen.findByRole('table', { name: 'Risk' })
    const volatility = within(table).getByRole('button', {
      name: 'How much the value swings, per year. Higher means a bumpier ride.',
    })
    // Sharpe, Sortino and Calmar say when they appear.
    expect(
      within(table).getAllByRole('button', {
        name: /Shows — until there (are 60 returns|is a year of history and 60 returns)(, or when there (were no down days|was no drawdown))?\.$/,
      }),
    ).toHaveLength(3)
    expect(
      within(table).getByRole('button', {
        name: 'The return as a yearly rate. Shows — until there is a year of history.',
      }),
    ).toBeInTheDocument()
    // 7 columns after the series name each carry one.
    expect(within(table).getAllByRole('button')).toHaveLength(7)

    // Hover shows the same text as a styled hint (the Hint wrapper).
    await userEvent.setup().hover(volatility)
    expect(await screen.findByRole('tooltip')).toHaveTextContent(
      'How much the value swings, per year. Higher means a bumpier ride.',
    )

    // Touch has no hover, so the same text opens as a popover.
    fireEvent.click(volatility)
    expect(
      await screen.findByText('How much the value swings, per year. Higher means a bumpier ride.', {
        selector: '[data-slot="popover-content"]',
      }),
    ).toBeInTheDocument()
  })

  it('shows when valuation coverage starts after the requested period', async () => {
    vi.mocked(assets.performance).mockResolvedValue({
      ...performanceData,
      start_date: '2026-01-01',
      points: [
        {
          date: '2026-01-01',
          portfolio: 0,
          benchmark: null,
          benchmarks: {},
        },
        ...performanceData.points,
      ],
      valuation_start_date: '2026-01-07',
    })
    renderPerformance()

    expect(
      await screen.findByText(
        'Valuations are observed from Jan 7, 2026. Earlier portfolio values may be incomplete.',
      ),
    ).toBeInTheDocument()
  })

  it('does not warn when valuations cover the requested period', async () => {
    vi.mocked(assets.performance).mockResolvedValue({
      ...performanceData,
      valuation_start_date: performanceData.start_date,
    })
    renderPerformance()

    await screen.findByText('+12.50%')
    expect(
      screen.queryByText(/Valuations are observed from/),
    ).not.toBeInTheDocument()
  })

  it('keeps volatility and drawdown but omits ratios on a short risk window', async () => {
    vi.mocked(assets.performance).mockResolvedValue({
      ...performanceData,
      risk: {
        start_date: '2026-08-27',
        observations: 24,
        annualized_return: 0.08,
        annualized_volatility: 0.052625,
        max_drawdown: -0.017073,
        current_drawdown: -0.013396,
        sharpe: null,
        sortino: null,
        calmar: null,
      },
    })
    renderPerformance()

    const table = await screen.findByRole('table', { name: 'Risk' })
    expect(
      screen.getByText(
        'Observed from Aug 27, 2026 to Sep 29, 2026 (24 returns). The period is limited by available valuations; Sharpe, Sortino and Calmar need at least 60 returns.',
      ),
    ).toBeInTheDocument()
    expect(
      within(within(table).getByRole('row', { name: /Portfolio/ }))
        .getAllByRole('cell')
        .map((cell) => cell.textContent),
    ).toEqual(['Portfolio', '24', '+8.00%', '5.26%', '-1.71%', '—', '—', '—'])
  })

  it('only says valuations limit the window when it starts after the requested period', async () => {
    vi.mocked(assets.performance).mockResolvedValue({
      ...performanceData,
      period: '3y',
      start_date: '2023-09-29',
      risk: {
        // The full three years up to the end date: nothing cut it short.
        start_date: '2023-09-29',
        observations: 36,
        annualized_return: 0.0712,
        annualized_volatility: 0.0805,
        max_drawdown: -0.041,
        current_drawdown: 0,
        sharpe: null,
        sortino: null,
        calmar: null,
      },
    })
    renderPerformance()

    const table = await screen.findByRole('table', { name: 'Risk' })
    expect(
      screen.getByText(
        'Observed from Sep 29, 2023 to Sep 29, 2026 (36 returns). Sharpe, Sortino and Calmar need at least 60 returns.',
      ),
    ).toBeInTheDocument()
    expect(screen.queryByText(/limited by available valuations/)).not.toBeInTheDocument()
    expect(
      within(within(table).getByRole('row', { name: /Portfolio/ }))
        .getAllByRole('cell')
        .map((cell) => cell.textContent),
    ).toEqual(['Portfolio', '36', '+7.12%', '8.05%', '-4.10%', '—', '—', '—'])
  })

  it('hides retained risk data when the custom selection is empty', async () => {
    vi.mocked(assets.performance).mockResolvedValue({
      ...performanceData,
      risk: {
        start_date: '2026-01-07',
        observations: 60,
        annualized_return: 12.5,
        annualized_volatility: 0.081,
        max_drawdown: -0.032,
        current_drawdown: -0.011,
        sharpe: 1.2,
        sortino: 1.8,
        calmar: 3.9,
      },
    })
    const { user } = renderPerformance()
    expect(await screen.findByRole('table', { name: 'Risk' })).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: /Entire portfolio/ }))
    await user.click(
      within(screen.getByRole('dialog', { name: 'Portfolio scope' })).getByRole('button', {
        name: 'Wallets or assets',
      }),
    )

    expect(screen.getByRole('status')).toHaveTextContent('Select at least one wallet or asset')
    expect(screen.queryByRole('table', { name: 'Risk' })).not.toBeInTheDocument()
  })

  it('labels benchmark-only risk with that benchmark observation window', async () => {
    vi.mocked(assets.performance).mockResolvedValue({
      ...performanceData,
      risk: null,
      benchmarks: performanceData.benchmarks.map((benchmark) =>
        benchmark.symbol === '^IXIC'
          ? {
              ...benchmark,
              risk: {
                start_date: '2026-08-27',
                observations: 24,
                annualized_return: 0.18,
                annualized_volatility: 0.125,
                max_drawdown: -0.064,
                current_drawdown: -0.022,
                sharpe: null,
                sortino: null,
                calmar: null,
              },
            }
          : benchmark,
      ),
    })
    renderPerformance()

    const table = await screen.findByRole('table', { name: 'Risk' })
    expect(within(table).queryByText('Portfolio')).not.toBeInTheDocument()
    expect(
      within(within(table).getByRole('row', { name: /\^IXIC/ }))
        .getAllByRole('cell')
        .map((cell) => cell.textContent),
    ).toEqual(['^IXIC', '24', '+18.00%', '12.50%', '-6.40%', '—', '—', '—'])
    expect(
      screen.getByText(
        'Observed from Aug 27, 2026 to Sep 29, 2026 (24 returns). The period is limited by available valuations; Sharpe, Sortino and Calmar need at least 60 returns.',
      ),
    ).toBeInTheDocument()
  })

  it('lists holdings whose trades could not be imported and retries their connections', async () => {
    const issue = (
      connection_id: string,
      asset_id: string,
      name: string,
      status: 'incomplete' | 'no_history',
    ) => ({ connection_id, asset_id, name, ticker: null, status })
    vi.mocked(assets.tradeImport)
      .mockResolvedValueOnce({
        available: true,
        enabled: true,
        issues: [
          issue('connection-a', 'asset-a', 'Carbon Fund', 'incomplete'),
          issue('connection-b', 'asset-b', 'Global ETF', 'no_history'),
          issue('connection-a', 'asset-c', 'World ETF', 'no_history'),
        ],
      })
      .mockResolvedValue({ available: true, enabled: true, issues: [] })
    vi.mocked(connections.sync).mockResolvedValue({ sync_outcome: 'refreshed' } as never)
    const { user } = renderPerformance({ canManage: true })

    expect(await screen.findByText('Carbon Fund')).toBeInTheDocument()
    expect(screen.getByText('Global ETF').parentElement).toHaveTextContent(
      'Global ETF · No history from the bank',
    )
    expect(screen.getByText('Carbon Fund').parentElement).toHaveTextContent(
      'Carbon Fund · Incomplete history',
    )

    await user.click(screen.getByRole('button', { name: 'Try again' }))

    // Each affected connection is synced once, asking for the histories again.
    await waitFor(() => {
      expect(vi.mocked(connections.sync).mock.calls).toEqual([
        ['connection-a', { retryTradeImport: true, workspaceId }],
        ['connection-b', { retryTradeImport: true, workspaceId }],
      ])
    })
    await waitFor(() => {
      expect(screen.queryByText('Carbon Fund')).not.toBeInTheDocument()
    })
  })

  it('reports a trade-import retry that only partly synced as partial, not done', async () => {
    vi.mocked(assets.tradeImport).mockResolvedValue({
      available: true,
      enabled: true,
      issues: [
        {
          connection_id: 'connection-a',
          asset_id: 'asset-a',
          name: 'Carbon Fund',
          ticker: null,
          status: 'incomplete',
        },
      ],
    })
    vi.mocked(connections.sync).mockResolvedValue({ sync_outcome: 'partial' } as never)
    const { user } = renderPerformance({ canManage: true })

    await screen.findByText('Carbon Fund')
    await user.click(screen.getByRole('button', { name: 'Try again' }))

    await waitFor(() => expect(toastMock.warning).toHaveBeenCalledTimes(1))
    expect(toastMock.warning).toHaveBeenCalledWith(i18n.t('accounts.syncPartial'))
    expect(toastMock.success).not.toHaveBeenCalled()
    // The issue list is asked for again, so what still needs attention shows.
    await waitFor(() => expect(assets.tradeImport).toHaveBeenCalledTimes(2))
  })

  it('warns of a timeout when a trade-import retry returns 504', async () => {
    vi.mocked(assets.tradeImport).mockResolvedValue({
      available: true,
      enabled: true,
      issues: [
        {
          connection_id: 'connection-a',
          asset_id: 'asset-a',
          name: 'Carbon Fund',
          ticker: null,
          status: 'incomplete',
        },
      ],
    })
    vi.mocked(connections.sync).mockRejectedValue(
      Object.assign(new Error('Request failed with status code 504'), {
        isAxiosError: true,
        response: { status: 504, data: '<html>504 Gateway Time-out</html>' },
      }),
    )
    const { user } = renderPerformance({ canManage: true })

    await screen.findByText('Carbon Fund')
    await user.click(screen.getByRole('button', { name: 'Try again' }))

    await waitFor(() => expect(toastMock.warning).toHaveBeenCalledWith(i18n.t('accounts.syncTimedOut')))
    expect(toastMock.error).not.toHaveBeenCalled()
    expect(toastMock.success).not.toHaveBeenCalled()
  })

  it('does not list import problems to someone who cannot manage the workspace', async () => {
    renderPerformance()
    await screen.findByText('+12.50%')

    expect(assets.tradeImport).not.toHaveBeenCalled()
    expect(screen.queryByRole('button', { name: 'Try again' })).not.toBeInTheDocument()
  })

  it('hides benchmark comparison when the server has it disabled', async () => {
    // /info answers after the component mounts: nothing may be requested
    // with the stored benchmarks while it is loading.
    let answerInfo!: (value: Awaited<ReturnType<typeof info.get>>) => void
    vi.mocked(info.get).mockReturnValue(
      new Promise((resolve) => {
        answerInfo = resolve
      }),
    )
    writeBenchmarkSelections(workspaceId, benchmarks.slice(0, 2))
    const { user } = renderPerformance()
    expect(screen.getByRole('status', { name: 'Loading...' })).toBeInTheDocument()
    await waitFor(() => expect(info.get).toHaveBeenCalled())
    expect(assets.performance).not.toHaveBeenCalled()

    await act(async () => {
      answerInfo({ features: { agents: false, performance_benchmarks: false } })
    })
    await screen.findByText('+12.50%')

    expect(assets.performance).toHaveBeenCalled()
    for (const call of vi.mocked(assets.performance).mock.calls) expect(call[0]).toEqual([])
    expect(screen.queryByRole('button', { name: /Compare/ })).not.toBeInTheDocument()
    expect(screen.queryByRole('complementary', { name: 'Benchmarks' })).not.toBeInTheDocument()
    // The stored choice survives, so re-enabling brings it back.
    expect(readBenchmarkSelections(workspaceId)).toHaveLength(2)

    // The money-weighted note about indices needs benchmarks to make sense.
    const methods = screen.getByRole('group', { name: 'Return method' })
    await user.click(within(methods).getByRole('button', { name: 'Money-weighted' }))
    await screen.findByText(/How fast your money grew/)
    expect(screen.queryByText(/as if you put in and took out the same money/)).not.toBeInTheDocument()
  })

  it('reveals matching holdings while preserving wallet expansion and selection', async () => {
    writeLastSelection(workspaceId, {
      scope: 'custom',
      walletIds: [],
      assetIds: [],
      period: '1y',
      method: 'twr',
    })
    const { user } = renderPerformance({
      wallets: [{ ...wallets[0], name: 'Ações' }],
      holdings: [holdings[0], { ...holdings[1], name: 'Réserve' }],
    })

    expect(screen.getByRole('status')).toHaveTextContent('Select at least one wallet or asset')
    expect(assets.performance).not.toHaveBeenCalled()
    await user.click(screen.getByRole('button', { name: 'Select wallets and assets' }))

    const scope = screen.getByRole('dialog', { name: 'Portfolio scope' })
    const picker = within(scope)
    const toggle = picker.getByRole('button', { name: 'Ações' })
    await user.click(toggle)
    expect(toggle).toHaveAttribute('aria-expanded', 'false')
    expect(picker.queryByText(/Apple/)).toBeNull()
    const search = picker.getByRole('searchbox')
    await user.type(search, 'aApL')
    expect(picker.queryByText('Réserve')).toBeNull()
    await user.click(picker.getByRole('checkbox', { name: /Apple/ }))
    await user.click(picker.getByRole('button', { name: 'Clear search' }))
    expect(search).toHaveValue('')
    expect(search).toHaveFocus()
    expect(picker.queryByRole('button', { name: 'Clear search' })).toBeNull()
    expect(picker.queryByText(/Apple/)).toBeNull()
    await user.type(search, 'acoes')
    expect(picker.getByRole('checkbox', { name: /Apple/ })).toBeChecked()
    await user.type(search, 'xyz')
    expect(picker.getByText('No results')).toBeInTheDocument()
    await user.clear(search)
    await user.type(search, 'reserve')
    expect(picker.queryByText('Ações')).toBeNull()
    expect(picker.getByText('Réserve')).toBeInTheDocument()
  })

  it('clears wallets and individual assets even when search hides a selection', async () => {
    writeLastSelection(workspaceId, {
      scope: 'custom',
      walletIds: [],
      assetIds: [],
      period: '1y',
      method: 'twr',
    })
    const { user } = renderPerformance()
    await user.click(screen.getByRole('button', { name: 'Select wallets and assets' }))
    const picker = within(screen.getByRole('dialog', { name: 'Portfolio scope' }))
    const clear = picker.getByRole('button', { name: 'Clear selection' })
    expect(clear).toBeDisabled()
    await user.click(picker.getByRole('checkbox', { name: 'Brokerage' }))
    await user.click(picker.getByRole('checkbox', { name: 'Cash reserve' }))
    const search = picker.getByRole('searchbox')
    await user.type(search, 'cash')
    await user.click(clear)
    expect(search).toHaveValue('cash')
    expect(clear).toBeDisabled()
    expect(picker.getByRole('checkbox', { name: 'Cash reserve' })).not.toBeChecked()
    await user.clear(search)
    expect(picker.getByRole('checkbox', { name: 'Brokerage' })).not.toBeChecked()
    expect(picker.getByRole('checkbox', { name: /Apple/ })).toBeEnabled()
    expect(screen.getByRole('status')).toHaveTextContent('Select at least one wallet or asset')
  })

  it('makes an empty custom selection actionable and includes wallet children without counting them twice', async () => {
    writeLastSelection(workspaceId, {
      scope: 'custom',
      walletIds: [],
      assetIds: [],
      period: '1y',
      method: 'twr',
    })
    const { user } = renderPerformance()

    expect(screen.getByRole('status')).toHaveTextContent('Select at least one wallet or asset')
    expect(assets.performance).not.toHaveBeenCalled()
    await user.click(screen.getByRole('button', { name: 'Select wallets and assets' }))

    const scope = screen.getByRole('dialog', { name: 'Portfolio scope' })
    const apple = within(scope).getByRole('checkbox', { name: 'Apple · AAPL' })
    const brokerage = within(scope).getByRole('checkbox', {
      name: 'Brokerage',
    })
    await user.click(apple)
    await waitFor(() =>
      expect(assets.performance).toHaveBeenLastCalledWith([], '1y', null, [], ['apple'], workspaceId, 'twr'),
    )

    await user.click(brokerage)
    expect(apple).toBeChecked()
    expect(apple).toBeDisabled()
    await waitFor(() =>
      expect(assets.performance).toHaveBeenLastCalledWith([], '1y', null, ['brokerage'], [], workspaceId, 'twr'),
    )
    expect(within(scope).getByText('1 selected')).toBeInTheDocument()

    await user.click(within(scope).getByRole('checkbox', { name: 'Cash reserve' }))
    await waitFor(() =>
      expect(assets.performance).toHaveBeenLastCalledWith([], '1y', null, ['brokerage'], ['cash'], workspaceId, 'twr'),
    )
    await user.click(brokerage)
    expect(apple).not.toBeChecked()
    expect(apple).toBeEnabled()
    await waitFor(() =>
      expect(assets.performance).toHaveBeenLastCalledWith([], '1y', null, [], ['cash'], workspaceId, 'twr'),
    )
  })

  it('lets a sold holding be measured on its own', async () => {
    writeLastSelection(workspaceId, {
      scope: 'custom',
      walletIds: [],
      assetIds: [],
      period: '1y',
      method: 'twr',
    })
    const sold = {
      id: 'tesla',
      group_id: 'brokerage',
      name: 'Tesla',
      ticker: 'TSLA',
      sell_date: '2026-08-01',
      is_sold: true,
    } as Asset
    const { user } = renderPerformance({ holdings: [...holdings, sold] })

    await user.click(screen.getByRole('button', { name: 'Select wallets and assets' }))
    const scope = screen.getByRole('dialog', { name: 'Portfolio scope' })
    await user.click(within(scope).getByRole('checkbox', { name: 'Tesla · TSLA · Sold' }))
    await waitFor(() =>
      expect(assets.performance).toHaveBeenLastCalledWith([], '1y', null, [], ['tesla'], workspaceId, 'twr'),
    )
  })

  it('wraps the period buttons four to a row on a phone, each a 44 px target, seven in a row from sm up', async () => {
    renderPerformance()
    await screen.findByText('+12.50%')
    const group = screen.getByRole('group', { name: 'Time period' })
    // Seven in a 320 px row were 29 px each, and "YTD" or "Tudo" ran out of
    // their button. jsdom applies no media queries, so this checks the classes
    // that decide it; a 320 px render was checked in a browser.
    expect(group).toHaveClass('flex', 'flex-wrap', 'sm:grid', 'sm:grid-cols-7')
    expect(group).not.toHaveClass('grid-cols-7')
    for (const button of within(group).getAllByRole('button')) {
      expect(button).toHaveClass('grow', 'basis-[calc(25%-0.25rem)]', 'max-sm:whitespace-nowrap', 'min-h-11', 'sm:min-h-9')
      // From sm up the seven share a row, so a long label wraps inside its button.
      expect(button).not.toHaveClass('whitespace-nowrap')
    }
  })

  it('puts the return method buttons on two rows on a phone when a label does not fit half the row', async () => {
    renderPerformance()
    await screen.findByText('+12.50%')
    const group = screen.getByRole('group', { name: 'Return method' })
    // At 390 px in pt-BR "Ponderado pelo dinheiro" ran out of its half of a
    // two-column grid. jsdom applies no media queries, so this checks the
    // classes that decide it: the toggle takes its own row on a phone and the
    // buttons wrap instead of squeezing.
    expect(group).toHaveClass('flex', 'flex-wrap', 'sm:grid', 'sm:grid-cols-2', 'sm:h-10')
    expect(group).not.toHaveClass('grid-cols-2')
    expect(group).not.toHaveClass('h-10')
    expect(group.parentElement).toHaveClass('basis-full', 'sm:basis-auto')
    for (const button of within(group).getAllByRole('button')) {
      expect(button).toHaveClass('grow', 'basis-[calc(50%-0.125rem)]', 'whitespace-nowrap', 'min-h-11', 'sm:min-h-0')
    }
  })

  it('talks about comparing in the method notes only while a benchmark is chosen', async () => {
    const { user } = renderPerformance()
    await screen.findByText('+12.50%')
    expect(screen.getByText('Use it to see if you picked good investments.')).toBeInTheDocument()
    expect(screen.queryByText(/compare with a benchmark/)).not.toBeInTheDocument()

    const methods = screen.getByRole('group', { name: 'Return method' })
    await user.click(within(methods).getByRole('button', { name: 'Money-weighted' }))
    await screen.findByText(/How fast your money grew/)
    expect(screen.queryByText(/Anything you compare with is measured/)).not.toBeInTheDocument()
  })

  it('names the benchmark in the time-weighted note and keeps the money-weighted comparison note with a benchmark chosen', async () => {
    writeBenchmarkSelections(workspaceId, benchmarks.slice(0, 1))
    const { user } = renderPerformance()
    await screen.findByText('+12.50%')
    expect(
      screen.getByText('Use it to see if you picked good investments, or to compare with a benchmark.'),
    ).toBeInTheDocument()

    const methods = screen.getByRole('group', { name: 'Return method' })
    await user.click(within(methods).getByRole('button', { name: 'Money-weighted' }))
    await screen.findByText(/How fast your money grew/)
    expect(screen.getByText(/Anything you compare with is measured/)).toBeInTheDocument()
  })

  it('labels the chart line with the same period return as the headline', async () => {
    renderPerformance()
    await screen.findByText('+12.50%')
    expect(screen.queryByText('Gross portfolio return')).not.toBeInTheDocument()
    expect(screen.getAllByText('Gross return in the period').length).toBeGreaterThanOrEqual(2)
  })

  it('updates the period by keyboard, preserves the collection filter, and remembers the choice', async () => {
    const { user } = renderPerformance({
      assetGroupIds: ['wallet-z', 'wallet-a'],
    })
    await screen.findByText('+12.50%')
    expect(screen.getByRole('button', { name: '1Y' })).toHaveAttribute('aria-pressed', 'true')

    const period = within(screen.getByRole('group', { name: 'Time period' })).getByRole('button', {
      name: '3M',
    })
    period.focus()
    await user.keyboard('{Enter}')

    await waitFor(() =>
      expect(assets.performance).toHaveBeenLastCalledWith(
        [],
        '3m',
        ['wallet-a', 'wallet-z'],
        undefined,
        undefined,
        workspaceId,
        'twr',
      ),
    )
    expect(period).toHaveAttribute('aria-pressed', 'true')
    expect(screen.getByRole('button', { name: '1Y' })).toHaveAttribute('aria-pressed', 'false')
    expect(readLastSelection(workspaceId)?.period).toBe('3m')
  })

  it('switches to the money-weighted return and remembers it', async () => {
    const { user } = renderPerformance()
    await screen.findByText('+12.50%')
    const methods = screen.getByRole('group', { name: 'Return method' })
    expect(within(methods).getByRole('button', { name: 'Time-weighted' })).toHaveAttribute(
      'aria-pressed',
      'true',
    )
    expect(screen.getByText(/Use it to see if you picked good investments/)).toBeInTheDocument()

    await user.click(within(methods).getByRole('button', { name: 'Money-weighted' }))
    await waitFor(() =>
      expect(assets.performance).toHaveBeenLastCalledWith(
        [],
        '1y',
        null,
        undefined,
        undefined,
        workspaceId,
        'mwr',
      ),
    )
    expect(within(methods).getByRole('button', { name: 'Money-weighted' })).toHaveAttribute(
      'aria-pressed',
      'true',
    )
    expect(readLastSelection(workspaceId)?.method).toBe('mwr')
    expect(screen.getByText(/How fast your money grew/)).toBeInTheDocument()
    expect(screen.getByText(/how you really did, timing included/)).toBeInTheDocument()
  })

  it('supports keyboard benchmark selection and removal at the five-benchmark limit', async () => {
    writeBenchmarkSelections(workspaceId, benchmarks.slice(0, 4))
    const { user } = renderPerformance()
    await screen.findByText('+12.50%')

    screen.getByRole('button', { name: /^Compare\s*4$/ }).focus()
    await user.keyboard('{Enter}')
    const dialog = screen.getByRole('dialog', { name: 'Benchmarks' })
    const search = within(dialog).getByRole('textbox', {
      name: 'Search an index, ETF, stock or crypto by name or symbol…',
    })
    expect(search).toHaveFocus()
    await user.type(search, 'Ibov')
    const result = await within(dialog).findByRole('button', {
      name: /Ibovespa\s*IBOV · B3/,
    })
    await user.tab()
    for (let index = 0; document.activeElement !== result && index < 7; index += 1) await user.tab()
    expect(result).toHaveFocus()
    await user.keyboard('{Enter}')

    expect(
      within(dialog).getByText('Up to five benchmarks can be compared at once.'),
    ).toBeInTheDocument()
    expect(within(dialog).queryByRole('textbox')).not.toBeInTheDocument()
    expect(readBenchmarkSelections(workspaceId)).toEqual(benchmarks)
    await waitFor(() =>
      expect(assets.performance).toHaveBeenLastCalledWith(
        benchmarks,
        '1y',
        null,
        undefined,
        undefined,
        workspaceId,
        'twr',
      ),
    )

    const remove = within(dialog).getByRole('button', {
      name: 'Remove Ibovespa',
    })
    remove.focus()
    await user.keyboard('{Enter}')
    expect(within(dialog).getByRole('textbox')).toBeInTheDocument()
    expect(readBenchmarkSelections(workspaceId)).toEqual(benchmarks.slice(0, 4))
    await user.keyboard('{Escape}')
    expect(screen.queryByRole('dialog', { name: 'Benchmarks' })).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: /^Compare\s*4$/ })).toHaveFocus()
  })

  it('shows actual coverage dates and matches each benchmark to its own return and excess', async () => {
    writeBenchmarkSelections(workspaceId, benchmarks.slice(0, 2))
    const { container } = renderPerformance()
    await screen.findByText('+12.50%')

    const dates = Array.from(container.querySelectorAll('time'))
    expect(dates.map((date) => date.dateTime)).toEqual(['2026-01-07', '2026-09-29'])
    expect(dates.map((date) => date.textContent)).toEqual(['Jan 7, 2026', 'Sep 29, 2026'])

    const comparisons = screen.getByRole('complementary', {
      name: 'Benchmarks',
    })
    const sp500Card = within(comparisons).getByText('+8.25%').parentElement!
    expect(within(sp500Card).getByText('S&P 500')).toBeInTheDocument()
    expect(within(sp500Card).getByText('+4.25 pp')).toBeInTheDocument()
    const nasdaqCard = within(comparisons).getByText('+15.75%').parentElement!
    expect(within(nasdaqCard).getByText('Nasdaq Composite')).toBeInTheDocument()
    expect(within(nasdaqCard).getByText('-3.25 pp')).toBeInTheDocument()
  })

  it('masks portfolio, benchmark, excess, and chart-axis returns in privacy mode', async () => {
    writeBenchmarkSelections(workspaceId, benchmarks.slice(0, 2))
    const mask = vi.fn(() => '••••')
    const { container } = renderPerformance({ mask })
    await screen.findByRole('complementary', { name: 'Benchmarks' })

    expect(screen.getAllByText('••••').length).toBeGreaterThanOrEqual(5)
    for (const value of ['+12.50%', '+8.25%', '+15.75%', '+4.25 pp', '-3.25 pp']) {
      expect(mask).toHaveBeenCalledWith(value)
      expect(container).not.toHaveTextContent(value)
    }
    await waitFor(() => {
      const ticks = container.querySelectorAll(
        '.recharts-yAxis-tick-labels .recharts-cartesian-axis-tick-value',
      )
      expect(ticks.length).toBeGreaterThan(0)
      for (const tick of ticks) expect(tick).toHaveTextContent('••••')
    })
  })

  it('gives a chart that moves less than 1% distinct axis labels', async () => {
    vi.mocked(assets.performance).mockResolvedValue({
      ...performanceData,
      portfolio_return: 0.5,
      points: [
        { date: '2026-01-07', portfolio: 0, benchmark: 0, benchmarks: {} },
        { date: '2026-09-29', portfolio: 0.5, benchmark: 0, benchmarks: {} },
      ],
    })
    const { container } = renderPerformance()

    await waitFor(() => {
      const labels = [
        ...container.querySelectorAll(
          '.recharts-yAxis-tick-labels .recharts-cartesian-axis-tick-value',
        ),
      ].map((tick) => tick.textContent)
      expect(labels.length).toBeGreaterThan(2)
      expect(new Set(labels).size).toBe(labels.length)
    })
  })

  it('shows a dash in the tooltip where an index has no value, not 0%', async () => {
    writeBenchmarkSelections(workspaceId, benchmarks.slice(0, 1))
    vi.mocked(assets.performance).mockResolvedValue({
      ...performanceData,
      points: [
        // The index's history starts after the period does.
        { date: '2026-01-07', portfolio: 0, benchmark: 0, benchmarks: {} },
        performanceData.points[1],
      ],
    })
    const { container } = renderPerformance()
    await waitFor(() => expect(container.querySelector('.recharts-line')).toBeInTheDocument())

    hoverChart(container, 90)

    const tooltip = await waitFor(() => {
      const content = container.querySelector<HTMLElement>('.recharts-tooltip-wrapper')
      expect(content).toHaveTextContent('Jan 7, 2026')
      return content!
    })
    expect(within(tooltip).getByText('S&P 500').nextElementSibling).toHaveTextContent('—')
  })

  it('offers a retry after a failed request and recovers without resetting the controls', async () => {
    vi.mocked(assets.performance).mockRejectedValue({
      response: {
        data: { detail: 'Historical prices are temporarily unavailable.' },
      },
    })
    const { user } = renderPerformance()
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Historical prices are temporarily unavailable.',
    )

    vi.mocked(assets.performance).mockResolvedValue(performanceData)
    await user.click(screen.getByRole('button', { name: 'Retry' }))

    expect(await screen.findByText('+12.50%')).toBeInTheDocument()
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: '1Y' })).toHaveAttribute('aria-pressed', 'true')
  })

  it('keeps the last figure and chart when a background refresh fails', async () => {
    const { container, queryClient } = renderPerformance()
    expect(await screen.findByText('+12.50%')).toBeInTheDocument()
    vi.mocked(assets.performance).mockRejectedValue({ response: { status: 500 } })

    await act(() => queryClient.refetchQueries({ queryKey: ['asset-performance'] }))

    expect(await screen.findByRole('alert')).toHaveTextContent('Could not load performance')
    expect(screen.getByText('+12.50%')).toBeInTheDocument()
    expect(container.querySelector('.recharts-wrapper')).not.toBeNull()
  })

  it('offers a retry when a refresh fails over a result with no figures', async () => {
    vi.mocked(assets.performance).mockResolvedValue({ ...performanceData, points: [], portfolio_return: null })
    const { queryClient } = renderPerformance()
    expect(await screen.findByText(/not enough portfolio history/i)).toBeInTheDocument()
    vi.mocked(assets.performance).mockRejectedValue({ response: { status: 500 } })

    await act(() => queryClient.refetchQueries({ queryKey: ['asset-performance'] }))

    expect(await screen.findByText('Could not load performance data.')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Retry' })).toBeInTheDocument()
  })

  it('keeps the last figure, not a skeleton, while a new period loads', async () => {
    const { user } = renderPerformance()
    expect(await screen.findByText('+12.50%')).toBeInTheDocument()
    let resolve!: (value: typeof performanceData) => void
    vi.mocked(assets.performance).mockReturnValue(new Promise((done) => (resolve = done)))

    await user.click(screen.getByRole('button', { name: '3M' }))

    expect(screen.getByText('+12.50%')).toBeInTheDocument()
    expect(screen.queryByRole('status', { name: 'Loading...' })).not.toBeInTheDocument()
    await act(async () => resolve({ ...performanceData, portfolio_return: 3 }))
    expect(await screen.findByText('+3.00%')).toBeInTheDocument()
  })

  it.each([
    ['unavailable', 'Error at the data source. Try again.'],
    ['rate_limited', 'The data source is limiting requests. Try again later.'],
    ['no_data', 'The data source returned no history for this period.'],
  ] as const)(
    'keeps portfolio and healthy comparisons visible for a %s source and supports retry',
    async (sourceError, message) => {
      writeBenchmarkSelections(workspaceId, benchmarks.slice(0, 2))
      vi.mocked(assets.performance).mockResolvedValue({
        ...performanceData,
        benchmark_return: null,
        excess_return: null,
        benchmarks: performanceData.benchmarks.map((metric) =>
          metric.key === 'yahoo:^GSPC'
            ? {
                ...metric,
                benchmark_return: null,
                excess_return: null,
                source_error: sourceError,
              }
            : metric,
        ),
        points: performanceData.points.map((point) => ({
          ...point,
          benchmark: 0,
          benchmarks: { 'yahoo:^IXIC': point.benchmarks['yahoo:^IXIC'] },
        })),
      })
      const { user, container } = renderPerformance()
      expect(await screen.findByRole('alert')).toHaveTextContent(message)
      expect(screen.getByText('+12.50%')).toBeInTheDocument()
      expect(screen.getByText('+15.75%')).toBeInTheDocument()
      expect(screen.queryByText('+8.25%')).not.toBeInTheDocument()
      expect(screen.queryByText('+4.25 pp')).not.toBeInTheDocument()
      await waitFor(() => expect(container.querySelectorAll('.recharts-line')).toHaveLength(1))

      vi.mocked(assets.performance).mockResolvedValue(performanceData)
      await user.click(screen.getByRole('button', { name: 'Retry S&P 500' }))
      expect(await screen.findByText('+8.25%')).toBeInTheDocument()
      expect(screen.queryByRole('alert')).not.toBeInTheDocument()
      expect(readBenchmarkSelections(workspaceId)).toEqual(benchmarks.slice(0, 2))
      await waitFor(() => expect(container.querySelectorAll('.recharts-line')).toHaveLength(2))
    },
  )

  it('keeps the portfolio chart visible when every benchmark source fails', async () => {
    writeBenchmarkSelections(workspaceId, benchmarks.slice(0, 2))
    vi.mocked(assets.performance).mockResolvedValue({
      ...performanceData,
      benchmark_return: null,
      excess_return: null,
      benchmarks: performanceData.benchmarks.map((metric) => ({
        ...metric,
        benchmark_return: null,
        excess_return: null,
        source_error: 'unavailable',
      })),
      points: performanceData.points.map((point) => ({
        ...point,
        benchmark: 0,
        benchmarks: {},
      })),
    })
    const { container } = renderPerformance()
    expect(await screen.findByText('+12.50%')).toBeInTheDocument()
    expect(screen.getAllByRole('alert')).toHaveLength(2)
    expect(screen.getAllByText('Error at the data source. Try again.')).toHaveLength(2)
    expect(container.querySelectorAll('.recharts-line')).toHaveLength(0)
    await waitFor(() => expect(container.querySelector('.recharts-area-curve')).toBeInTheDocument())
  })
  it('labels the periods in the current language', async () => {
    await i18n.changeLanguage('pt-BR')
    renderPerformance()
    const periods = screen.getByRole('group', { name: 'Período' })
    expect(within(periods).getAllByRole('button').map((button) => button.textContent)).toEqual([
      '3M',
      '6M',
      'YTD',
      '1A',
      '3A',
      '5A',
      'Tudo',
    ])
  })

  it('keeps saved-view members the collection hides, drops deleted ones, and saves onto fresh preferences', async () => {
    const view = {
      id: 'view-1',
      name: 'Long term',
      wallet_ids: ['brokerage', 'hidden-wallet', 'deleted-wallet'],
      asset_ids: ['cash', 'archived-asset', 'deleted-asset'],
    }
    authState.user = { preferences: { performance_views: { [workspaceId]: [view] } } }
    // Another tab has since saved a setting and a second view.
    const otherTabView = { id: 'view-2', name: 'Other tab', wallet_ids: ['brokerage'], asset_ids: [] }
    vi.mocked(auth.me).mockResolvedValue({
      preferences: {
        language: 'en',
        performance_views: { [workspaceId]: [view, otherTabView], 'other-workspace': [] },
      },
    } as unknown as User)
    vi.mocked(auth.updateMe).mockImplementation(async (updates) => updates as User)
    const { user } = renderPerformance({
      // The active collection shows only the brokerage wallet.
      wallets,
      inventory: {
        walletIds: ['brokerage', 'hidden-wallet'],
        assetIds: ['apple', 'cash', 'archived-asset'],
      },
    })
    await screen.findByText('+12.50%')

    await user.click(screen.getByRole('button', { name: /Entire portfolio/ }))
    await user.click(
      within(screen.getByRole('dialog', { name: 'Portfolio scope' })).getByRole('button', {
        name: 'Long term',
      }),
    )
    await waitFor(() =>
      expect(assets.performance).toHaveBeenLastCalledWith(
        [],
        '1y',
        null,
        ['brokerage', 'hidden-wallet'],
        ['archived-asset', 'cash'],
        workspaceId,
        'twr',
      ),
    )
    // The view still matches: nothing to update yet.
    expect(screen.getByRole('button', { name: /Long term\s*4/ })).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: /Long term/ }))
    const scope = screen.getByRole('dialog', { name: 'Portfolio scope' })
    await user.click(within(scope).getByRole('checkbox', { name: 'Cash reserve' }))
    await user.click(within(scope).getByRole('button', { name: 'Update “Long term”' }))

    await waitFor(() => expect(auth.updateMe).toHaveBeenCalledTimes(1))
    expect(vi.mocked(auth.me).mock.invocationCallOrder[0]).toBeLessThan(
      vi.mocked(auth.updateMe).mock.invocationCallOrder[0],
    )
    expect(vi.mocked(auth.updateMe).mock.calls[0][0]).toEqual({
      preferences: {
        language: 'en',
        performance_views: {
          'other-workspace': [],
          [workspaceId]: [
            { ...view, wallet_ids: ['brokerage', 'hidden-wallet'], asset_ids: ['archived-asset'] },
            otherTabView,
          ],
        },
      },
    })
  })

  it('says so when the view being updated was deleted in another tab, and keeps the selection', async () => {
    const view = { id: 'view-1', name: 'Long term', wallet_ids: ['brokerage'], asset_ids: [] }
    authState.user = { preferences: { performance_views: { [workspaceId]: [view] } } }
    const updateUser = vi.fn()
    authState.updateUser = updateUser
    // Another tab has deleted the view since this one loaded.
    const fresh = { preferences: { performance_views: { [workspaceId]: [] } } }
    vi.mocked(auth.me).mockResolvedValue(fresh as unknown as User)
    const { user } = renderPerformance()
    await screen.findByText('+12.50%')

    await user.click(screen.getByRole('button', { name: /Entire portfolio/ }))
    await user.click(
      within(screen.getByRole('dialog', { name: 'Portfolio scope' })).getByRole('button', {
        name: 'Long term',
      }),
    )
    await user.click(screen.getByRole('button', { name: /Long term/ }))
    const scope = screen.getByRole('dialog', { name: 'Portfolio scope' })
    await user.click(within(scope).getByRole('checkbox', { name: 'Cash reserve' }))
    await user.click(within(scope).getByRole('button', { name: 'Update “Long term”' }))

    await waitFor(() =>
      expect(toastMock.error).toHaveBeenCalledWith(
        i18n.t('assets.performanceViewGone', { name: 'Long term' }),
      ),
    )
    expect(auth.updateMe).not.toHaveBeenCalled()
    expect(toastMock.success).not.toHaveBeenCalled()
    // This tab catches up with the deletion.
    expect(updateUser).toHaveBeenCalledWith(fresh)
    // The selection stays and can be saved as a new view.
    expect(within(scope).getByRole('checkbox', { name: 'Brokerage' })).toBeChecked()
    expect(within(scope).getByRole('checkbox', { name: 'Cash reserve' })).toBeChecked()
    expect(
      within(scope).queryByRole('button', { name: 'Update “Long term”' }),
    ).not.toBeInTheDocument()
    expect(
      within(scope).getByRole('textbox', { name: i18n.t('assets.performanceViewNamePlaceholder') }),
    ).toBeInTheDocument()
  })

  it('offers a retry when the inventory fails to load for a remembered custom selection', async () => {
    writeLastSelection(workspaceId, {
      scope: 'custom',
      walletIds: ['brokerage'],
      assetIds: ['cash'],
      period: '1y',
    })
    const onRetryInventory = vi.fn()
    const { user } = renderPerformance({ inventory: null, inventoryError: true, onRetryInventory })

    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent(i18n.t('assets.performanceLoadError'))
    expect(screen.queryByRole('status', { name: 'Loading...' })).not.toBeInTheDocument()
    await user.click(within(alert).getByRole('button', { name: i18n.t('common.retry') }))
    expect(onRetryInventory).toHaveBeenCalledTimes(1)
    // Without the inventory, the custom selection is not sent.
    expect(assets.performance).not.toHaveBeenCalled()
  })

  it('leaves deleted wallets and holdings out of a restored selection once the inventory loads', async () => {
    writeLastSelection(workspaceId, {
      scope: 'custom',
      walletIds: ['brokerage', 'deleted-wallet'],
      assetIds: ['cash', 'deleted-asset'],
      period: '1y',
    })
    const { loadInventory } = renderPerformance({ inventory: null })
    expect(screen.getByRole('status', { name: 'Loading...' })).toBeInTheDocument()
    await waitFor(() => expect(info.get).toHaveBeenCalled())
    expect(assets.performance).not.toHaveBeenCalled()

    loadInventory({ walletIds: ['brokerage'], assetIds: ['apple', 'cash'] })
    await screen.findByText('+12.50%')

    expect(vi.mocked(assets.performance).mock.calls).toEqual([
      [[], '1y', null, ['brokerage'], ['cash'], workspaceId, 'twr'],
    ])
    expect(screen.getByRole('button', { name: /Wallets or assets\s*2/ })).toBeInTheDocument()
    expect(readLastSelection(workspaceId)).toMatchObject({
      walletIds: ['brokerage'],
      assetIds: ['cash'],
    })
  })

  it('measures a period from the keyboard', async () => {
    vi.mocked(assets.performance).mockResolvedValue({
      ...performanceData,
      points: [
        { date: '2026-01-07', portfolio: 0, benchmark: null, benchmarks: {} },
        { date: '2026-05-04', portfolio: 10, benchmark: null, benchmarks: {} },
        { date: '2026-09-29', portfolio: 12.5, benchmark: null, benchmarks: {} },
      ],
    })
    const { container } = renderPerformance()
    await screen.findByText('+12.50%')

    const chart = await waitFor(() => {
      const surface = container.querySelector<SVGElement>('.recharts-surface')
      expect(surface).toBeInTheDocument()
      return surface!
    })
    expect(chart).toHaveAccessibleName('Portfolio performance chart')
    expect(chart).toHaveAccessibleDescription(/Enter or Space to mark the start/)

    await markRange(container, chart, 1)
    // The headline now shows the marked period's return, Jan 7 to May 4.
    expect(selectedReturn()).toHaveTextContent('+10.00%')
    expect(Array.from(container.querySelectorAll('time'), (date) => date.dateTime)).toEqual([
      '2026-01-07',
      '2026-05-04',
    ])

    fireEvent.keyDown(chart, { key: 'Escape' })
    expect(screen.queryByText('Selected period')).not.toBeInTheDocument()
    expect(screen.getByText('+12.50%')).toBeInTheDocument()
  })

  it('solves a money-weighted range again and leaves out a benchmark it reaches before', async () => {
    writeBenchmarkSelections(workspaceId, benchmarks.slice(0, 2))
    vi.mocked(assets.performance).mockResolvedValue({
      ...performanceData,
      method: 'mwr',
      points: [
        { date: '2026-01-07', portfolio: 0, benchmark: 0, benchmarks: { 'yahoo:^GSPC': 0 } },
        {
          date: '2026-05-04',
          portfolio: 20,
          benchmark: 0,
          benchmarks: { 'yahoo:^GSPC': 0, 'yahoo:^IXIC': 0 },
        },
        {
          date: '2026-09-29',
          portfolio: 12.5,
          benchmark: 5,
          benchmarks: { 'yahoo:^GSPC': 5, 'yahoo:^IXIC': 4 },
        },
      ],
      // 100 held, 100 more put in on May 4 when it is worth 220 in all.
      money_weighted: {
        values: [100, 220, 230],
        flows: [
          [0, 0],
          [100, 0],
          [0, 0],
        ],
        benchmark_values: { 'yahoo:^GSPC': [100, 200, 210], 'yahoo:^IXIC': [0, 220, 230] },
        benchmark_flows: {
          'yahoo:^GSPC': [
            [0, 0],
            [100, 0],
            [0, 0],
          ],
          'yahoo:^IXIC': [
            [0, 0],
            [220, 0],
            [0, 0],
          ],
        },
      },
    })
    const { container } = renderPerformance()
    await screen.findByText('+12.50%')
    expect(screen.queryByRole('heading', { name: 'Risk' })).not.toBeInTheDocument()
    const chart = await waitFor(() => {
      const surface = container.querySelector<SVGElement>('.recharts-surface')
      expect(surface).toBeInTheDocument()
      return surface!
    })

    await markRange(container, chart, 1)
    // -100 now, then -100 + 220 on May 4: the 100 held grew 20%.
    expect(selectedReturn()).toHaveTextContent('+20.00%')
    const card = (name: string) => screen.getByTitle(name).closest('.rounded-lg') as HTMLElement
    expect(within(card('S&P 500')).getByText(/0\.00%/)).toBeInTheDocument()
    // The Nasdaq only has data from May 4: like time-weighted, no return.
    expect(within(card('Nasdaq Composite')).queryByText(/%/)).not.toBeInTheDocument()

    // May 4 to Sep 29 holds 220 that grows to 230 with no money moved: +4.55%.
    // Dividing the line's cumulative values (20% and 12.5%) would give -6.25%.
    fireEvent.keyDown(chart, { key: 'Escape' })
    // Back to May 4 wherever Escape left the cursor.
    fireEvent.keyDown(chart, { key: 'ArrowLeft' })
    fireEvent.keyDown(chart, { key: 'ArrowRight' })
    await waitFor(() =>
      expect(container.querySelector('.recharts-tooltip-wrapper')).toHaveTextContent('May 4, 2026'),
    )
    fireEvent.keyDown(chart, { key: 'Enter' })
    fireEvent.keyDown(chart, { key: 'ArrowRight' })
    await waitFor(() =>
      expect(container.querySelector('.recharts-tooltip-wrapper')).toHaveTextContent('Sep 29, 2026'),
    )
    fireEvent.keyDown(chart, { key: ' ' })
    await waitFor(() =>
      expect(selectedReturn()).toHaveTextContent('+4.55%'),
    )
    expect(within(card('Nasdaq Composite')).getByText(/4\.55%/)).toBeInTheDocument()
  })

  it('plots dates on a time scale with one tick per month and finds dates by time', async () => {
    const dates = ['01-10', '01-12', '03-10', '06-10', '08-10', '08-11', '10-10', '11-10', '11-25']
    vi.mocked(assets.performance).mockResolvedValue({
      ...performanceData,
      start_date: '2026-01-10',
      end_date: '2026-11-25',
      points: dates.map((date, index) => ({
        date: `2026-${date}`,
        portfolio: index,
        benchmark: null,
        benchmarks: {},
      })),
    })
    const { container } = renderPerformance()
    const ticks = await waitFor(() => {
      const found = [
        ...container.querySelectorAll<SVGTextElement>(
          '.recharts-xAxis-tick-labels .recharts-cartesian-axis-tick-value',
        ),
      ]
      expect(found.length).toBeGreaterThan(0)
      return found
    })
    const labels = ticks.map((tick) => tick.textContent)
    expect(labels).toEqual(
      ['Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov'].map((m) => `${m} 26`),
    )
    // Ticks sit by elapsed time: Mar 1 to Jun 1 is 92 days, Aug 1 to Sep 1 is 31.
    const x = (label: string) => Number(ticks[labels.indexOf(label)].getAttribute('x'))
    expect((x('Jun 26') - x('Mar 26')) / (x('Sep 26') - x('Aug 26'))).toBeCloseTo(92 / 31, 1)

    const wrapper = container.querySelector<HTMLElement>('.recharts-wrapper')!
    const pointAt = async (label: string, date: string) => {
      fireEvent.mouseMove(wrapper, { clientX: x(label), clientY: 150 })
      await waitFor(() =>
        expect(container.querySelector('.recharts-tooltip-wrapper')).toHaveTextContent(date),
      )
    }
    // The pointer at Mar 1 is nearest the Mar 10 point; with one slot per
    // point it would land on Jan 12.
    hoverChart(container, x('Mar 26'))
    await pointAt('Mar 26', 'Mar 10, 2026')

    // Dragging from Mar 1 to Nov 1 measures Mar 10 to Nov 10.
    fireEvent.mouseDown(wrapper, { clientX: x('Mar 26'), clientY: 150 })
    fireEvent.mouseMove(wrapper, { clientX: x('Nov 26'), clientY: 150 })
    await waitFor(() => expect(screen.getByText('Selected period')).toBeInTheDocument())
    fireEvent.mouseUp(wrapper, { clientX: x('Nov 26'), clientY: 150 })
    expect(Array.from(container.querySelectorAll('time'), (date) => date.dateTime)).toEqual([
      '2026-03-10',
      '2026-11-10',
    ])
  })

  it('selects a period with two fingers on the chart', async () => {
    const dates = ['01-10', '03-10', '06-10', '08-10', '11-10']
    vi.mocked(assets.performance).mockResolvedValue({
      ...performanceData,
      start_date: '2026-01-10',
      end_date: '2026-11-10',
      points: dates.map((date, index) => ({
        date: `2026-${date}`,
        portfolio: index * 10,
        benchmark: null,
        benchmarks: {},
      })),
    })
    const { container } = renderPerformance()
    const ticks = await waitFor(() => {
      const found = [
        ...container.querySelectorAll<SVGTextElement>(
          '.recharts-xAxis-tick-labels .recharts-cartesian-axis-tick-value',
        ),
      ]
      expect(found.length).toBeGreaterThan(0)
      return found
    })
    const x = (label: string) =>
      Number(ticks.find((tick) => tick.textContent === label)!.getAttribute('x'))
    const area = container.querySelector<HTMLElement>('.recharts-responsive-container')!
      .parentElement!
    const surface = container.querySelector('.recharts-surface')!
    // A touch keeps the element it first landed on as its target.
    const fingers = (...touches: (string | [string, Element])[]) => ({
      touches: touches.map((touch) => {
        const [label, target] = typeof touch === 'string' ? [touch, surface] : touch
        return { clientX: x(label), clientY: 150, target }
      }),
    })
    const periodDates = () =>
      Array.from(container.querySelectorAll('time'), (date) => date.dateTime)

    // One finger shows the date under it as soon as it lands, without moving,
    // and selects nothing.
    const wrapper = container.querySelector<HTMLElement>('.recharts-wrapper')!
    const wrapperRect = vi
      .spyOn(wrapper, 'getBoundingClientRect')
      .mockReturnValue(DOMRect.fromRect({ width: 800, height: 300 }))
    Object.defineProperty(wrapper, 'offsetWidth', { configurable: true, value: 800 })
    Object.defineProperty(wrapper, 'offsetHeight', { configurable: true, value: 300 })
    fireEvent.touchStart(area, fingers('Mar 26'))
    await waitFor(() =>
      expect(container.querySelector('.recharts-tooltip-wrapper')).toHaveTextContent(
        'Mar 10, 2026',
      ),
    )
    fireEvent.touchEnd(area, { touches: [] })
    wrapperRect.mockRestore()
    Reflect.deleteProperty(wrapper, 'offsetWidth')
    Reflect.deleteProperty(wrapper, 'offsetHeight')
    expect(screen.queryByText('Selected period')).not.toBeInTheDocument()

    // With no period, "Clear selection" keeps its place but can't be reached.
    const clearButton = () => screen.queryByRole('button', { name: 'Clear selection' })
    expect(clearButton()).not.toBeInTheDocument()
    expect(screen.getByText('Clear selection').closest('button')).toHaveAttribute(
      'aria-hidden',
      'true',
    )

    // A thumb resting elsewhere on the screen is not one end of a period.
    fireEvent.touchStart(area, fingers('Mar 26', ['Nov 26', document.body]))
    fireEvent.touchEnd(area, { touches: [] })
    expect(screen.queryByText('Selected period')).not.toBeInTheDocument()

    // Two fingers mark each end, in either order; moving one moves its end.
    const start = fireEvent.touchStart(area, fingers('Nov 26', 'Mar 26'))
    expect(start).toBe(false)
    await waitFor(() => expect(screen.getByText('Selected period')).toBeInTheDocument())
    expect(periodDates()).toEqual(['2026-03-10', '2026-11-10'])
    expect(clearButton()).toBeInTheDocument()
    // Mar 10 (10%) to Nov 10 (40%): 1.40 / 1.10 - 1.
    expect(selectedReturn()).toHaveTextContent('+27.27%')
    fireEvent.touchMove(area, fingers('Aug 26', 'Mar 26'))
    await waitFor(() => expect(periodDates()).toEqual(['2026-03-10', '2026-08-10']))

    // Lifting the fingers keeps the period.
    fireEvent.touchEnd(area, fingers('Mar 26'))
    fireEvent.touchEnd(area, { touches: [] })
    expect(periodDates()).toEqual(['2026-03-10', '2026-08-10'])
    expect(screen.getByText('Selected period')).toBeInTheDocument()

    // A finger whose first element the chart redraws away still moves its end:
    // its events now go to an element outside the page.
    const doomed = document.createElement('span')
    area.append(doomed)
    fireEvent.touchStart(doomed, fingers('Feb 26', ['Jun 26', doomed]))
    await waitFor(() => expect(periodDates()).toEqual(['2026-01-10', '2026-06-10']))
    doomed.remove()
    fireEvent.touchMove(doomed, fingers('Feb 26', ['Nov 26', doomed]))
    await waitFor(() => expect(periodDates()).toEqual(['2026-01-10', '2026-11-10']))
    fireEvent.touchEnd(doomed, fingers('Feb 26'))
    fireEvent.touchEnd(area, { touches: [] })

    // Both fingers on one date measure nothing.
    fireEvent.touchStart(area, fingers('Jun 26', 'Jun 26'))
    fireEvent.touchEnd(area, { touches: [] })
    await waitFor(() => expect(screen.queryByText('Selected period')).not.toBeInTheDocument())
  })

  it('notes a benchmark that starts mid-series and shows it as unavailable before then', async () => {
    writeBenchmarkSelections(workspaceId, benchmarks.slice(0, 2))
    vi.mocked(assets.performance).mockResolvedValue({
      ...performanceData,
      benchmarks: performanceData.benchmarks.map((metric) =>
        metric.key === 'yahoo:^IXIC' ? { ...metric, start_date: '2026-05-04' } : metric,
      ),
      points: [
        { date: '2026-01-07', portfolio: 0, benchmark: 0, benchmarks: { 'yahoo:^GSPC': 0 } },
        {
          date: '2026-05-04',
          portfolio: 10,
          benchmark: 2,
          benchmarks: { 'yahoo:^GSPC': 2, 'yahoo:^IXIC': 0 },
        },
        {
          date: '2026-09-29',
          portfolio: 12.5,
          benchmark: 8.25,
          benchmarks: { 'yahoo:^GSPC': 8.25, 'yahoo:^IXIC': 15.75 },
        },
      ],
    })
    const { container } = renderPerformance()
    const comparisons = await screen.findByRole('complementary', { name: 'Benchmarks' })

    const nasdaqCard = within(comparisons).getByText('+15.75%').parentElement!
    expect(within(nasdaqCard).getByText('from May 4, 2026')).toBeInTheDocument()
    const sp500Card = within(comparisons).getByText('+8.25%').parentElement!
    expect(within(sp500Card).queryByText(/^from/)).not.toBeInTheDocument()
    expect(container).toHaveTextContent('Nasdaq Composite · from May 4, 2026')

    // Jan 7 to May 4: the Nasdaq has no value at the start.
    const chart = container.querySelector<SVGElement>('.recharts-surface')!
    await markRange(container, chart, 1)
    expect(within(sp500Card).getByText('+2.00%')).toBeInTheDocument()
    expect(within(sp500Card).getByText('+8.00 pp')).toBeInTheDocument()
    expect(within(nasdaqCard).getAllByText('—')).toHaveLength(2)
    expect(container).not.toHaveTextContent('NaN')
  })

  it('creates a custom benchmark, selects it automatically, and requests it from performance', async () => {
    const customId = '11111111-1111-1111-1111-111111111111'
    const createdBenchmark: CustomBenchmark = {
      id: customId,
      name: '80/20 Global',
      components: [
        { provider: 'yahoo', symbol: 'IWDA.AS', name: 'iShares Core MSCI World', exchange: 'AMS', weight: 80 },
        { provider: 'yahoo', symbol: 'AGGH.AS', name: 'iShares Core Global Aggregate Bond', exchange: 'AMS', weight: 20 },
      ],
    }
    vi.mocked(assets.benchmarkSearch)
      .mockResolvedValueOnce([
        { provider: 'yahoo', symbol: 'IWDA.AS', name: 'iShares Core MSCI World', exchange: 'AMS' },
      ])
      .mockResolvedValueOnce([
        { provider: 'yahoo', symbol: 'AGGH.AS', name: 'iShares Core Global Aggregate Bond', exchange: 'AMS' },
      ])
    vi.mocked(assets.createCustomBenchmark).mockResolvedValue(createdBenchmark)
    vi.mocked(assets.listCustomBenchmarks)
      .mockResolvedValueOnce([])
      .mockResolvedValue([createdBenchmark])
    vi.mocked(assets.performance).mockImplementation(async (selected) => ({
      ...performanceData,
      benchmarks: selected.map((item) => ({
        key: `${item.provider}:${item.symbol}`,
        symbol: item.symbol,
        provider: item.provider,
        benchmark_return: 9.5,
        excess_return: 3.0,
        start_date: '2026-01-07',
      })),
      points: [
        {
          date: '2026-01-07',
          portfolio: 0,
          benchmark: null,
          benchmarks: Object.fromEntries(selected.map((item) => [`${item.provider}:${item.symbol}`, 0])),
        },
        {
          date: '2026-09-29',
          portfolio: 12.5,
          benchmark: null,
          benchmarks: Object.fromEntries(selected.map((item) => [`${item.provider}:${item.symbol}`, 9.5])),
        },
      ],
    }))

    const { user } = renderPerformance({ canWrite: true })
    await screen.findByText('+12.50%')

    await user.click(screen.getByRole('button', { name: /^Compare$/ }))
    await user.click(screen.getByRole('button', { name: 'Create custom benchmark' }))

    const dialog = await screen.findByRole('dialog', { name: 'Create custom benchmark' })
    await user.type(within(dialog).getByLabelText('Benchmark name'), '80/20 Global')

    const searchInput = within(dialog).getByLabelText('Add component')
    await user.type(searchInput, 'IWDA')
    await user.click(await within(dialog).findByRole('button', { name: /iShares Core MSCI World/ }))

    await user.type(searchInput, 'AGGH')
    await user.click(
      await within(dialog).findByRole('button', { name: /iShares Core Global Aggregate Bond/ }),
    )

    const saveButton = within(dialog).getByRole('button', { name: 'Save' })
    expect(saveButton).toBeDisabled()

    await user.click(within(dialog).getByRole('button', { name: 'Split equally' }))
    expect(within(dialog).getByText('Total: 100%')).toBeInTheDocument()
    expect(saveButton).toBeEnabled()

    const iwdaWeight = within(dialog).getByLabelText('Weight for iShares Core MSCI World (%)')
    const agghWeight = within(dialog).getByLabelText(
      'Weight for iShares Core Global Aggregate Bond (%)',
    )
    await user.clear(iwdaWeight)
    await user.type(iwdaWeight, '80')
    await user.clear(agghWeight)
    await user.type(agghWeight, '10')
    expect(within(dialog).getByText('Total: 90% (10% remaining)')).toBeInTheDocument()
    expect(saveButton).toBeDisabled()

    await user.clear(agghWeight)
    await user.type(agghWeight, '20')
    expect(within(dialog).getByText('Total: 100%')).toBeInTheDocument()
    expect(saveButton).toBeEnabled()

    await user.click(saveButton)

    await waitFor(() =>
      expect(assets.createCustomBenchmark).toHaveBeenCalledWith(
        {
          name: '80/20 Global',
          components: [
            {
              provider: 'yahoo',
              symbol: 'IWDA.AS',
              name: 'iShares Core MSCI World',
              exchange: 'AMS',
              weight: 80,
            },
            {
              provider: 'yahoo',
              symbol: 'AGGH.AS',
              name: 'iShares Core Global Aggregate Bond',
              exchange: 'AMS',
              weight: 20,
            },
          ],
        },
        workspaceId,
      ),
    )

    await waitFor(() =>
      expect(assets.performance).toHaveBeenLastCalledWith(
        [{ provider: 'custom', symbol: customId, name: '80/20 Global', exchange: null }],
        '1y',
        null,
        undefined,
        undefined,
        workspaceId,
        'twr',
      ),
    )

    const comparisons = await screen.findByRole('complementary', { name: 'Benchmarks' })
    expect(within(comparisons).getByText('80/20 Global')).toBeInTheDocument()
    expect(within(comparisons).getByText('80% IWDA.AS · 20% AGGH.AS')).toBeInTheDocument()
    expect(within(comparisons).getByText('+9.50%')).toBeInTheDocument()
  })

  it('edits and deletes a custom benchmark', async () => {
    const customId = '22222222-2222-2222-2222-222222222222'
    const initialBenchmark: CustomBenchmark = {
      id: customId,
      name: '80/20 Global',
      components: [
        { provider: 'yahoo', symbol: 'IWDA.AS', name: 'MSCI World', exchange: 'AMS', weight: 80 },
        { provider: 'yahoo', symbol: 'AGGH.AS', name: 'Global Bond', exchange: 'AMS', weight: 20 },
      ],
    }
    const updatedBenchmark: CustomBenchmark = {
      ...initialBenchmark,
      name: '60/40 Global',
      components: [
        { ...initialBenchmark.components[0], weight: 60 },
        { ...initialBenchmark.components[1], weight: 40 },
      ],
    }

    writeBenchmarkSelections(workspaceId, [
      { provider: 'custom', symbol: customId, name: '80/20 Global', exchange: null },
    ])
    vi.mocked(assets.listCustomBenchmarks)
      .mockResolvedValueOnce([initialBenchmark])
      .mockResolvedValueOnce([updatedBenchmark])
      .mockResolvedValue([])
    vi.mocked(assets.updateCustomBenchmark).mockResolvedValue(updatedBenchmark)
    vi.mocked(assets.deleteCustomBenchmark).mockResolvedValue(undefined)

    const { user } = renderPerformance({ canWrite: true })
    await screen.findByText('+12.50%')

    await user.click(screen.getByRole('button', { name: /^Compare\s*1$/ }))
    const popover = screen.getByRole('dialog', { name: 'Benchmarks' })
    await user.click(within(popover).getByRole('button', { name: 'Edit 80/20 Global' }))

    const dialog = await screen.findByRole('dialog', { name: 'Edit custom benchmark' })
    const nameInput = within(dialog).getByLabelText('Benchmark name')
    await user.clear(nameInput)
    await user.type(nameInput, '60/40 Global')
    const worldWeight = within(dialog).getByLabelText('Weight for MSCI World (%)')
    const bondWeight = within(dialog).getByLabelText('Weight for Global Bond (%)')
    await user.clear(worldWeight)
    await user.type(worldWeight, '60')
    await user.clear(bondWeight)
    await user.type(bondWeight, '40')
    await user.click(within(dialog).getByRole('button', { name: 'Save' }))

    await waitFor(() =>
      expect(assets.updateCustomBenchmark).toHaveBeenCalledWith(
        customId,
        {
          name: '60/40 Global',
          components: updatedBenchmark.components,
        },
        workspaceId,
      ),
    )

    const comparisons = await screen.findByRole('complementary', { name: 'Benchmarks' })
    await waitFor(() => {
      expect(within(comparisons).getByText('60/40 Global')).toBeInTheDocument()
      expect(within(comparisons).getByText('60% IWDA.AS · 40% AGGH.AS')).toBeInTheDocument()
    })
    expect(readBenchmarkSelections(workspaceId)).toEqual([
      { provider: 'custom', symbol: customId, name: '60/40 Global', exchange: null },
    ])

    await user.click(screen.getByRole('button', { name: /^Compare\s*1$/ }))
    const updatedPopover = screen.getByRole('dialog', { name: 'Benchmarks' })
    await user.click(within(updatedPopover).getByRole('button', { name: 'Delete 60/40 Global' }))

    await waitFor(() =>
      expect(assets.deleteCustomBenchmark).toHaveBeenCalledWith(customId, workspaceId),
    )
    expect(readBenchmarkSelections(workspaceId)).toEqual([])
    await waitFor(() =>
      expect(screen.queryByRole('complementary', { name: 'Benchmarks' })).not.toBeInTheDocument(),
    )
  })

  it('lets a viewer select an existing custom benchmark without showing write actions', async () => {
    const customId = '33333333-3333-3333-3333-333333333333'
    const existingBenchmark: CustomBenchmark = {
      id: customId,
      name: 'Balanced Blend',
      components: [
        { provider: 'yahoo', symbol: 'SPY', name: 'SPDR S&P 500', exchange: 'ARC', weight: 50 },
        { provider: 'yahoo', symbol: 'AGG', name: 'iShares Core US Agg Bond', exchange: 'ARC', weight: 50 },
      ],
    }
    vi.mocked(assets.listCustomBenchmarks).mockResolvedValue([existingBenchmark])

    const { user } = renderPerformance({ canWrite: false })
    await screen.findByText('+12.50%')

    await user.click(screen.getByRole('button', { name: /^Compare$/ }))
    const popover = screen.getByRole('dialog', { name: 'Benchmarks' })
    expect(within(popover).getByText('Custom benchmarks')).toBeInTheDocument()
    expect(
      within(popover).queryByRole('button', { name: 'Create custom benchmark' }),
    ).not.toBeInTheDocument()
    expect(
      within(popover).queryByRole('button', { name: 'Edit Balanced Blend' }),
    ).not.toBeInTheDocument()
    expect(
      within(popover).queryByRole('button', { name: 'Delete Balanced Blend' }),
    ).not.toBeInTheDocument()

    await user.click(within(popover).getByRole('button', { name: /Balanced Blend/ }))

    await waitFor(() =>
      expect(assets.performance).toHaveBeenLastCalledWith(
        [{ provider: 'custom', symbol: customId, name: 'Balanced Blend', exchange: null }],
        '1y',
        null,
        undefined,
        undefined,
        workspaceId,
        'twr',
      ),
    )
  })

  it('keeps a newly created custom benchmark selected while listCustomBenchmarks refetch is pending', async () => {
    const customId = '44444444-4444-4444-4444-444444444444'
    const createdBenchmark: CustomBenchmark = {
      id: customId,
      name: '50/50 Global',
      components: [
        { provider: 'yahoo', symbol: 'IWDA.AS', name: 'iShares Core MSCI World', exchange: 'AMS', weight: 50 },
        { provider: 'yahoo', symbol: 'AGGH.AS', name: 'iShares Core Global Aggregate Bond', exchange: 'AMS', weight: 50 },
      ],
    }
    let resolveRefetch!: (value: CustomBenchmark[]) => void
    vi.mocked(assets.benchmarkSearch)
      .mockResolvedValueOnce([
        { provider: 'yahoo', symbol: 'IWDA.AS', name: 'iShares Core MSCI World', exchange: 'AMS' },
      ])
      .mockResolvedValueOnce([
        { provider: 'yahoo', symbol: 'AGGH.AS', name: 'iShares Core Global Aggregate Bond', exchange: 'AMS' },
      ])
    vi.mocked(assets.createCustomBenchmark).mockResolvedValue(createdBenchmark)
    vi.mocked(assets.listCustomBenchmarks)
      .mockResolvedValueOnce([])
      .mockImplementationOnce(
        () =>
          new Promise<CustomBenchmark[]>((resolve) => {
            resolveRefetch = resolve
          }),
      )
    vi.mocked(assets.performance).mockImplementation(async (selected) => ({
      ...performanceData,
      benchmarks: selected.map((item) => ({
        key: `${item.provider}:${item.symbol}`,
        symbol: item.symbol,
        provider: item.provider,
        benchmark_return: 9.5,
        excess_return: 3.0,
        start_date: '2026-01-07',
      })),
      points: [
        {
          date: '2026-01-07',
          portfolio: 0,
          benchmark: null,
          benchmarks: Object.fromEntries(selected.map((item) => [`${item.provider}:${item.symbol}`, 0])),
        },
        {
          date: '2026-09-29',
          portfolio: 12.5,
          benchmark: null,
          benchmarks: Object.fromEntries(selected.map((item) => [`${item.provider}:${item.symbol}`, 9.5])),
        },
      ],
    }))

    const { user } = renderPerformance({ canWrite: true })
    await screen.findByText('+12.50%')
    await waitFor(() => expect(assets.listCustomBenchmarks).toHaveBeenCalledTimes(1))

    await user.click(screen.getByRole('button', { name: /^Compare$/ }))
    await user.click(screen.getByRole('button', { name: 'Create custom benchmark' }))

    const dialog = await screen.findByRole('dialog', { name: 'Create custom benchmark' })
    await user.type(within(dialog).getByLabelText('Benchmark name'), '50/50 Global')

    const searchInput = within(dialog).getByLabelText('Add component')
    await user.type(searchInput, 'IWDA')
    await user.click(await within(dialog).findByRole('button', { name: /iShares Core MSCI World/ }))
    await user.type(searchInput, 'AGGH')
    await user.click(
      await within(dialog).findByRole('button', { name: /iShares Core Global Aggregate Bond/ }),
    )

    // Weights with >2 decimals that round to 100% still show an error tone instead of green.
    const iwdaWeight = within(dialog).getByLabelText('Weight for iShares Core MSCI World (%)')
    const agghWeight = within(dialog).getByLabelText(
      'Weight for iShares Core Global Aggregate Bond (%)',
    )
    await user.type(iwdaWeight, '50.004')
    await user.type(agghWeight, '49.996')
    const totalIndicator = within(dialog).getByText('Total: 100%')
    expect(totalIndicator).not.toHaveClass('text-emerald-700')
    expect(within(dialog).getByRole('button', { name: 'Save' })).toBeDisabled()

    await user.click(within(dialog).getByRole('button', { name: 'Split equally' }))
    expect(within(dialog).getByText('Total: 100%')).toHaveClass('text-emerald-700')
    await user.click(within(dialog).getByRole('button', { name: 'Save' }))

    await waitFor(() => expect(assets.createCustomBenchmark).toHaveBeenCalledTimes(1))
    await waitFor(() => expect(assets.listCustomBenchmarks).toHaveBeenCalledTimes(2))

    // Even before the refetch resolves, the created benchmark stays selected and is requested.
    await waitFor(() =>
      expect(assets.performance).toHaveBeenLastCalledWith(
        [{ provider: 'custom', symbol: customId, name: '50/50 Global', exchange: null }],
        '1y',
        null,
        undefined,
        undefined,
        workspaceId,
        'twr',
      ),
    )
    expect(readBenchmarkSelections(workspaceId)).toEqual([
      { provider: 'custom', symbol: customId, name: '50/50 Global', exchange: null },
    ])
    const comparisons = await screen.findByRole('complementary', { name: 'Benchmarks' })
    expect(within(comparisons).getByText('50/50 Global')).toBeInTheDocument()
    expect(within(comparisons).getByText('50% IWDA.AS · 50% AGGH.AS')).toBeInTheDocument()

    await act(async () => {
      resolveRefetch([createdBenchmark])
    })
    expect(readBenchmarkSelections(workspaceId)).toEqual([
      { provider: 'custom', symbol: customId, name: '50/50 Global', exchange: null },
    ])
  })

  it('does not fetch custom benchmarks while feature flags are loading or benchmarks are disabled', async () => {
    let answerInfo!: (value: Awaited<ReturnType<typeof info.get>>) => void
    vi.mocked(info.get).mockReturnValue(
      new Promise((resolve) => {
        answerInfo = resolve
      }),
    )

    renderPerformance()
    await waitFor(() => expect(info.get).toHaveBeenCalledTimes(1))
    expect(assets.listCustomBenchmarks).not.toHaveBeenCalled()

    await act(async () => {
      answerInfo({ features: { agents: false, performance_benchmarks: false } })
    })
    await screen.findByText('+12.50%')
    expect(assets.listCustomBenchmarks).not.toHaveBeenCalled()
  })

  it('shows an error and retry action when loading custom benchmarks fails', async () => {
    const existingBenchmark: CustomBenchmark = {
      id: '55555555-5555-5555-5555-555555555555',
      name: 'Recovered Blend',
      components: [
        { provider: 'yahoo', symbol: 'SPY', name: 'SPDR S&P 500', exchange: 'ARC', weight: 60 },
        { provider: 'yahoo', symbol: 'AGG', name: 'US Aggregate Bond', exchange: 'ARC', weight: 40 },
      ],
    }
    vi.mocked(assets.listCustomBenchmarks)
      .mockRejectedValueOnce(new Error('network error'))
      .mockResolvedValueOnce([existingBenchmark])

    const { user } = renderPerformance({ canWrite: false })
    await screen.findByText('+12.50%')

    await user.click(screen.getByRole('button', { name: /^Compare$/ }))
    const popover = screen.getByRole('dialog', { name: 'Benchmarks' })
    expect(within(popover).getByText('Custom benchmarks')).toBeInTheDocument()
    const alert = within(popover).getByRole('alert')
    expect(alert).toHaveTextContent('Could not load performance data.')

    await user.click(within(alert).getByRole('button', { name: 'Retry' }))
    expect(await within(popover).findByText('Recovered Blend')).toBeInTheDocument()
  })

  it('saves a new custom benchmark without silently dropping it when all five comparison slots are full', async () => {
    const fiveSelected: BenchmarkMatch[] = [
      { provider: 'yahoo', symbol: '^GSPC', name: 'S&P 500', exchange: 'SNP' },
      { provider: 'yahoo', symbol: '^IXIC', name: 'Nasdaq', exchange: 'NIM' },
      { provider: 'yahoo', symbol: '^BVSP', name: 'Ibovespa', exchange: 'SAO' },
      { provider: 'yahoo', symbol: 'BTC-USD', name: 'Bitcoin', exchange: 'CCC' },
      { provider: 'b3', symbol: 'B3:DI', name: 'Índice DI B3', exchange: 'B3' },
    ]
    writeBenchmarkSelections(workspaceId, fiveSelected)

    const customId = '66666666-6666-6666-6666-666666666666'
    const createdBenchmark: CustomBenchmark = {
      id: customId,
      name: 'Overflow Blend',
      components: [
        { provider: 'yahoo', symbol: 'IWDA.AS', name: 'iShares Core MSCI World', exchange: 'AMS', weight: 50 },
        { provider: 'yahoo', symbol: 'AGGH.AS', name: 'iShares Core Global Aggregate Bond', exchange: 'AMS', weight: 50 },
      ],
    }
    vi.mocked(assets.benchmarkSearch)
      .mockResolvedValueOnce([
        { provider: 'yahoo', symbol: 'IWDA.AS', name: 'iShares Core MSCI World', exchange: 'AMS' },
      ])
      .mockResolvedValueOnce([
        { provider: 'yahoo', symbol: 'AGGH.AS', name: 'iShares Core Global Aggregate Bond', exchange: 'AMS' },
      ])
    vi.mocked(assets.createCustomBenchmark).mockResolvedValue(createdBenchmark)
    vi.mocked(assets.listCustomBenchmarks)
      .mockResolvedValueOnce([])
      .mockResolvedValueOnce([createdBenchmark])

    const { user } = renderPerformance({ canWrite: true })
    await screen.findByText('+12.50%')

    await user.click(screen.getByRole('button', { name: /^Compare\s*5$/ }))
    const popover = screen.getByRole('dialog', { name: 'Benchmarks' })
    await user.click(within(popover).getByRole('button', { name: 'Create custom benchmark' }))

    const dialog = await screen.findByRole('dialog', { name: 'Create custom benchmark' })
    await user.type(within(dialog).getByLabelText('Benchmark name'), 'Overflow Blend')

    const searchInput = within(dialog).getByLabelText('Add component')
    await user.type(searchInput, 'IWDA')
    await user.click(await within(dialog).findByRole('button', { name: /iShares Core MSCI World/ }))
    await user.type(searchInput, 'AGGH')
    await user.click(
      await within(dialog).findByRole('button', { name: /iShares Core Global Aggregate Bond/ }),
    )
    await user.click(within(dialog).getByRole('button', { name: 'Split equally' }))
    await user.click(within(dialog).getByRole('button', { name: 'Save' }))

    await waitFor(() => expect(assets.createCustomBenchmark).toHaveBeenCalledTimes(1))
    expect(toastMock.info).toHaveBeenCalledWith(i18n.t('assets.performanceBenchmarkLimit'))
    // Existing five selections stay intact and the newly created benchmark is not appended/sliced.
    expect(readBenchmarkSelections(workspaceId)).toEqual(fiveSelected)
  })

  it('does not prune a saved custom benchmark from a cached list or after a failed refetch', async () => {
    const otherTabSelection: BenchmarkMatch = {
      provider: 'custom',
      symbol: '77777777-7777-7777-7777-777777777777',
      name: 'Other Tab Blend',
      exchange: null,
    }
    writeBenchmarkSelections(workspaceId, [otherTabSelection])

    const queryClient = createTestQueryClient()
    // Simulate a fresh cached empty list from an earlier visit before another tab created the benchmark.
    queryClient.setQueryData(['custom-benchmarks', workspaceId], [])
    vi.mocked(assets.listCustomBenchmarks).mockRejectedValueOnce(new Error('network error'))

    renderPerformance({ queryClient })
    await screen.findByText('+12.50%')

    // Cached list without a fetch in this visit must not prune the saved selection.
    expect(assets.listCustomBenchmarks).not.toHaveBeenCalled()
    expect(readBenchmarkSelections(workspaceId)).toEqual([otherTabSelection])

    // A failed refetch leaves the stale [] in data and sets isFetching back to false; still must not prune.
    await act(async () => {
      await queryClient.invalidateQueries({ queryKey: ['custom-benchmarks', workspaceId] })
    })
    await waitFor(() => expect(assets.listCustomBenchmarks).toHaveBeenCalledTimes(1))
    expect(readBenchmarkSelections(workspaceId)).toEqual([otherTabSelection])
  })

  it('shows the custom benchmark name instead of its UUID in the risk table', async () => {
    const customId = '88888888-8888-8888-8888-888888888888'
    const customBenchmark: CustomBenchmark = {
      id: customId,
      name: '80/20 Global',
      components: [
        { provider: 'yahoo', symbol: 'IWDA.AS', name: 'MSCI World', exchange: 'AMS', weight: 80 },
        { provider: 'yahoo', symbol: 'AGGH.AS', name: 'Global Bond', exchange: 'AMS', weight: 20 },
      ],
    }
    writeBenchmarkSelections(workspaceId, [
      { provider: 'custom', symbol: customId, name: '80/20 Global', exchange: null },
      { provider: 'yahoo', symbol: '^GSPC', name: 'S&P 500', exchange: 'SNP' },
    ])
    vi.mocked(assets.listCustomBenchmarks).mockResolvedValue([customBenchmark])
    vi.mocked(assets.performance).mockResolvedValue({
      ...performanceData,
      risk: {
        start_date: '2026-01-01',
        observations: 100,
        annualized_return: 12.5,
        annualized_volatility: 10.2,
        max_drawdown: -4.1,
        current_drawdown: 0,
        sharpe: 1.2,
        sortino: 1.8,
        calmar: 3.0,
      },
      benchmarks: [
        {
          key: `custom:${customId}`,
          symbol: customId,
          provider: 'custom',
          start_date: '2026-01-01',
          benchmark_return: 10.0,
          excess_return: 2.5,
          source_error: null,
          risk: {
            start_date: '2026-01-01',
            observations: 100,
            annualized_return: 10.0,
            annualized_volatility: 8.5,
            max_drawdown: -3.2,
            current_drawdown: 0,
            sharpe: 1.1,
            sortino: 1.6,
            calmar: 3.1,
          },
        },
        {
          key: 'yahoo:^GSPC',
          symbol: '^GSPC',
          provider: 'yahoo',
          start_date: '2026-01-01',
          benchmark_return: 11.0,
          excess_return: 1.5,
          source_error: null,
          risk: {
            start_date: '2026-01-01',
            observations: 100,
            annualized_return: 11.0,
            annualized_volatility: 14.0,
            max_drawdown: -6.0,
            current_drawdown: 0,
            sharpe: 0.9,
            sortino: 1.3,
            calmar: 1.8,
          },
        },
      ],
    })

    renderPerformance()
    const riskTable = await screen.findByRole('table')
    expect(within(riskTable).getByText('80/20 Global')).toBeInTheDocument()
    expect(within(riskTable).queryByText(customId)).not.toBeInTheDocument()
    expect(within(riskTable).getByText('^GSPC')).toBeInTheDocument()
  })
})

/**
 * Focus the chart (its first date becomes active), mark the start with
 * Enter, move right `steps` dates and mark the end with Space.
 */
async function markRange(container: HTMLElement, chart: SVGElement, steps: number) {
  const tooltipDate = async (text: string) =>
    waitFor(() =>
      expect(container.querySelector('.recharts-tooltip-wrapper')).toHaveTextContent(text),
    )
  act(() => chart.focus())
  await tooltipDate('Jan 7, 2026')
  fireEvent.keyDown(chart, { key: 'Enter' })
  await waitFor(() => expect(screen.getByText(/Period start marked at Jan 7, 2026/)).toBeInTheDocument())
  for (let step = 0; step < steps; step += 1) fireEvent.keyDown(chart, { key: 'ArrowRight' })
  await tooltipDate('May 4, 2026')
  fireEvent.keyDown(chart, { key: ' ' })
  await screen.findByText('Selected period')
}
