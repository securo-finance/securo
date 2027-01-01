import type { ContextType } from 'react'
import { Link } from 'react-router-dom'
import { describe, expect, it, vi, beforeEach, afterEach } from 'vitest'
import { act, cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react'

import { WorkspaceContext } from '@/contexts/workspace-context'
import ReportsPage from '@/pages/reports'
import { loadReportsRange, saveReportsRange } from '@/lib/remembered-range'
import { createTestQueryClient, i18n, renderWithProviders, t } from '@/test/utils'
import type { ReportResponse } from '@/types'

const layouts = vi.hoisted(() => ({
  saved: {} as Record<string, { id: string }[] | null>,
  saves: [] as { surface: string; ids: string[]; items: { id: string; span?: number }[] }[],
}))

const api = vi.hoisted(() => ({
  reports: {
    netWorth: vi.fn(),
    incomeExpenses: vi.fn(),
    cashFlow: vi.fn(),
    cashFlowScenario: vi.fn(),
    dataRange: vi.fn(),
    plugin: vi.fn(),
  },
  // Plugins are off unless a test turns them on.
  info: { get: vi.fn() },
  plugins: { installed: vi.fn() },
  // The page reads the workspace timezone to tell a balance that is already
  // negative from one that crosses later. Unresolved here, which lands on the
  // browser's own day.
  timezones: { list: vi.fn().mockResolvedValue({ timezones: [], default: null }) },
  // Nobody arranged anything: Securo's default layout. Tests that need one set `layouts.saved`.
  uiLayouts: {
    get: async () => ({ dashboard: null, reports: null, ...layouts.saved }),
    // Like the server: what was saved is what the next read returns.
    save: async (surface: string, items: { id: string; span?: number }[]) => {
      layouts.saves.push({ surface, ids: items.map((item) => item.id), items })
      layouts.saved = { ...layouts.saved, [surface]: items }
    },
    reset: async (surface: string) => {
      layouts.saved = { ...layouts.saved, [surface]: null }
    },
  },
}))

vi.mock('@/lib/api', () => ({
  reports: api.reports, timezones: api.timezones, uiLayouts: api.uiLayouts, info: api.info, plugins: api.plugins,
}))

const dateFormat = vi.hoisted(() => ({ locale: 'en-US' }))
// The number format the page writes in. Tests that read a pt-BR value set it
// and the shared afterEach puts it back.
const display = vi.hoisted(() => ({ locale: 'en-US' }))

vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => display.locale,
  useDateLocale: () => dateFormat.locale,
  // A plugin's own widget waits for it, and its script is no part of these tests.
  useDisplayLocaleSettled: () => false,
}))

vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { preferences: { currency_display: 'USD' } } }),
}))

vi.mock('@/contexts/collection-filter-context', () => ({
  useCollectionFilter: () => ({ activeAccountIds: null, activeWalletIds: null }),
}))

const privacy = vi.hoisted(() => ({ on: false }))

vi.mock('@/hooks/use-privacy-mode', () => ({
  usePrivacyMode: () => ({ mask: (value: string) => (privacy.on ? '••••' : value), privacyMode: privacy.on, MASK: '••••' }),
}))

// Only the cash flow scenario form uses it; the calendar has its own tests.
vi.mock('@/components/ui/date-picker-input', () => ({
  DatePickerInput: ({ id, value, onChange }: { id: string; value: string; onChange: (date: string) => void }) => (
    <input id={id} type="date" value={value} onChange={(event) => onChange(event.target.value)} />
  ),
}))

function emptyReport(type: string): ReportResponse {
  return {
    summary: { primary_value: 1000, change_amount: 100, change_percent: 5, breakdowns: [] },
    trend: [{ date: '2026-01-01', value: 1000, breakdowns: {}, change: null }],
    meta: { type, series_keys: [], currency: 'USD', interval: 'monthly' },
    composition: [],
    category_trend: [],
  }
}

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['Date'] })
  vi.setSystemTime(new Date(2026, 8, 12, 12))
  vi.clearAllMocks()
  layouts.saved = {}
  layouts.saves = []
  privacy.on = false
  dateFormat.locale = 'en-US'
  api.reports.netWorth.mockResolvedValue(emptyReport('net_worth'))
  api.reports.incomeExpenses.mockResolvedValue(emptyReport('income_expenses'))
  api.reports.cashFlow.mockResolvedValue(emptyReport('cash_flow'))
  // No data by default: the year picker stays hidden unless a test opts in.
  api.reports.dataRange.mockResolvedValue({ min_date: null, max_date: null })
  api.info.get.mockResolvedValue({ features: { plugins: false } })
  api.plugins.installed.mockResolvedValue([])
})

afterEach(() => {
  vi.useRealTimers()
  display.locale = 'en-US'
})

describe('Reports page — Custom range segment', () => {
  it('loads the Net Worth tab with the 1Y preset by default', async () => {
    renderWithProviders(<ReportsPage />)

    await waitFor(() => expect(api.reports.netWorth).toHaveBeenCalled())
    const [, , , , , startDate, endDate] = api.reports.netWorth.mock.calls[0]
    expect(startDate).toBeUndefined()
    expect(endDate).toBeUndefined()
  })

  it('opening Custom waits for Apply before querying January 1 through today', async () => {
    const { user } = renderWithProviders(<ReportsPage />)
    await waitFor(() => expect(api.reports.netWorth).toHaveBeenCalledTimes(1))

    await user.click(screen.getByRole('button', { name: t('reports.customRange') }))

    expect(api.reports.netWorth).toHaveBeenCalledTimes(1)
    expect(screen.getByRole('button', { name: t('reports.range1y') })).toHaveClass('bg-primary')
    await user.click(screen.getByRole('button', { name: t('transactions.filtersBar.apply') }))
    const year = 2026
    await waitFor(() => {
      const last = api.reports.netWorth.mock.calls.at(-1)!
      expect(last[5]).toBe(`${year}-01-01`)
      expect(last[6]).toBe('2026-09-12')
    })

    // The segment itself now displays the picked range instead of "Custom
    // range" — in the same compact, year-less form as the transactions
    // filter bar's applied-range chip.
    const fmt = (iso: string) =>
      new Date(`${iso}T00:00:00`).toLocaleDateString('en-US', {
        day: '2-digit',
        month: 'short',
      })
    expect(
      screen.getByRole('button', { name: t('reports.customRange') }),
    ).toHaveTextContent(`${fmt(`${year}-01-01`)} - ${fmt('2026-09-12')}`)
  })

  it('is not offered on the Cash Flow tab', async () => {
    const { user } = renderWithProviders(<ReportsPage />)
    await waitFor(() => expect(api.reports.netWorth).toHaveBeenCalled())

    await user.click(screen.getByRole('button', { name: t('reports.cashFlow') }))

    await waitFor(() => expect(api.reports.cashFlow).toHaveBeenCalled())
    expect(screen.queryByRole('button', { name: t('reports.customRange') })).not.toBeInTheDocument()
  })
})


it.each(['Cancel', 'Escape', 'outside'] as const)(
  '6M → Custom → %s leaves the preset and query unchanged', async (dismiss) => {
    const { user } = renderWithProviders(<ReportsPage />)
    await waitFor(() => expect(api.reports.netWorth).toHaveBeenCalledTimes(1))
    const preset = screen.getByRole('button', { name: t('reports.range6m') })
    await user.click(preset)
    await waitFor(() => expect(api.reports.netWorth).toHaveBeenCalledTimes(2))
    await user.click(screen.getByRole('button', { name: t('reports.customRange') }))
    if (dismiss === 'Cancel') {
      await user.click(screen.getByRole('button', { name: t('transactions.filtersBar.cancel') }))
    } else if (dismiss === 'Escape') {
      await user.keyboard('{Escape}')
    } else {
      await user.click(document.body)
    }
    expect(preset).toHaveClass('bg-primary')
    expect(api.reports.netWorth).toHaveBeenCalledTimes(2)
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: t('reports.customRange') }))
    expect(api.reports.netWorth).toHaveBeenCalledTimes(2)
    await user.click(screen.getByRole('button', { name: t('transactions.filtersBar.apply') }))
    await waitFor(() => expect(api.reports.netWorth).toHaveBeenCalledTimes(3))
  },
)

it.each([
  ['reports.netWorth', 'reports.range1y', 12],
  ['reports.incomeExpenses', 'reports.range1y', 12],
  ['reports.moneyMap', 'reports.range3m', 3],
] as const)('Reset then Apply restores the fallback for %s', async (tab, fallback, months) => {
  const { user } = renderWithProviders(<ReportsPage />)
  if (tab !== 'reports.netWorth') {
    await user.click(screen.getByRole('button', { name: t(tab) }))
  }
  const custom = screen.getByRole('button', { name: t('reports.customRange') })
  await user.click(custom)
  await user.click(screen.getByRole('button', { name: t('transactions.filtersBar.apply') }))
  const reportApi = tab === 'reports.netWorth' ? api.reports.netWorth : api.reports.incomeExpenses
  // Both report calls carry the window at positions 5 and 6.
  await waitFor(() => expect(reportApi.mock.calls.at(-1)?.slice(5, 7)).toEqual([
    '2026-01-01', '2026-09-12',
  ]))
  await user.click(custom)
  await user.click(screen.getByRole('button', { name: t('transactions.filtersBar.reset') }))
  await user.click(screen.getByRole('button', { name: t('transactions.filtersBar.apply') }))
  await waitFor(() => {
    expect(screen.getByRole('button', { name: t(fallback) })).toHaveClass('bg-primary')
    expect(reportApi.mock.calls.at(-1)?.[0]).toBe(months)
    expect(reportApi.mock.calls.at(-1)?.slice(5, 7)).toEqual([undefined, undefined])
  })
  expect(custom).toHaveTextContent(t('reports.customRange'))
})

it('wraps the money map header and legend instead of overflowing a narrow card', async () => {
  // Long labels (German at 390px) pushed the one-line legend past the card
  // edge; the header and legend now wrap like the trend chart's (#1911).
  const { user } = renderWithProviders(<ReportsPage />)
  await user.click(screen.getByRole('button', { name: t('reports.moneyMap') }))

  const legend = (await screen.findByText(t('reports.deficit'))).closest('div')!.parentElement!
  const header = legend.parentElement!
  expect(within(header).getByText(t('reports.moneyMap'), { selector: 'p' })).toBeInTheDocument()
  expect(header).toHaveClass('flex-wrap', 'gap-y-2')
  expect(legend).toHaveClass('flex-wrap', 'min-w-0')
})

it('preserves saved custom dates across supported tabs and preset dismissal', async () => {
  const { user } = renderWithProviders(<ReportsPage />)
  const custom = screen.getByRole('button', { name: t('reports.customRange') })
  await user.click(custom)
  await user.click(screen.getByRole('button', { name: t('transactions.filtersBar.apply') }))
  for (const tab of ['reports.incomeExpenses', 'reports.moneyMap']) {
    await user.click(screen.getByRole('button', { name: t(tab) }))
    await waitFor(() => expect(api.reports.incomeExpenses.mock.calls.at(-1)?.slice(5, 7))
      .toEqual(['2026-01-01', '2026-09-12']))
    expect(custom).toHaveClass('bg-primary')
  }
  await user.click(screen.getByRole('button', { name: t('reports.range6m') }))
  await waitFor(() => expect(api.reports.incomeExpenses.mock.calls.at(-1)?.slice(5, 7))
    .toEqual([undefined, undefined]))
  const count = api.reports.incomeExpenses.mock.calls.length
  await user.click(custom)
  await user.click(screen.getByRole('button', { name: t('transactions.filtersBar.reset') }))
  await user.click(screen.getByRole('button', { name: t('transactions.filtersBar.cancel') }))
  expect(api.reports.incomeExpenses).toHaveBeenCalledTimes(count)
  expect(screen.getByRole('button', { name: t('reports.range6m') })).toHaveClass('bg-primary')
  await user.click(custom)
  await user.click(screen.getByRole('button', { name: t('transactions.filtersBar.apply') }))
  await waitFor(() => expect(api.reports.incomeExpenses.mock.calls.at(-1)?.slice(5, 7))
    .toEqual(['2026-01-01', '2026-09-12']))
  await user.click(screen.getByRole('button', { name: t('reports.cashFlow') }))
  await waitFor(() => expect(api.reports.cashFlow).toHaveBeenCalled())
  expect(screen.queryByRole('button', { name: t('reports.customRange') })).not.toBeInTheDocument()
  expect(api.reports.cashFlow.mock.calls.at(-1)?.[0]).toBe(6)
  await user.click(screen.getByRole('button', { name: t('reports.netWorth') }))
  await user.click(screen.getByRole('button', { name: t('reports.customRange') }))
  await user.click(screen.getByRole('button', { name: t('transactions.filtersBar.apply') }))
  await waitFor(() => expect(api.reports.netWorth.mock.calls.at(-1)?.slice(-2))
    .toEqual(['2026-01-01', '2026-09-12']))
})

describe('Reports page: short preset and interval labels', () => {
  it('names a past preset in full on hover', async () => {
    const { user } = renderWithProviders(<ReportsPage />)
    await waitFor(() => expect(api.reports.netWorth).toHaveBeenCalled())

    await user.hover(screen.getByRole('button', { name: t('reports.range6m') }))

    expect(await screen.findByRole('tooltip')).toHaveTextContent(t('reports.rangeHintLast6m'))
  })

  it('names an interval in full on hover', async () => {
    const { user } = renderWithProviders(<ReportsPage />)
    await waitFor(() => expect(api.reports.netWorth).toHaveBeenCalled())

    await user.hover(screen.getByRole('button', { name: t('reports.intervalWeekly') }))

    expect(await screen.findByRole('tooltip')).toHaveTextContent(t('reports.intervalHintWeekly'))
  })

  it('names both period arrows in a styled hint, not a native title', async () => {
    const { user } = renderWithProviders(<ReportsPage />)
    await waitFor(() => expect(api.reports.netWorth).toHaveBeenCalled())
    for (const key of ['reports.periodPrev', 'reports.periodNext']) {
      expect(screen.getByRole('button', { name: t(key) })).not.toHaveAttribute('title')
    }
    // The next arrow is disabled at the current period, so step back first.
    await user.click(screen.getByRole('button', { name: t('reports.periodPrev') }))
    const next = screen.getByRole('button', { name: t('reports.periodNext') })
    await waitFor(() => expect(next).toBeEnabled())

    await user.hover(next)

    expect(await screen.findByRole('tooltip')).toHaveTextContent(t('reports.periodNext'))
  })

  it.each([
    ['reports.netWorth', 'reports.rangeYtd', 'reports.rangeHintYtd'],
    ['reports.netWorth', 'reports.range2y', 'reports.rangeHintLast24m'],
    ['reports.moneyMap', 'reports.range30d', 'reports.rangeHint30d'],
    ['reports.cashFlow', 'reports.range12m', 'reports.rangeHintNext12m'],
  ])('on %s, %s names itself in full', async (tab, label, hint) => {
    const { user } = renderWithProviders(<ReportsPage />)
    await waitFor(() => expect(api.reports.netWorth).toHaveBeenCalled())
    if (tab !== 'reports.netWorth') await user.click(screen.getByRole('button', { name: t(tab) }))

    await user.hover(await screen.findByRole('button', { name: t(label) }))

    expect(await screen.findByRole('tooltip')).toHaveTextContent(t(hint))
  })

  it('names Manage reports in a styled hint', async () => {
    const { user } = renderWithProviders(<ReportsPage />)
    await waitFor(() => expect(api.reports.netWorth).toHaveBeenCalled())
    const manage = screen.getByRole('button', { name: t('library.manageReports') })
    expect(manage).not.toHaveAttribute('title')

    await user.hover(manage)

    expect(await screen.findByRole('tooltip')).toHaveTextContent(t('library.manageReports'))
  })

  it('opens the Include estimate explanation from its "?" button', async () => {
    const { user } = renderWithProviders(<ReportsPage />)
    await waitFor(() => expect(api.reports.netWorth).toHaveBeenCalled())
    await user.click(screen.getByRole('button', { name: t('reports.cashFlow') }))
    await waitFor(() => expect(api.reports.cashFlow).toHaveBeenCalled())

    const help = screen.getByRole('button', { name: t('reports.includeEstimateHelp') })
    expect(help).not.toHaveAttribute('title')

    await user.hover(help)

    expect(await screen.findByRole('tooltip')).toHaveTextContent(t('reports.includeEstimateHelp'))
  })

  // A Radix tooltip ignores touch and closes on click, so the "?" used to do
  // nothing when clicked or tapped, and a phone had no way to read it.
  it('opens the Include estimate explanation on a click and a tap, without flipping the switch', async () => {
    const { user } = renderWithProviders(<ReportsPage />)
    await waitFor(() => expect(api.reports.netWorth).toHaveBeenCalled())
    await user.click(screen.getByRole('button', { name: t('reports.cashFlow') }))
    await waitFor(() => expect(api.reports.cashFlow).toHaveBeenCalled())

    const help = screen.getByRole('button', { name: t('reports.includeEstimateHelp') })
    const toggle = screen.getByRole('button', { name: t('reports.includeEstimate') })
    const pressed = toggle.getAttribute('aria-pressed')

    await user.click(help)
    expect(await screen.findByRole('dialog')).toHaveTextContent(t('reports.includeEstimateHelp'))
    await user.click(help)
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())

    await user.pointer([{ keys: '[TouchA]', target: help }])
    expect(await screen.findByRole('dialog')).toHaveTextContent(t('reports.includeEstimateHelp'))
    expect(toggle).toHaveAttribute('aria-pressed', pressed)
  })

  // docs/DESIGN.md asks a 44 px tap area on a phone; the 14 px icon keeps its size.
  it('gives the Include estimate "?" a 44 px tap area on a phone, clear of the switch label', async () => {
    const { user } = renderWithProviders(<ReportsPage />)
    await waitFor(() => expect(api.reports.netWorth).toHaveBeenCalled())
    await user.click(screen.getByRole('button', { name: t('reports.cashFlow') }))
    await waitFor(() => expect(api.reports.cashFlow).toHaveBeenCalled())

    const help = screen.getByRole('button', { name: t('reports.includeEstimateHelp') })
    expect(help).toHaveClass('relative', 'after:size-11', 'sm:after:hidden', 'max-sm:ms-2')
  })

  it('reads the Cash Flow presets as the coming months', async () => {
    const { user } = renderWithProviders(<ReportsPage />)
    await waitFor(() => expect(api.reports.netWorth).toHaveBeenCalled())
    await user.click(screen.getByRole('button', { name: t('reports.cashFlow') }))
    await waitFor(() => expect(api.reports.cashFlow).toHaveBeenCalled())

    await user.hover(screen.getByRole('button', { name: t('reports.range6m') }))

    expect(await screen.findByRole('tooltip')).toHaveTextContent(t('reports.rangeHintNext6m'))
  })
})

describe('Reports page — query failure', () => {
  it('surfaces a rejected custom range instead of showing stale numbers', async () => {
    const { user } = renderWithProviders(<ReportsPage />)
    await waitFor(() => expect(api.reports.netWorth).toHaveBeenCalledTimes(1))

    api.reports.netWorth.mockRejectedValueOnce({
      response: { data: { detail: 'Custom range is too wide (max 10 years)' } },
    })
    await user.click(screen.getByRole('button', { name: t('reports.customRange') }))
    await user.click(screen.getByRole('button', { name: t('transactions.filtersBar.apply') }))

    expect(await screen.findByText('Custom range is too wide (max 10 years)')).toBeInTheDocument()
    // The prior successful report must not linger under the error.
    expect(screen.queryByText(t('reports.trend'), { exact: false })).not.toBeInTheDocument()
    // Tabs and range controls stay usable so the user can correct the request.
    expect(screen.getByRole('button', { name: t('reports.range1y') })).toBeInTheDocument()
  })

  it('shows a generic fallback for a network failure and recovers via Retry', async () => {
    const { user } = renderWithProviders(<ReportsPage />)
    await waitFor(() => expect(api.reports.netWorth).toHaveBeenCalledTimes(1))

    api.reports.netWorth.mockRejectedValueOnce(new Error('network error'))
    await user.click(screen.getByRole('button', { name: t('reports.range6m') }))

    expect(await screen.findByText(t('reports.loadError'))).toBeInTheDocument()

    api.reports.netWorth.mockResolvedValueOnce(emptyReport('net_worth'))
    await user.click(screen.getByRole('button', { name: t('common.retry') }))

    await waitFor(() => expect(screen.queryByText(t('reports.loadError'))).not.toBeInTheDocument())
  })

  it('recovers by changing the range after a rejected selection', async () => {
    const { user } = renderWithProviders(<ReportsPage />)
    await waitFor(() => expect(api.reports.netWorth).toHaveBeenCalledTimes(1))

    api.reports.netWorth.mockRejectedValueOnce({ response: { data: { detail: 'end_date must be on or before today' } } })
    await user.click(screen.getByRole('button', { name: t('reports.customRange') }))
    await user.click(screen.getByRole('button', { name: t('transactions.filtersBar.apply') }))
    expect(await screen.findByText('end_date must be on or before today')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: t('reports.range6m') }))
    await waitFor(() => expect(screen.queryByText('end_date must be on or before today')).not.toBeInTheDocument())
    expect(screen.getByRole('button', { name: t('reports.range6m') })).toHaveClass('bg-primary')
  })
})

describe('Reports page, cash flow scenario', () => {
  const page = (workspace: { requestWorkspaceId: string; current: { id: string } | null }) => (
    <WorkspaceContext.Provider value={workspace as unknown as ContextType<typeof WorkspaceContext>}>
      <ReportsPage />
    </WorkspaceContext.Provider>
  )

  it('is pinned to the stored workspace while the workspace list is loading', async () => {
    const report = emptyReport('cash_flow')
    api.reports.cashFlowScenario.mockResolvedValue({
      ...report,
      meta: {
        ...report.meta,
        scenario: { runway_date: null, lowest_balance: '500.00', lowest_balance_date: '2026-09-20' },
      },
    })
    const { user, rerender } = renderWithProviders(page({ requestWorkspaceId: 'ws-1', current: null }))
    await user.click(await screen.findByRole('button', { name: t('reports.cashFlow') }))
    await user.click(await screen.findByText(t('reports.cashScenario.title')))
    fireEvent.change(screen.getByLabelText(t('reports.cashScenario.from')), { target: { value: '2026-09-20' } })
    fireEvent.change(screen.getByLabelText(t('reports.cashScenario.to')), { target: { value: '2026-09-25' } })
    fireEvent.change(screen.getByLabelText(t('reports.cashScenario.amount', { currency: 'USD' })), { target: { value: '100' } })
    await user.click(screen.getByRole('button', { name: t('reports.cashScenario.compare') }))
    await screen.findByRole('table')
    expect(api.reports.cashFlowScenario.mock.calls[0][1]).toBe('ws-1')

    // The list arrives and confirms the same workspace: the form is kept.
    rerender(page({ requestWorkspaceId: 'ws-1', current: { id: 'ws-1' } }))
    expect(screen.getByRole('table')).toBeInTheDocument()
    expect(screen.getByLabelText(t('reports.cashScenario.from'))).toHaveValue('2026-09-20')

    // Another workspace starts an empty form.
    rerender(page({ requestWorkspaceId: 'ws-2', current: { id: 'ws-2' } }))
    expect(screen.getByLabelText(t('reports.cashScenario.from'))).toHaveValue('')
  })
})

describe('Reports page, cash-flow runway', () => {
  async function openCashFlow(meta: Partial<ReportResponse['meta']>) {
    const report = emptyReport('cash_flow')
    api.reports.cashFlow.mockResolvedValue({ ...report, meta: { ...report.meta, ...meta } })
    const { user } = renderWithProviders(<ReportsPage />)
    await waitFor(() => expect(api.reports.netWorth).toHaveBeenCalled())
    await user.click(screen.getByRole('button', { name: t('reports.cashFlow') }))
    return screen.findByTestId('cash-flow-runway')
  }

  it('names the day the balance goes negative and its lowest point', async () => {
    const callout = await openCashFlow({
      runway_date: '2099-10-05',
      lowest_balance: -500,
      lowest_balance_date: '2099-12-20',
    })

    expect(callout).toHaveTextContent(t('reports.runwayNegativeOn', { date: 'Oct 5, 2099' }))
    expect(callout).toHaveTextContent('-$500.00')
    // Only the crossing date is shown: a second date next to the amount reads
    // as part of the same sentence rather than as the bottom of the dip.
    expect(callout).not.toHaveTextContent('Dec 20')
  })

  it('reads today in the workspace timezone, not the browser one', async () => {
    // 23:30 UTC on the 13th is already the 14th fourteen hours ahead, so the
    // same crossing date is "already negative" there and still ahead in UTC.
    vi.useFakeTimers({ shouldAdvanceTime: true })
    vi.setSystemTime(new Date('2026-10-13T23:30:00Z'))
    try {
      api.timezones.list.mockResolvedValue({ timezones: [], default: 'Pacific/Kiritimati' })
      const ahead = await openCashFlow({
        runway_date: '2026-10-14',
        lowest_balance: -10,
        lowest_balance_date: '2026-10-14',
      })
      await waitFor(() => expect(ahead).toHaveTextContent(t('reports.runwayAlreadyNegative')))

      cleanup()
      api.timezones.list.mockResolvedValue({ timezones: [], default: 'UTC' })
      const behind = await openCashFlow({
        runway_date: '2026-10-14',
        lowest_balance: -10,
        lowest_balance_date: '2026-10-14',
      })
      await waitFor(() =>
        expect(behind).toHaveTextContent(t('reports.runwayNegativeOn', { date: 'Oct 14' })),
      )
    } finally {
      vi.useRealTimers()
      api.timezones.list.mockResolvedValue({ timezones: [], default: null })
    }
  })

  it('says the balance is already negative rather than naming today', async () => {
    const callout = await openCashFlow({
      runway_date: '2020-01-02',
      lowest_balance: -500,
      lowest_balance_date: '2020-01-31',
    })

    expect(callout).toHaveTextContent(t('reports.runwayAlreadyNegative'))
    expect(callout).not.toHaveTextContent(t('reports.runwayNegativeOn', { date: 'Jan 2' }))
  })

  it.each([
    [400, '$400.00'],
    [0, '$0.00'],
  ])('reports a lowest balance of %d as never going below zero', async (lowest, amount) => {
    const callout = await openCashFlow({
      runway_date: null,
      lowest_balance: lowest,
      lowest_balance_date: '2026-12-01',
    })

    expect(callout).toHaveTextContent(t('reports.lowestBalance'))
    expect(callout).toHaveTextContent(amount)
    expect(callout).toHaveTextContent('Dec 1')
  })

  it('is not shown on the other tabs', async () => {
    api.reports.netWorth.mockResolvedValue({
      ...emptyReport('net_worth'),
      meta: { ...emptyReport('net_worth').meta, lowest_balance: 1, lowest_balance_date: '2026-10-01' },
    })
    renderWithProviders(<ReportsPage />)
    await screen.findAllByText('$1,000.00')

    expect(screen.queryByTestId('cash-flow-runway')).not.toBeInTheDocument()
  })
})

describe('Reports page, cash-flow starting balance', () => {
  async function openCashFlow(heldInstallments: number | null) {
    const report = emptyReport('cash_flow')
    api.reports.cashFlow.mockResolvedValue({
      ...report,
      summary: {
        ...report.summary,
        breakdowns: [
          { key: 'startingBalance', label: 'Starting Balance', value: 2400, color: '#6366F1' },
          { key: 'projectedExpenses', label: 'Projected Expenses', value: 1400, color: '#F43F5E' },
        ],
      },
      meta: { ...report.meta, held_installments: heldInstallments },
    })
    const { user } = renderWithProviders(<ReportsPage />)
    await waitFor(() => expect(api.reports.netWorth).toHaveBeenCalled())
    await user.click(screen.getByRole('button', { name: t('reports.cashFlow') }))
    await screen.findByText(privacy.on ? t('reports.startingBalance') : '$2,400.00')
  }

  it('says how much of the card installments still to be billed it leaves out', async () => {
    await openCashFlow(1400)

    const hint = screen.getByTestId('cash-flow-held-installments')
    expect(hint).toHaveTextContent(t('reports.startingBalanceHeld', { amount: '$1,400.00' }))
  })

  it.each([
    [0, '$0.00'],
    [-600, '-$600.00'],
  ])('keeps the note when the start is %d', async (start, shown) => {
    const report = emptyReport('cash_flow')
    api.reports.cashFlow.mockResolvedValue({
      ...report,
      summary: {
        ...report.summary,
        breakdowns: [
          { key: 'startingBalance', label: 'Starting Balance', value: start, color: '#6366F1' },
        ],
      },
      meta: { ...report.meta, held_installments: 400 },
    })
    const { user } = renderWithProviders(<ReportsPage />)
    await waitFor(() => expect(api.reports.netWorth).toHaveBeenCalled())
    await user.click(screen.getByRole('button', { name: t('reports.cashFlow') }))

    const hint = await screen.findByTestId('cash-flow-held-installments')
    expect(hint).toHaveTextContent('$400.00')
    expect(hint.parentElement).toHaveTextContent(shown)
    expect(screen.getByText(t('reports.startingBalance'))).toBeInTheDocument()
  })

  it('hides the note in privacy mode', async () => {
    privacy.on = true
    await openCashFlow(1400)

    expect(screen.queryByTestId('cash-flow-held-installments')).not.toBeInTheDocument()
    expect(screen.queryByText(/1,400/)).not.toBeInTheDocument()
  })

  it.each([null, 0, -50])('says nothing when there are none (%s)', async (held) => {
    await openCashFlow(held)

    expect(screen.queryByTestId('cash-flow-held-installments')).not.toBeInTheDocument()
  })
})

describe('Reports page: month presets and period navigation (issue #519)', () => {
  it('offers This Month and Last Month with exact month windows', async () => {
    const { user } = renderWithProviders(<ReportsPage />)
    expect(await screen.findByRole('heading', { name: 'Net Worth' })).toBeInTheDocument()

    // The default preset (1Y) keeps the API-anchored window: no explicit dates.
    await waitFor(() => expect(api.reports.netWorth.mock.calls.at(-1)?.slice(-2)).toEqual([undefined, undefined]))

    await user.click(screen.getByRole('button', { name: 'This Month' }))
    expect(api.reports.netWorth.mock.calls.at(-1)?.slice(-2)).toEqual(['2026-09-01', '2026-09-12'])
    expect(screen.getByTestId('reports-period-label')).toHaveTextContent('September 2026')

    await user.click(screen.getByRole('button', { name: 'Last Month' }))
    expect(api.reports.netWorth.mock.calls.at(-1)?.slice(-2)).toEqual(['2026-08-01', '2026-08-31'])
    expect(screen.getByTestId('reports-period-label')).toHaveTextContent('August 2026')
  })

  it('asks for projections on This Month but not on a custom range (issue #1408)', async () => {
    const { user } = renderWithProviders(<ReportsPage />)
    await screen.findByRole('heading', { name: 'Net Worth' })
    await user.click(screen.getByRole('button', { name: t('reports.incomeExpenses') }))

    await user.click(screen.getByRole('button', { name: 'This Month' }))
    await waitFor(() => expect(api.reports.incomeExpenses.mock.calls.at(-1)?.slice(5)).toEqual([
      '2026-09-01', '2026-09-12', true,
    ]))

    await user.click(screen.getByRole('button', { name: t('reports.customRange') }))
    await user.click(screen.getByRole('button', { name: t('transactions.filtersBar.apply') }))
    await waitFor(() => expect(api.reports.incomeExpenses.mock.calls.at(-1)?.slice(5)).toEqual([
      '2026-01-01', '2026-09-12', false,
    ]))
  })

  it('steps the active period back and forward with the arrows', async () => {
    const { user } = renderWithProviders(<ReportsPage />)
    await screen.findByRole('heading', { name: 'Net Worth' })
    await user.click(screen.getByRole('button', { name: 'This Month' }))

    const prev = screen.getByRole('button', { name: 'Previous period' })
    const next = screen.getByRole('button', { name: 'Next period' })
    expect(next).toBeDisabled()

    await user.click(prev)
    expect(screen.getByTestId('reports-period-label')).toHaveTextContent('August 2026')
    expect(api.reports.netWorth.mock.calls.at(-1)?.slice(-2)).toEqual(['2026-08-01', '2026-08-31'])
    expect(next).not.toBeDisabled()

    await user.click(next)
    expect(screen.getByTestId('reports-period-label')).toHaveTextContent('September 2026')
    expect(api.reports.netWorth.mock.calls.at(-1)?.slice(-2)).toEqual(['2026-09-01', '2026-09-12'])
    expect(next).toBeDisabled()
  })

  it('steps a macro preset back by a whole window and labels the covered span', async () => {
    const { user } = renderWithProviders(<ReportsPage />)
    await screen.findByRole('heading', { name: 'Net Worth' })
    await user.click(screen.getByRole('button', { name: '6M' }))

    expect(screen.getByTestId('reports-period-label')).toHaveTextContent('6M')
    await user.click(screen.getByRole('button', { name: 'Previous period' }))

    expect(api.reports.netWorth.mock.calls.at(-1)?.slice(-2)).toEqual(['2025-08-01', '2026-02-28'])
    expect(screen.getByTestId('reports-period-label')).toHaveTextContent('Aug 2025 - Feb 2026')
  })

  it('uses the current fallback window after overlapping tab switches', async () => {
    saveReportsRange('net_worth', {
      rangeKey: '6m', from: '', to: '', interval: 'monthly', periodOffset: 0,
    })
    saveReportsRange('income_expenses', {
      rangeKey: '2y', from: '', to: '', interval: 'yearly', periodOffset: -1,
    })
    const { user } = renderWithProviders(<ReportsPage />)
    await screen.findByRole('heading', { name: 'Net Worth' })
    const income = screen.getByRole('button', { name: t('reports.incomeExpenses') })
    const moneyMap = screen.getByRole('button', { name: t('reports.moneyMap') })

    // Both clicks happen before the first transition commits. Money Map
    // cannot use 2Y, so it must discard that preset's stepped-back window too.
    act(() => {
      fireEvent.click(income)
      fireEvent.click(moneyMap)
    })
    await screen.findByRole('heading', { name: t('reports.moneyMap') })
    await waitFor(() => expect(api.reports.incomeExpenses).toHaveBeenCalled())
    expect(api.reports.incomeExpenses.mock.calls.at(-1)?.slice(5, 7)).toEqual([undefined, undefined])
    expect(screen.getByTestId('reports-period-label')).toHaveTextContent('3M')
    expect(screen.getByRole('button', { name: 'Next period' })).toBeDisabled()
    expect(loadReportsRange('money_map')).toMatchObject({ rangeKey: '3m', periodOffset: 0 })

    await user.click(screen.getByRole('button', { name: 'Previous period' }))
    expect(api.reports.incomeExpenses.mock.calls.at(-1)?.slice(5, 7)).toEqual(['2026-02-01', '2026-05-31'])
    expect(screen.getByRole('button', { name: 'Next period' })).not.toBeDisabled()
    await user.click(screen.getByRole('button', { name: 'Next period' }))
    expect(screen.getByRole('button', { name: 'Next period' })).toBeDisabled()

    // Reopening the tab must not restore the discarded offset from storage.
    await user.click(screen.getByRole('button', { name: t('reports.netWorth') }))
    await user.click(moneyMap)
    expect(screen.getByTestId('reports-period-label')).toHaveTextContent('3M')
    expect(screen.getByRole('button', { name: 'Next period' })).toBeDisabled()
  })

  it('preserves a remembered stepped window when the picked preset is valid', async () => {
    saveReportsRange('income_expenses', {
      rangeKey: '6m', from: '', to: '', interval: 'monthly', periodOffset: -1,
    })
    const { user } = renderWithProviders(<ReportsPage />)
    await screen.findByRole('heading', { name: 'Net Worth' })
    await user.click(screen.getByRole('button', { name: t('reports.incomeExpenses') }))
    await waitFor(() => expect(api.reports.incomeExpenses).toHaveBeenCalled())
    expect(api.reports.incomeExpenses.mock.calls.at(-1)?.slice(5, 7)).toEqual(['2025-08-01', '2026-02-28'])
    expect(screen.getByRole('button', { name: 'Next period' })).not.toBeDisabled()
    expect(loadReportsRange('income_expenses')).toMatchObject({ rangeKey: '6m', periodOffset: -1 })
  })

  it('does not carry a stepped window into the Cash Flow forecast', async () => {
    const { user } = renderWithProviders(<ReportsPage />)
    await screen.findByRole('heading', { name: 'Net Worth' })
    await user.click(screen.getByRole('button', { name: '6M' }))
    await user.click(screen.getByRole('button', { name: 'Previous period' }))

    await user.click(screen.getByRole('button', { name: t('reports.cashFlow') }))
    await waitFor(() => expect(api.reports.cashFlow).toHaveBeenCalled())

    expect(api.reports.cashFlow.mock.calls.at(-1)?.[0]).toBe(6)
  })

  it('hides period navigation on the forward-only Cash Flow tab', async () => {
    const { user } = renderWithProviders(<ReportsPage />)
    await screen.findByRole('heading', { name: 'Net Worth' })
    expect(screen.getByRole('button', { name: 'Previous period' })).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: t('reports.cashFlow') }))
    expect(screen.queryByRole('button', { name: 'Previous period' })).not.toBeInTheDocument()
    expect(screen.queryByTestId('reports-period-nav')).not.toBeInTheDocument()
  })
})

describe('Reports page - year picker (issue #765)', () => {
  beforeEach(() => {
    api.reports.dataRange.mockResolvedValue({ min_date: '2023-04-10', max_date: '2026-09-12' })
  })

  it('lists every year from this year back to the oldest transaction', async () => {
    const { user } = renderWithProviders(<ReportsPage />)
    const trigger = await screen.findByRole('button', { name: t('reports.year') })
    await user.click(trigger)
    await screen.findByRole('button', { name: '2026' })
    expect(screen.getByRole('button', { name: '2025' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '2024' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '2023' })).toBeInTheDocument()
  })

  it('commits the picked past year as a Jan 1 to Dec 31 range', async () => {
    const { user } = renderWithProviders(<ReportsPage />)
    const trigger = await screen.findByRole('button', { name: t('reports.year') })
    await user.click(trigger)
    await user.click(await screen.findByRole('button', { name: '2023' }))

    // Full calendar year: 364 days, ceil(364/30) = 13 monthly buckets.
    expect(api.reports.netWorth).toHaveBeenCalledWith(
      13, 'monthly', undefined, undefined, undefined, '2023-01-01', '2023-12-31',
    )
    // The custom segment is now the active range and shows the span.
    expect(screen.getByRole('button', { name: t('reports.customRange') })).toHaveClass('bg-primary')
    expect(screen.getByRole('button', { name: t('reports.customRange') })).toHaveTextContent('Jan 01 - Dec 31')
    // The trigger highlights the year that is currently on screen.
    expect(screen.getByRole('button', { name: `${t('reports.year')} 2023` })).toHaveClass('bg-primary')
  })

  it('ends the current year at today', async () => {
    const { user } = renderWithProviders(<ReportsPage />)
    const trigger = await screen.findByRole('button', { name: t('reports.year') })
    await user.click(trigger)
    await user.click(await screen.findByRole('button', { name: '2026' }))

    // Jan 1 through today (2026-09-12): 254 days, ceil(254/30) = 9.
    expect(api.reports.netWorth).toHaveBeenCalledWith(
      9, 'monthly', undefined, undefined, undefined, '2026-01-01', '2026-09-12',
    )
  })

  it('hides the picker when the data spans a single year', async () => {
    // Two phases: the same widget shows for multi-year data and disappears
    // once the data no longer covers a previous year.
    renderWithProviders(<ReportsPage />)
    await screen.findByRole('button', { name: t('reports.year') })
    cleanup()

    api.reports.dataRange.mockResolvedValue({ min_date: '2026-01-05', max_date: '2026-09-12' })
    renderWithProviders(<ReportsPage />)
    await screen.findByRole('heading', { name: 'Net Worth' })
    expect(screen.queryByRole('button', { name: t('reports.year') })).not.toBeInTheDocument()
  })

  it('hides the picker when the data range fails to load', async () => {
    renderWithProviders(<ReportsPage />)
    await screen.findByRole('button', { name: t('reports.year') })
    cleanup()

    api.reports.dataRange.mockRejectedValue(new Error('network down'))
    renderWithProviders(<ReportsPage />)
    await screen.findByRole('heading', { name: 'Net Worth' })
    expect(screen.queryByRole('button', { name: t('reports.year') })).not.toBeInTheDocument()
  })

  it('is not offered on the forward-only Cash Flow tab', async () => {
    const { user } = renderWithProviders(<ReportsPage />)
    const trigger = await screen.findByRole('button', { name: t('reports.year') })
    expect(trigger).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: t('reports.cashFlow') }))
    await screen.findByRole('heading', { name: t('reports.cashFlow') })
    expect(screen.queryByRole('button', { name: t('reports.year') })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: `${t('reports.year')} 2026` })).not.toBeInTheDocument()
  })
})

describe('Reports page, cash-flow bars end at net flow (issue #1241)', () => {
  const INFLOW_COLOR = 'var(--chart-income)'
  const OUTFLOW_COLOR = 'var(--chart-expense)'

  // Bars grow in over animation frames. Report every frame as long past the
  // animation so the chart lands on its final geometry straight away.
  beforeEach(() => {
    vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) =>
      setTimeout(() => callback(performance.now() + 60_000), 0))
    vi.stubGlobal('cancelAnimationFrame', (id: number) => clearTimeout(id))
  })
  afterEach(() => vi.unstubAllGlobals())

  type Segment = { y: number; height: number; rounded: boolean }
  type Column = { x: number; width: number; inflow?: Segment; outflow?: Segment }

  function report(type: string, trend: Array<{ date: string; breakdowns: Record<string, number> }>, seriesKeys: string[] = []) {
    const base = emptyReport(type)
    return {
      ...base,
      meta: { ...base.meta, series_keys: seriesKeys },
      trend: trend.map((point) => ({ ...point, value: 0, change: null })),
    }
  }

  async function openTab(tab?: string) {
    const { user, container } = renderWithProviders(<ReportsPage />)
    await waitFor(() => expect(api.reports.netWorth).toHaveBeenCalled())
    if (tab) await user.click(screen.getByRole('button', { name: t(tab) }))
    return container
  }

  async function openCashFlowBars(periods: Array<[date: string, inflow: number, outflow: number]>) {
    api.reports.cashFlow.mockResolvedValue(
      report('cash_flow', periods.map(([date, inflow, outflow]) => ({ date, breakdowns: { inflow, outflow } }))),
    )
    return barChart(await openTab('reports.cashFlow'))
  }

  // Tabs draw other charts too (balance projection, composition); the
  // stacked bars live in their own one.
  function barChart(container: HTMLElement) {
    return waitFor(() => {
      const found = Array.from(container.querySelectorAll<HTMLElement>('.recharts-wrapper'))
        .find((wrapper) => wrapper.querySelector('.recharts-bar'))
      expect(found).toBeDefined()
      return found!
    })
  }

  function zeroLine(chart: HTMLElement) {
    return Number(chart.querySelector('.recharts-reference-line-line')!.getAttribute('y1'))
  }

  // Recharts draws a downward bar with a negative height; normalise to a top edge.
  function box(path: Element) {
    const y = Number(path.getAttribute('y'))
    const height = Number(path.getAttribute('height'))
    return { y: Math.min(y, y + height), height: Math.abs(height) }
  }

  function columns(chart: HTMLElement): Column[] {
    const byX = new Map<number, Column>()
    for (const path of chart.querySelectorAll('.recharts-bar-rectangle path')) {
      const x = Number(path.getAttribute('x'))
      const column = byX.get(x) ?? { x, width: Number(path.getAttribute('width')) }
      const segment: Segment = { ...box(path), rounded: path.getAttribute('d')!.includes('A') }
      if (path.getAttribute('fill') === 'var(--chart-income)') column.inflow = segment
      else column.outflow = segment
      byX.set(x, column)
    }
    return [...byX.values()].sort((a, b) => a.x - b.x)
  }

  // jsdom has no layout, which leaves Recharts unable to map the pointer to a
  // period. Give the chart the same box the test viewport renders it at.
  function hoverAt(chart: HTMLElement, clientX: number) {
    Object.defineProperties(chart, {
      offsetWidth: { configurable: true, value: 800 },
      offsetHeight: { configurable: true, value: 300 },
      getBoundingClientRect: { configurable: true, value: () => DOMRect.fromRect({ width: 800, height: 300 }) },
    })
    fireEvent.mouseMove(chart, { clientX, clientY: 100 })
    return chart.querySelector<HTMLElement>('.recharts-tooltip-wrapper')!
  }

  async function hoverColumn(chart: HTMLElement, column: Column) {
    const tooltip = hoverAt(chart, column.x + column.width / 2)
    await waitFor(() => expect(tooltip).not.toBeEmptyDOMElement())
    return tooltip
  }

  function periodX(chart: HTMLElement, date: string) {
    const tick = Array.from(chart.querySelectorAll('.recharts-xAxis-tick-labels text'))
      .find((text) => text.textContent === date)!
    return Number(tick.getAttribute('x'))
  }

  it('ends a surplus above zero, a deficit below it and break-even exactly on it', async () => {
    const chart = await openCashFlowBars([
      ['2026-10-01', 3000, 2500],
      ['2026-11-01', 2500, 3000],
      ['2026-12-01', 2000, 2000],
    ])

    await waitFor(() => {
      const zero = zeroLine(chart)
      const [surplus, deficit, breakEven] = columns(chart)
      const pxPerUnit = surplus.inflow!.height / 3000

      expect(surplus.inflow!.y).toBeCloseTo(zero - 500 * pxPerUnit)
      expect(deficit.inflow!.y).toBeCloseTo(zero + 500 * pxPerUnit)
      expect(breakEven.inflow!.y).toBeCloseTo(zero)
    })
  })

  it('keeps the inflow and outflow segments at their own lengths, stacked without a gap', async () => {
    const chart = await openCashFlowBars([['2026-10-01', 3000, 2500]])

    await waitFor(() => {
      const [{ inflow, outflow }] = columns(chart)

      expect(inflow!.height / outflow!.height).toBeCloseTo(3000 / 2500)
      expect(outflow!.y).toBeCloseTo(inflow!.y + inflow!.height)
    })
  })

  it('rounds whichever segment ends at net flow', async () => {
    const chart = await openCashFlowBars([
      ['2026-10-01', 3000, 2500],
      ['2026-11-01', 0, 1000],
    ])

    await waitFor(() => {
      const zero = zeroLine(chart)
      const [mixed, outflowOnly] = columns(chart)

      expect(mixed.inflow!.rounded).toBe(true)
      expect(mixed.outflow!.rounded).toBe(false)
      expect(outflowOnly.inflow).toBeUndefined()
      expect(outflowOnly.outflow!.rounded).toBe(true)
      expect(outflowOnly.outflow!.y).toBeGreaterThan(zero)
    })
  })

  it('lists inflow, outflow and a net flow coloured by its sign in the tooltip', async () => {
    const chart = await openCashFlowBars([
      ['2026-10-01', 3000, 2500],
      ['2026-11-01', 2500, 3000],
    ])
    let surplus!: Column
    let deficit!: Column
    await waitFor(() => {
      ;[surplus, deficit] = columns(chart)
      expect(deficit).toBeDefined()
    })

    let tooltip = await hoverColumn(chart, deficit)
    expect(tooltip).toHaveTextContent('2026-11-01')
    expect(within(tooltip).getByText(`${t('reports.inflow')}: $2,500.00`)).toHaveStyle({ color: INFLOW_COLOR })
    expect(within(tooltip).getByText(`${t('reports.outflow')}: -$3,000.00`)).toHaveStyle({ color: OUTFLOW_COLOR })
    expect(within(tooltip).getByText(`${t('reports.netFlow')}: -$500.00`)).toHaveStyle({ color: OUTFLOW_COLOR })

    tooltip = await hoverColumn(chart, surplus)
    await waitFor(() => expect(tooltip).toHaveTextContent('2026-10-01'))
    expect(within(tooltip).getByText(`${t('reports.netFlow')}: $500.00`)).toHaveStyle({ color: INFLOW_COLOR })
  })

  it('lists both amounts in the tooltip when a period has only one of them', async () => {
    const chart = await openCashFlowBars([
      ['2026-10-01', 1200, 0],
      ['2026-11-01', 0, 800],
    ])
    let inflowOnly!: Column
    let outflowOnly!: Column
    await waitFor(() => {
      ;[inflowOnly, outflowOnly] = columns(chart)
      expect(outflowOnly).toBeDefined()
    })

    let tooltip = await hoverColumn(chart, inflowOnly)
    expect(within(tooltip).getByText(`${t('reports.inflow')}: $1,200.00`)).toBeInTheDocument()
    expect(within(tooltip).getByText(`${t('reports.outflow')}: $0.00`)).toHaveStyle({ color: OUTFLOW_COLOR })
    expect(within(tooltip).getByText(`${t('reports.netFlow')}: $1,200.00`)).toBeInTheDocument()

    tooltip = await hoverColumn(chart, outflowOnly)
    await waitFor(() => expect(tooltip).toHaveTextContent('2026-11-01'))
    expect(within(tooltip).getByText(`${t('reports.inflow')}: $0.00`)).toHaveStyle({ color: INFLOW_COLOR })
    expect(within(tooltip).getByText(`${t('reports.outflow')}: -$800.00`)).toBeInTheDocument()
    expect(within(tooltip).getByText(`${t('reports.netFlow')}: -$800.00`)).toBeInTheDocument()
  })

  it('lists the outflow in the tooltip even when the range has none to draw', async () => {
    const chart = await openCashFlowBars([['2026-10-01', 1200, 0]])
    let column!: Column
    await waitFor(() => {
      ;[column] = columns(chart)
      expect(column.inflow).toBeDefined()
    })
    expect(column.outflow).toBeUndefined()

    const tooltip = await hoverColumn(chart, column)
    expect(within(tooltip).getByText(`${t('reports.outflow')}: $0.00`)).toBeInTheDocument()
  })

  it('shows a zero net flow in the tooltip for a break-even period', async () => {
    const chart = await openCashFlowBars([['2026-10-01', 2000, 2000]])
    let column!: Column
    await waitFor(() => {
      ;[column] = columns(chart)
      expect(column.inflow!.y).toBeCloseTo(zeroLine(chart))
    })

    const tooltip = await hoverColumn(chart, column)
    expect(within(tooltip).getByText(`${t('reports.netFlow')}: $0.00`)).toHaveStyle({ color: 'var(--muted-foreground)' })
  })

  it('leaves a month with no cash flow empty, without a bar or a tooltip', async () => {
    const chart = await openCashFlowBars([
      ['2026-10-01', 3000, 2500],
      ['2026-11-01', 0, 0],
      ['2026-12-01', 2500, 3000],
    ])
    let surplus!: Column
    await waitFor(() => {
      const drawn = columns(chart)
      expect(drawn.map(({ x, width }) => x + width / 2)).toEqual([
        periodX(chart, '2026-10-01'),
        periodX(chart, '2026-12-01'),
      ])
      ;[surplus] = drawn
    })

    const tooltip = await hoverColumn(chart, surplus)
    expect(tooltip).toHaveTextContent('2026-10-01')

    hoverAt(chart, periodX(chart, '2026-11-01'))
    await waitFor(() => expect(tooltip).toBeEmptyDOMElement())
  })

  it('draws no bars and no tooltip when the whole range has no cash flow', async () => {
    api.reports.cashFlow.mockResolvedValue(report('cash_flow', [
      { date: '2026-10-01', breakdowns: { inflow: 0, outflow: 0 } },
      { date: '2026-11-01', breakdowns: { inflow: 0, outflow: 0 } },
    ]))
    const container = await openTab('reports.cashFlow')
    // The balance projection is the tab's area chart; the other one holds the bars.
    const chart = await waitFor(() => {
      const found = Array.from(container.querySelectorAll<HTMLElement>('.recharts-wrapper'))
        .find((wrapper) => !wrapper.querySelector('.recharts-area') && wrapper.querySelector('.recharts-xAxis-tick-labels text'))
      expect(found).toBeDefined()
      return found!
    })

    expect(chart.querySelectorAll('.recharts-bar-rectangle path')).toHaveLength(0)
    const tooltip = hoverAt(chart, periodX(chart, '2026-10-01'))
    await new Promise((resolve) => setTimeout(resolve, 50))
    expect(tooltip).toBeEmptyDOMElement()
  })

  it('masks every tooltip amount in privacy mode', async () => {
    privacy.on = true
    const chart = await openCashFlowBars([['2026-10-01', 3000, 2500]])
    let column!: Column
    await waitFor(() => {
      ;[column] = columns(chart)
      expect(column.outflow).toBeDefined()
    })

    const tooltip = await hoverColumn(chart, column)
    expect(within(tooltip).getByText(`${t('reports.inflow')}: ••••`)).toBeInTheDocument()
    expect(within(tooltip).getByText(`${t('reports.outflow')}: ••••`)).toBeInTheDocument()
    expect(within(tooltip).getByText(`${t('reports.netFlow')}: ••••`)).toBeInTheDocument()
    expect(tooltip).not.toHaveTextContent('$')
  })

  it('keeps the Net Worth bars stacked by sign, without a net flow row', async () => {
    api.reports.netWorth.mockResolvedValue(
      report('net_worth', [{ date: '2026-08-01', breakdowns: { accounts: 3000, liabilities: 2500 } }], ['accounts', 'liabilities']),
    )
    const chart = await barChart(await openTab())
    const segments = () => Array.from(chart.querySelectorAll('.recharts-bar-rectangle path'), box)
      .sort((a, b) => a.y - b.y)
    await waitFor(() => {
      const zero = zeroLine(chart)
      const [assets, debt] = segments()

      expect(assets.y + assets.height).toBeCloseTo(zero)
      expect(debt.y).toBeCloseTo(zero)
      expect(assets.height / debt.height).toBeCloseTo(3000 / 2500)
    })

    const path = chart.querySelector('.recharts-bar-rectangle path')!
    const tooltip = await hoverColumn(chart, {
      x: Number(path.getAttribute('x')),
      width: Number(path.getAttribute('width')),
    })
    expect(tooltip).toHaveTextContent(`${t('reports.accounts')}: $3,000.00`)
    expect(tooltip).toHaveTextContent(`${t('reports.liabilities')}: -$2,500.00`)
    expect(tooltip).not.toHaveTextContent(t('reports.netFlow'))
    expect(screen.queryByTestId('cash-flow-net')).not.toBeInTheDocument()
  })
})

describe('Reports page arranged from the library', () => {
  // The tab bar is the row that ends with the button to choose reports.
  const tabs = () =>
    within(screen.getByRole('button', { name: t('library.manageReports') }).parentElement!)
      .getAllByRole('button')
      .map((b) => b.textContent)
      .filter((label) => REPORT_LABELS.includes(label ?? ''))
  const REPORT_LABELS = ['Net Worth', 'Income vs Expenses', 'Cash Flow', 'Money Map']

  it('lists the reports someone kept, in their order, and opens on the first', async () => {
    layouts.saved = { reports: [{ id: 'cash_flow' }, { id: 'income_expenses' }] }
    renderWithProviders(<ReportsPage />)
    await waitFor(() => expect(tabs()).toEqual(['Cash Flow', 'Income vs Expenses']))
    await waitFor(() => expect(api.reports.cashFlow).toHaveBeenCalled())
    // A report left out never loads.
    expect(api.reports.netWorth).not.toHaveBeenCalled()
  })

  it('lists all four by default', async () => {
    renderWithProviders(<ReportsPage />)
    await waitFor(() => expect(tabs()).toEqual(REPORT_LABELS))
  })
})

describe('Reports page controls on a phone', () => {
  const matchMedia = window.matchMedia

  beforeEach(() => {
    vi.spyOn(window, 'matchMedia').mockImplementation((query) => ({
      ...matchMedia(query),
      matches: query === '(width < 40rem)',
    }))
  })

  afterEach(() => vi.mocked(window.matchMedia).mockRestore())

  it('lets users change the report, year, and interval with the compact controls', async () => {
    dateFormat.locale = 'en-GB'
    api.reports.dataRange.mockResolvedValue({ min_date: '2024-01-01', max_date: '2026-09-12' })
    const { user } = renderWithProviders(<ReportsPage />)
    const report = screen.getByRole('combobox', { name: t('nav.reports') })
    const range = screen.getByRole('combobox', { name: t('assets.colDates') })
    const interval = screen.getByRole('combobox', { name: t('recurring.frequency') })

    expect(screen.getByRole('heading', { name: t('nav.reports'), level: 1 })).toBeInTheDocument()
    expect(within(report).getByRole('option', { name: t('reports.moneyMap') })).toBeInTheDocument()
    expect(within(interval).getByRole('option', { name: t('assets.monthly') })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: t('reports.customRange') })).toBeInTheDocument()
    await within(range).findByRole('option', { name: '2024' })
    await user.selectOptions(range, 'year:2024')
    await user.selectOptions(interval, 'weekly')
    expect(range).toHaveValue('year:2024')
    expect(screen.getByTestId('reports-period-label')).toHaveTextContent('01 Jan 2024 - 31 Dec 2024')
    expect(interval).toHaveValue('weekly')

    await user.selectOptions(report, 'cash_flow')
    await waitFor(() => expect(api.reports.cashFlow).toHaveBeenCalled())
    expect(screen.queryByRole('button', { name: t('reports.customRange') })).not.toBeInTheDocument()
    expect(within(range).queryByRole('option', { name: '2024' })).not.toBeInTheDocument()
    expect(within(interval).queryByRole('option', { name: t('assets.yearly') })).not.toBeInTheDocument()
  })

  it('names the stepped window by the financial month dates it asks for', async () => {
    const workspace = {
      current: { id: 'ws-1', financial_month_mode: 'fixed_day', financial_month_day: 21 },
      canWrite: true,
      hasModule: () => true,
    }
    const { user } = renderWithProviders(
      <WorkspaceContext.Provider value={workspace as unknown as ContextType<typeof WorkspaceContext>}>
        <ReportsPage />
      </WorkspaceContext.Provider>,
    )
    await user.click(screen.getByRole('button', { name: t('reports.periodPrev') }))
    await waitFor(() => expect(api.reports.netWorth.mock.lastCall?.[6]).toBeDefined())
    const [start, end] = api.reports.netWorth.mock.lastCall!.slice(5, 7) as string[]
    const written = (day: string) =>
      new Intl.DateTimeFormat('en-US', { month: 'short', day: 'numeric', year: 'numeric' }).format(new Date(`${day}T00:00:00`))
    const label = screen.getByTestId('reports-period-label')
    expect(end.slice(-2)).toBe('20')
    expect(label).toHaveTextContent(written(start))
    expect(label).toHaveTextContent(written(end))
  })

  it('asks again, showing nothing of the old rule, once the rule changes', async () => {
    const page = (day: number) => (
      <WorkspaceContext.Provider value={{
        current: { id: 'ws-1', financial_month_mode: 'fixed_day', financial_month_day: day },
        canWrite: true,
        hasModule: () => true,
      } as unknown as ContextType<typeof WorkspaceContext>}>
        <ReportsPage />
      </WorkspaceContext.Provider>
    )
    const { rerender } = renderWithProviders(page(21))
    await screen.findAllByText(/1,000/)
    api.reports.netWorth.mockReturnValue(new Promise(() => {}))

    rerender(page(25))

    await waitFor(() => expect(screen.queryAllByText(/1,000/)).toHaveLength(0))
  })

  it("says which days a financial year took in the chart's tooltip", async () => {
    const report = emptyReport('net_worth')
    api.reports.netWorth.mockResolvedValue({
      ...report,
      trend: [
        { date: '2025', value: 900, breakdowns: {}, change: null },
        { date: '2026', value: 1000, breakdowns: {}, change: null },
      ],
      meta: { ...report.meta, interval: 'yearly' },
    })
    const workspace = {
      current: { id: 'ws-1', financial_month_mode: 'fixed_day', financial_month_day: 21 },
      canWrite: true,
      hasModule: () => true,
    }
    const { container } = renderWithProviders(
      <WorkspaceContext.Provider value={workspace as unknown as ContextType<typeof WorkspaceContext>}>
        <ReportsPage />
      </WorkspaceContext.Provider>,
    )
    const chart = await waitFor(() => {
      const found = container.querySelector<HTMLElement>('.recharts-wrapper')
      expect(found).not.toBeNull()
      return found!
    })
    // jsdom has no layout: give the chart a box so Recharts can place the pointer.
    Object.defineProperties(chart, {
      offsetWidth: { configurable: true, value: 800 },
      offsetHeight: { configurable: true, value: 300 },
      getBoundingClientRect: { configurable: true, value: () => DOMRect.fromRect({ width: 800, height: 300 }) },
    })
    fireEvent.mouseMove(chart, { clientX: 700, clientY: 100 })

    // 2026 runs from 21 December 2025 to 20 December 2026.
    // Capped on a phone, so that the dates wrap rather than run off the screen.
    expect(await screen.findByText(/^2026 \(Dec 21, 2025 – Dec 20, 2026\)$/)).toHaveClass('max-w-44', 'sm:max-w-none')
  })

  it('moves the change below a long negative value instead of past the card, and keeps the sign on the value', async () => {
    api.reports.netWorth.mockResolvedValue({
      ...emptyReport('net_worth'),
      summary: { primary_value: -90352165.2, change_amount: -4462000000, change_percent: -102.5, breakdowns: [] },
    })
    renderWithProviders(<ReportsPage />)

    const value = await screen.findByText('-$90,352,165.20')
    const row = screen.getByTestId('reports-headline')
    // Without flex-wrap the "%" ran past the card's edge on a phone.
    expect(row).toHaveClass('flex', 'flex-wrap')
    // Wrapping only on a phone: from sm up a wrapping row lets the column
    // shrink to the value alone and pushes even a short change to a new line.
    expect(row).toHaveClass('sm:flex-nowrap')
    expect(row).toContainElement(value)
    // No line break after the minus sign, and a size that fits 320 px.
    expect(value).toHaveClass('whitespace-nowrap', 'text-2xl', 'sm:text-3xl')
    expect(within(row).getByText('-102.5%')).toHaveClass('whitespace-nowrap')
    expect(screen.getByText('-$4,462,000,000.00')).toHaveClass('whitespace-nowrap')
  })
})

describe('Reports page, net worth change in the reader\'s number format', () => {
  it.each([
    ['en-US', '+922.3%'],
    ['pt-BR', '+922,3%'],
  ])('writes the period change as %s does', async (locale, change) => {
    display.locale = locale
    api.reports.netWorth.mockResolvedValue({
      ...emptyReport('net_worth'),
      summary: { primary_value: 10230, change_amount: 9123, change_percent: 922.3, breakdowns: [] },
    })
    renderWithProviders(<ReportsPage />)

    const row = await screen.findByTestId('reports-headline')
    // toFixed wrote "+922.3%" whatever the reader's format was.
    await waitFor(() => expect(within(row).getByText(change)).toBeInTheDocument())
  })
})

describe('Reports page, net worth estimate note', () => {
  it('says the total is an estimate when a currency had no exchange rate', async () => {
    api.reports.netWorth.mockResolvedValue({
      ...emptyReport('net_worth'),
      summary: { ...emptyReport('net_worth').summary, fx_fallback: true },
    })
    renderWithProviders(<ReportsPage />)

    expect(await screen.findByText(t('transactions.fxFallbackBanner'))).toBeInTheDocument()
  })

  it('shows no estimate note when every amount was converted', async () => {
    api.reports.netWorth.mockResolvedValue(emptyReport('net_worth'))
    renderWithProviders(<ReportsPage />)

    await screen.findByText('$1,000.00')
    expect(screen.queryByText(t('transactions.fxFallbackBanner'))).not.toBeInTheDocument()
  })
})


describe('Reports page: a plugin\'s report', () => {
  beforeEach(() => {
    api.info.get.mockResolvedValue({ features: { plugins: true } })
    api.plugins.installed.mockResolvedValue([{
      plugin_id: 'maria/casa', name: { en: 'Home' }, themes: [],
      reports: [{ key: 'pets', name: { en: 'Pet spending' }, measure: 'expenses', group_by: 'category', chart: 'table' }],
    }])
    api.reports.plugin.mockResolvedValue({
      key: 'pets', measure: 'expenses', group_by: 'category', chart: 'table', currency: 'USD',
      rows: [{ key: 'c1', label: 'Vet', value: 120, color: null }], total: 120,
    })
  })

  it('shows a kept plugin report as a tab, drawn from the period picked', async () => {
    layouts.saved = { reports: [{ id: 'net_worth' }, { id: 'plugin:maria/casa:pets' }] }
    renderWithProviders(<ReportsPage />)
    fireEvent.click(await screen.findByRole('button', { name: 'Pet spending' }))
    expect(await screen.findByText('Vet')).toBeInTheDocument()
    // The default 1Y preset, sent as dates like every stepped window.
    expect(api.reports.plugin).toHaveBeenCalledWith('maria/casa', 'pets', '2025-09-01', '2026-09-12', undefined, 'reports')
    expect(api.reports.netWorth).toHaveBeenCalledTimes(1)
  })

  it('takes "Show anyway" for one report only, also when the next one is loaded already', async () => {
    privacy.on = true
    const reports = ['pets', 'plants'].map((key) => ({ key, name: { en: `The ${key}` }, code: true }))
    api.plugins.installed.mockResolvedValue([{ plugin_id: 'maria/casa', name: { en: 'Home' }, themes: [], reports }])
    // Both are drawn by the same script: nothing in the widget itself tells them apart.
    const custom = { plugin_id: 'maria/casa', workspace_id: 'ws', commit: 'a'.repeat(40), script: 'f'.repeat(64), libraries: [], height: 100, data: {} }
    api.reports.plugin.mockImplementation(async (_plugin: string, key: string) => (
      { key, code: true, currency: 'USD', rows: [], total: 0, view: { blocks: [{ type: 'text', text: `Plain ${key}`, custom }] } }
    ))
    layouts.saved = { reports: reports.map(({ key }) => ({ id: `plugin:maria/casa:${key}` })) }
    // The app keeps a report for a while. Tests don't, unless told to.
    const queryClient = createTestQueryClient()
    queryClient.setDefaultOptions({ queries: { retry: false, gcTime: Infinity, staleTime: Infinity } })
    renderWithProviders(<ReportsPage />, { queryClient })
    expect(await screen.findByText('Plain pets')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'The plants' }))
    expect(await screen.findByText('Plain plants')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: t('customWidget.showAnyway') }))
    expect(screen.queryByText('Plain plants')).not.toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'The pets' }))
    expect(screen.getByText('Plain pets')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: t('customWidget.showAnyway') })).toBeInTheDocument()
    expect(api.reports.plugin).toHaveBeenCalledTimes(2)
  })

  it("isn't a tab until someone adds it, and a removed plugin's tab is left out", async () => {
    layouts.saved = { reports: [{ id: 'net_worth' }, { id: 'plugin:gone/away:x' }] }
    renderWithProviders(<ReportsPage />)
    expect((await screen.findAllByRole('button', { name: t('reports.netWorth') })).length).toBeGreaterThan(0)
    await waitFor(() => expect(api.plugins.installed).toHaveBeenCalled())
    expect(screen.queryByRole('button', { name: 'Pet spending' })).not.toBeInTheDocument()
  })

  it('opens on a saved plugin report that comes first, once the plugins are known', async () => {
    let release: (value: unknown) => void = () => {}
    api.plugins.installed.mockReturnValue(new Promise((done) => { release = done }))
    layouts.saved = { reports: [{ id: 'plugin:maria/casa:pets' }, { id: 'net_worth' }] }
    renderWithProviders(<ReportsPage />)
    await waitFor(() => expect(api.plugins.installed).toHaveBeenCalled())
    release([{
      plugin_id: 'maria/casa', name: { en: 'Home' }, themes: [],
      reports: [{ key: 'pets', name: { en: 'Pet spending' }, measure: 'expenses', group_by: 'category', chart: 'table' }],
    }])
    expect(await screen.findByText('Vet')).toBeInTheDocument()
  })

  it('gives a plugin report the calendar year under a financial month', async () => {
    api.reports.dataRange.mockResolvedValue({ min_date: '2023-04-10', max_date: '2026-09-12' })
    layouts.saved = { reports: [{ id: 'net_worth' }, { id: 'plugin:maria/casa:pets' }] }
    const workspace = {
      current: { id: 'ws-1', financial_month_mode: 'fixed_day', financial_month_day: 21 },
      canWrite: true,
      hasModule: () => true,
    }
    const { user } = renderWithProviders(
      <WorkspaceContext.Provider value={workspace as unknown as React.ContextType<typeof WorkspaceContext>}>
        <ReportsPage />
      </WorkspaceContext.Provider>,
    )
    await user.click(await screen.findByRole('button', { name: 'Pet spending' }))
    await user.click(await screen.findByRole('button', { name: t('reports.year') }))
    await user.click(await screen.findByRole('button', { name: '2025' }))

    await waitFor(() => expect(api.reports.plugin).toHaveBeenLastCalledWith(
      'maria/casa', 'pets', '2025-01-01', '2025-12-31', undefined, 'reports',
    ))
  })

  it('trims a custom range older than the two years a plugin report reads', async () => {
    saveReportsRange('plugin:maria/casa:pets', {
      rangeKey: 'custom', from: '2023-01-01', to: '2026-09-12', interval: 'monthly', periodOffset: 0,
    })
    layouts.saved = { reports: [{ id: 'net_worth' }, { id: 'plugin:maria/casa:pets' }] }
    renderWithProviders(<ReportsPage />)
    fireEvent.click(await screen.findByRole('button', { name: 'Pet spending' }))
    await waitFor(() => expect(api.reports.plugin).toHaveBeenCalledWith(
      'maria/casa', 'pets', '2024-09-11', '2026-09-12', undefined, 'reports',
    ))
    expect(await screen.findByText(t('reports.pluginReport.periodTrimmed', {
      from: 'Sep 11, 2024', to: 'Sep 12, 2026',
    }))).toBeInTheDocument()
  })

  it('fits the 2Y preset, which spans more than 731 days, into the plugin report limit', async () => {
    layouts.saved = { reports: [{ id: 'net_worth' }, { id: 'plugin:maria/casa:pets' }] }
    const { user } = renderWithProviders(<ReportsPage />)
    fireEvent.click(await screen.findByRole('button', { name: 'Pet spending' }))
    await waitFor(() => expect(api.reports.plugin).toHaveBeenCalled())

    await user.click(screen.getByRole('button', { name: t('reports.range2y') }))
    // The preset's own window is 2024-09-01 through today (741 days).
    await waitFor(() => expect(api.reports.plugin).toHaveBeenLastCalledWith(
      'maria/casa', 'pets', '2024-09-11', '2026-09-12', undefined, 'reports',
    ))
  })

  it("keeps a plugin's tab saved when the plugins can't be read", async () => {
    api.plugins.installed.mockRejectedValue(new Error('down'))
    layouts.saved = { reports: [{ id: 'net_worth' }, { id: 'income_expenses' }, { id: 'plugin:maria/casa:pets' }] }
    renderWithProviders(<ReportsPage />)
    expect((await screen.findAllByRole('button', { name: t('reports.netWorth') })).length).toBeGreaterThan(0)
    await waitFor(() => expect(api.plugins.installed).toHaveBeenCalled())
    // Nothing was saved over the arrangement, and the plugin's tab is still in it.
    expect(layouts.saves).toEqual([])
    expect(layouts.saved.reports?.map((item) => item.id)).toContain('plugin:maria/casa:pets')
  })
})

it('opens on the report and period a link names (ADR 0073)', async () => {
  renderWithProviders(<ReportsPage />, { route: '/reports?tab=income_expenses&range=6m' })
  await waitFor(() => expect(api.reports.incomeExpenses).toHaveBeenCalled())
  // Six months, as the link asked, not the tab's own default.
  await waitFor(() => expect(api.reports.incomeExpenses.mock.calls.at(-1)?.[0]).toBe(6))
  expect(screen.getByRole('button', { name: t('reports.range6m') })).toHaveClass('bg-primary')
})

it('opening the same link again brings its report back after another was picked', async () => {
  const { user } = renderWithProviders(
    <><ReportsPage /><Link to="/reports?tab=income_expenses&range=6m">again</Link></>,
    { route: '/reports?tab=income_expenses&range=6m' },
  )
  await waitFor(() => expect(api.reports.incomeExpenses).toHaveBeenCalled())
  await user.click(screen.getByRole('button', { name: t('reports.netWorth') }))
  await waitFor(() => expect(api.reports.netWorth).toHaveBeenCalled())
  await user.click(screen.getByRole('link', { name: 'again' }))
  expect(await screen.findByRole('heading', { name: t('reports.incomeExpenses') })).toBeInTheDocument()
  expect(screen.getByRole('button', { name: t('reports.range6m') })).toHaveClass('bg-primary')
})


it('a link to the default report wins over a saved layout that starts elsewhere', async () => {
  layouts.saved = { reports: [{ id: 'cash_flow' }, { id: 'net_worth' }] }
  renderWithProviders(<ReportsPage />, { route: '/reports?tab=net_worth&range=6m' })
  // The first render shows Net Worth before the layout is known: wait for the
  // page to settle on the saved layout, then check the link still won.
  await waitFor(() => expect(api.reports.netWorth).toHaveBeenCalled())
  await act(async () => { await new Promise((r) => setTimeout(r, 300)) })
  expect(screen.getByRole('heading', { name: t('reports.netWorth') })).toBeInTheDocument()
  expect(screen.queryByRole('heading', { name: t('reports.cashFlow') })).not.toBeInTheDocument()
  expect(screen.getByRole('button', { name: t('reports.range6m') })).toHaveClass('bg-primary')
  layouts.saved = {}
})

describe('Reports page, composition legend', () => {
  // Ten accounts: the legend names the six largest and folds the rest into a
  // "+N more" button whose text must follow the interface language.
  function manyAccounts(): ReportResponse {
    const report = emptyReport('net_worth')
    const composition = Array.from({ length: 10 }, (_, i) => ({
      key: `acc-${i}`,
      label: `Account ${i}`,
      value: 1000 - i * 10,
      color: '#888888',
      group: 'accounts',
    }))
    const total = composition.reduce((sum, item) => sum + item.value, 0)
    return {
      ...report,
      summary: {
        ...report.summary,
        primary_value: total,
        breakdowns: [{ key: 'accounts', label: 'Accounts', value: total, color: '#888888' }],
      },
      composition,
    }
  }

  afterEach(async () => {
    await i18n.changeLanguage('en')
  })

  it.each([
    ['en', '+4 more'],
    ['pt-BR', 'Mostrar +4'],
  ])('names the hidden items in %s', async (language, label) => {
    await i18n.changeLanguage(language)
    api.reports.netWorth.mockResolvedValue(manyAccounts())
    renderWithProviders(<ReportsPage />)

    // The rest row's button also reads out its share and amount.
    expect(await screen.findByRole('button', { name: new RegExp(`^${label.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}`) })).toBeInTheDocument()
    if (language !== 'en') expect(screen.queryByText('+4 more')).not.toBeInTheDocument()
  })
})

describe('Reports page, composition bars', () => {
  // Assets and liabilities: a segmented bar for the two groups, ranked rows for
  // the items in them, every share and amount written out.
  function assetsAndDebts(): ReportResponse {
    const report = emptyReport('net_worth')
    return {
      ...report,
      summary: {
        ...report.summary,
        primary_value: 600,
        breakdowns: [
          { key: 'accounts', label: 'Accounts', value: 800, color: '#111111' },
          { key: 'liabilities', label: 'Liabilities', value: 200, color: '#222222' },
        ],
      },
      composition: [
        { key: 'checking', label: 'Checking', value: 500, color: '#111111', group: 'accounts' },
        { key: 'savings', label: 'Savings', value: 300, color: '#111111', group: 'accounts' },
        { key: 'card', label: 'Card', value: 200, color: '#222222', group: 'liabilities' },
      ],
    }
  }

  it('writes out each group share and each item amount', async () => {
    api.reports.netWorth.mockResolvedValue(assetsAndDebts())
    renderWithProviders(<ReportsPage />)

    expect(await screen.findByText('Checking')).toBeInTheDocument()
    expect(screen.getByText('$500.00')).toBeInTheDocument()
    // 800 of the 1,000 the groups hold together; Checking is half of it.
    expect(screen.getByText('80.0%')).toBeInTheDocument()
    expect(screen.getByText('50.0%')).toBeInTheDocument()
    expect(screen.getByText('Card')).toBeInTheDocument()
    // A bar is as long as its share of the whole, so the items add up to the
    // segmented bar instead of the largest filling the row.
    const bar = screen.getByText('Checking').closest('li')!.querySelector<HTMLElement>('[aria-hidden] > div')!
    expect(bar.style.width).toBe('50%')
  })

  it('lists each group in its own section, in its group colour', async () => {
    const report = assetsAndDebts()
    api.reports.netWorth.mockResolvedValue({
      ...report,
      summary: {
        ...report.summary,
        breakdowns: [
          { key: 'accounts', label: 'Accounts', value: 100, color: '#111111' },
          { key: 'assets', label: 'Assets', value: 900, color: '#333333' },
        ],
      },
      composition: [
        { key: 'checking', label: 'Checking', value: 100, color: '#999999', group: 'accounts' },
        { key: 'shares', label: 'Shares', value: 900, color: '#999999', group: 'assets' },
      ],
    })
    renderWithProviders(<ReportsPage />)

    await screen.findByText('Shares')
    const accounts = screen.getByRole('region', { name: t('reports.accounts') })
    const assets = screen.getByRole('region', { name: t('reports.assets') })
    expect(within(accounts).getByText('Checking')).toBeInTheDocument()
    expect(within(assets).getByText('Shares')).toBeInTheDocument()
    // Each row's bar has the colour of its section's dot.
    const dot = (section: HTMLElement) => section.querySelector<HTMLElement>('span[aria-hidden]')!.style.backgroundColor
    const bar = (section: HTMLElement) => section.querySelector<HTMLElement>('li [aria-hidden] > div')!.style.backgroundColor
    expect(bar(accounts)).toBe(dot(accounts))
    expect(bar(assets)).toBe(dot(assets))
    expect(dot(accounts)).not.toBe(dot(assets))
  })

  it('lists under "+N more" only the items without a row of their own', async () => {
    const report = emptyReport('net_worth')
    const accounts = Array.from({ length: 8 }, (_, i) => ({
      key: `acc-${i}`, label: `Account ${i}`, value: 1000 - i * 10, color: '#111111', group: 'accounts',
    }))
    const total = accounts.reduce((sum, a) => sum + a.value, 0)
    api.reports.netWorth.mockResolvedValue({
      ...report,
      summary: {
        ...report.summary,
        primary_value: total - 50,
        breakdowns: [
          { key: 'accounts', label: 'Accounts', value: total, color: '#111111' },
          { key: 'liabilities', label: 'Liabilities', value: 50, color: '#222222' },
        ],
      },
      composition: [...accounts, { key: 'card', label: 'Card', value: 50, color: '#222222', group: 'liabilities' }],
    })
    renderWithProviders(<ReportsPage />)

    const more = await screen.findByRole('button', { name: /more/ })
    const count = Number(more.textContent!.match(/\d+/)![0])
    const rowNames = screen.getAllByRole('listitem').map((li) => li.querySelector('span')!.textContent)
    fireEvent.click(more)
    const popover = await screen.findByRole('dialog')
    const listed = [...accounts.map((a) => a.label), 'Card'].filter((name) => within(popover).queryByText(name))
    expect(listed).toHaveLength(count)
    for (const name of listed) expect(rowNames).not.toContain(name)
  })

  it('lists each item once when a group has two summary lines, as cash flow with the estimate does', async () => {
    // Income and projected income are one group: the API sends one line for each
    // and the items once, so they must not show under both lines.
    const report = emptyReport('cash_flow')
    const items = ['Salary', ...Array.from({ length: 7 }, (_, i) => `Side ${i}`)]
    api.reports.cashFlow.mockResolvedValue({
      ...report,
      summary: {
        ...report.summary,
        breakdowns: [
          { key: 'income', label: 'Income', value: 170, color: '#111111' },
          { key: 'projectedIncome', label: 'Projected income', value: 50, color: '#222222' },
        ],
      },
      composition: items.map((label, i) => ({ key: `inc-${i}`, label, value: i === 0 ? 150 : 10, color: '#333333', group: 'income' })),
    })
    const { user } = renderWithProviders(<ReportsPage />)
    await waitFor(() => expect(api.reports.netWorth).toHaveBeenCalled())
    await user.click(screen.getByRole('button', { name: t('reports.cashFlow') }))
    await screen.findByText('Salary')
    fireEvent.click(screen.getByRole('button', { name: /more/ }))
    await screen.findByRole('dialog')
    for (const label of items) expect(screen.getAllByText(label)).toHaveLength(1)
  })

  it("ends each group with one row for the rest of it, which lists what it holds", async () => {
    const report = emptyReport('net_worth')
    const assets = [900, 400, 300, 50, 30, 20].map((value, i) => ({
      key: `as-${i}`, label: `Asset ${i}`, value, color: '#333333', group: 'assets',
    }))
    api.reports.netWorth.mockResolvedValue({
      ...report,
      summary: {
        ...report.summary,
        primary_value: 1800,
        breakdowns: [
          { key: 'accounts', label: 'Accounts', value: 100, color: '#111111' },
          { key: 'assets', label: 'Assets', value: 1700, color: '#222222' },
        ],
      },
      composition: [{ key: 'chk', label: 'Checking', value: 100, color: '#111111', group: 'accounts' }, ...assets],
    })
    renderWithProviders(<ReportsPage />)

    const section = await screen.findByRole('region', { name: t('reports.assets') })
    // The three largest, then the other three as one row: 100 of 1,800.
    expect(within(section).getAllByRole('listitem').map((li) => li.textContent)).toEqual([
      expect.stringContaining('Asset 0'), expect.stringContaining('Asset 1'), expect.stringContaining('Asset 2'),
      expect.stringContaining('5.6%'),
    ])
    expect(within(section).queryByText('Asset 3')).not.toBeInTheDocument()
    const rest = within(section).getByRole('button', { name: /^\+3 more/ })
    expect(rest).toHaveTextContent('$100.00')
    fireEvent.click(rest)
    const list = await screen.findByRole('dialog')
    for (const name of ['Asset 3', 'Asset 4', 'Asset 5']) expect(within(list).getByText(name)).toBeInTheDocument()
    expect(within(list).queryByText('Asset 0')).not.toBeInTheDocument()
    // A group that fits has no rest row.
    expect(within(screen.getByRole('region', { name: t('reports.accounts') })).queryByRole('button')).toBeNull()
  })

  it('wraps a long name instead of cutting it off', async () => {
    // Two accounts that only differ at the end of their names must stay apart.
    const long = 'Household emergency savings account at Bank A'
    const report = assetsAndDebts()
    api.reports.netWorth.mockResolvedValue({
      ...report,
      composition: report.composition.map((c) => (c.key === 'checking' ? { ...c, label: long } : c)),
    })
    renderWithProviders(<ReportsPage />)

    const name = await screen.findByText(long)
    expect(name).not.toHaveClass('truncate')
    expect(name).toHaveClass('break-words')
  })

  it('heads a group with its whole total when two summary lines make it up', async () => {
    // Income 100 and projected income 50 are one group: Salary 150 must not sit
    // under a header that says 100.
    const report = emptyReport('cash_flow')
    api.reports.cashFlow.mockResolvedValue({
      ...report,
      summary: {
        ...report.summary,
        breakdowns: [
          { key: 'income', label: 'Income', value: 100, color: '#111111' },
          { key: 'projectedIncome', label: 'Projected income', value: 50, color: '#222222' },
          { key: 'expenses', label: 'Expenses', value: 40, color: '#333333' },
        ],
      },
      composition: [
        { key: 'salary', label: 'Salary', value: 150, color: '#444444', group: 'income' },
        { key: 'food', label: 'Food', value: 40, color: '#555555', group: 'expenses' },
      ],
    })
    const { user } = renderWithProviders(<ReportsPage />)
    await waitFor(() => expect(api.reports.netWorth).toHaveBeenCalled())
    await user.click(screen.getByRole('button', { name: t('reports.cashFlow') }))
    await screen.findByText('Salary')

    const income = screen.getByRole('region', { name: t('reports.income', { defaultValue: 'Income' }) })
    expect(income.firstElementChild).toHaveTextContent('$150.00')
    // The two lines stay named under the header, and get no section of their own.
    expect(within(income).getByText(t('reports.projectedIncome', { defaultValue: 'Projected income' }))).toBeInTheDocument()
    expect(screen.queryByRole('region', { name: t('reports.projectedIncome', { defaultValue: 'Projected income' }) })).toBeNull()
  })

  it('gives one group the longer list, even when two summary lines make it up', async () => {
    // By income on cash flow with the estimate: income and projected income are
    // two lines of the one group, so it lists six items, not three.
    const report = emptyReport('cash_flow')
    const items = ['Salary', ...Array.from({ length: 7 }, (_, i) => `Side ${i}`)]
    api.reports.cashFlow.mockResolvedValue({
      ...report,
      summary: {
        ...report.summary,
        breakdowns: [
          { key: 'income', label: 'Income', value: 170, color: '#111111' },
          { key: 'projectedIncome', label: 'Projected income', value: 50, color: '#222222' },
        ],
      },
      composition: items.map((label, i) => ({ key: `inc-${i}`, label, value: i === 0 ? 150 : 10, color: '#333333', group: 'income' })),
    })
    const { user } = renderWithProviders(<ReportsPage />)
    await waitFor(() => expect(api.reports.netWorth).toHaveBeenCalled())
    await user.click(screen.getByRole('button', { name: t('reports.cashFlow') }))
    await screen.findByText('Salary')
    await user.click(screen.getByRole('button', { name: t('reports.byIncome') }))

    for (const shown of items.slice(0, 6)) expect(await screen.findByText(shown)).toBeInTheDocument()
    expect(screen.queryByText('Side 5')).not.toBeInTheDocument()
  })

  // Seven items of 0.335 arrive as 0.34 each, while their group is rounded once.
  it.each([
    ['one summary line', [{ key: 'assets', value: 2.35 }]],
    ['items covering two lines', [{ key: 'income', value: 1.35 }, { key: 'projectedIncome', value: 1 }]],
    ['items covering only the first line', [{ key: 'income', value: 2.35 }, { key: 'projectedIncome', value: 5 }]],
  ])('closes the rest row against the group total, not the sum of what it hides (%s)', async (_, lines) => {
    const group = lines[0].key
    const report = emptyReport('net_worth')
    api.reports.netWorth.mockResolvedValue({
      ...report,
      summary: {
        ...report.summary,
        breakdowns: [
          { key: 'accounts', label: 'Accounts', value: 100, color: '#111111' },
          ...lines.map((l) => ({ ...l, label: l.key, color: '#222222' })),
        ],
      },
      composition: [
        { key: 'chk', label: 'Checking', value: 100, color: '#111111', group: 'accounts' },
        ...Array.from({ length: 7 }, (_, i) => ({ key: `i${i}`, label: `Item ${i}`, value: 0.34, color: '#333333', group })),
      ],
    })
    renderWithProviders(<ReportsPage />)

    // 2.35 less the three rows of 0.34, where the four hidden ones sum to 1.36.
    expect(await screen.findByRole('button', { name: /^\+4 more/ })).toHaveTextContent('$1.33')
  })

  it('keeps money with no item out of the rest row', async () => {
    // Expenses of 900 hold a 400 invoice that no category item stands for.
    const report = emptyReport('net_worth')
    api.reports.netWorth.mockResolvedValue({
      ...report,
      summary: {
        ...report.summary,
        breakdowns: [
          { key: 'income', label: 'Income', value: 100, color: '#111111' },
          { key: 'expenses', label: 'Expenses', value: 900, color: '#222222' },
        ],
      },
      composition: [
        { key: 'pay', label: 'Pay', value: 100, color: '#111111', group: 'income' },
        ...Array.from({ length: 5 }, (_, i) => ({ key: `e${i}`, label: `Bill ${i}`, value: 100, color: '#333333', group: 'expenses' })),
      ],
    })
    renderWithProviders(<ReportsPage />)

    expect(await screen.findByRole('button', { name: /^\+2 more/ })).toHaveTextContent('$200.00')
  })

  it('masks the amounts in privacy mode, and keeps the shares', async () => {
    privacy.on = true
    api.reports.netWorth.mockResolvedValue(assetsAndDebts())
    renderWithProviders(<ReportsPage />)

    expect(await screen.findByText('Checking')).toBeInTheDocument()
    expect(screen.queryByText('$500.00')).not.toBeInTheDocument()
    expect(screen.getByText('50.0%')).toBeInTheDocument()
  })
})
