import type { ReactNode } from 'react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor, within } from '@testing-library/react'

import { AssetIncomeTab } from '@/components/asset-income-tab'
import { assets } from '@/lib/api'
import { invalidateFinancialQueries } from '@/lib/invalidate-queries'
import { createTestQueryClient, renderWithProviders, t } from '@/test/utils'
import type { AssetIncomeSummary } from '@/types'

const chart = vi.hoisted(() => ({
  /** Draws the axis label and the last month's tooltip, whose amounts the page formats. */
  amounts: false,
  data: [] as Record<string, unknown>[],
  bars: [] as { dataKey: string; name: string; stackId?: string }[],
}))
const privacy = vi.hoisted(() => ({ on: false }))

vi.mock('recharts', async (importOriginal) => ({
  ...(await importOriginal<typeof import('recharts')>()),
  ResponsiveContainer: ({ children }: { children: ReactNode }) => <div>{children}</div>,
  BarChart: ({ data, children }: { data: Record<string, unknown>[]; children: ReactNode }) => {
    chart.data = data
    chart.bars = []
    return <div data-testid="income-chart">{children}</div>
  },
  Bar: (props: { dataKey: string; name: string; stackId?: string }) => {
    chart.bars.push(props)
    return null
  },
  XAxis: () => null,
  YAxis: ({ tickFormatter }: { tickFormatter: (value: number) => string }) =>
    chart.amounts ? <div data-testid="axis-label">{tickFormatter(90)}</div> : null,
  Tooltip: ({ content }: { content: (props: unknown) => ReactNode }) => {
    if (!chart.amounts) return null
    const month = chart.data[chart.data.length - 1]
    const payload = Object.keys(month)
      .filter((key) => key !== 'label' && key !== 'net')
      .map((key) => ({ dataKey: key, name: key, value: month[key], color: '#000', payload: month }))
    return <div data-testid="tooltip">{content({ active: true, payload, label: month.label })}</div>
  },
}))
vi.mock('@/hooks/use-display-locale', () => ({ useDisplayLocale: () => 'en-US', useDateLocale: () => 'en-US' }))
vi.mock('@/hooks/use-privacy-mode', () => ({
  usePrivacyMode: () => ({ privacyMode: privacy.on, mask: (value: string) => (privacy.on ? '•••' : value) }),
}))
vi.mock('@/lib/api', () => ({ assets: { incomeSummary: vi.fn() } }))

const incomeSummary = vi.mocked(assets.incomeSummary)

function holding(id: string, net: string, over: Partial<AssetIncomeSummary['by_holding'][number]> = {}) {
  return {
    asset_id: id, asset_name: `${id} Inc`, ticker: id, asset_type: 'stock', isin: null, is_sold: false,
    gross: net, tax_withheld: '0.00', net, recorded: [{ currency: 'BRL', gross: net, net }], ...over,
  }
}

const summary: AssetIncomeSummary = {
  currency: 'BRL', gross: '165.00', tax_withheld: '15.00', net: '150.00',
  months: [
    { month: '2026-10-01', gross: '100.00', tax_withheld: '15.00', net: '85.00', by_type: { interest_on_equity: '85.00' }, by_holding: { ACME: '85.00' } },
    { month: '2026-11-01', gross: '0', tax_withheld: '0', net: '0', by_type: {}, by_holding: {} },
    { month: '2026-12-01', gross: '65.00', tax_withheld: '0.00', net: '65.00', by_type: { dividend: '65.00' }, by_holding: { ACME: '15.00', USCO: '50.00' } },
  ],
  by_type: [
    { income_type: 'interest_on_equity', gross: '100.00', tax_withheld: '15.00', net: '85.00' },
    { income_type: 'dividend', gross: '65.00', tax_withheld: '0.00', net: '65.00' },
  ],
  by_holding: [
    holding('ACME', '100.00', { gross: '115.00', tax_withheld: '15.00' }),
    holding('USCO', '50.00', { is_sold: true, recorded: [{ currency: 'USD', gross: '10.00', net: '10.00' }] }),
  ],
  unconverted_currencies: [],
}
const empty: AssetIncomeSummary = {
  currency: 'BRL', gross: '0', tax_withheld: '0', net: '0', months: [], by_type: [], by_holding: [], unconverted_currencies: [],
}

function show(over: Partial<Parameters<typeof AssetIncomeTab>[0]> = {}, queryClient = createTestQueryClient()) {
  const onRangeChange = vi.fn()
  const view = renderWithProviders(
    <AssetIncomeTab
      workspaceId="ws" assetGroupIds={null} currency="BRL" range="all"
      onRangeChange={onRangeChange} startDate={undefined} canWrite {...over}
    />,
    { queryClient },
  )
  return { ...view, onRangeChange, queryClient }
}

describe('AssetIncomeTab', () => {
  beforeEach(() => {
    privacy.on = false
    chart.amounts = false
    incomeSummary.mockReset()
    incomeSummary.mockResolvedValue(summary)
  })

  it('shows net, gross and tax, and each holding with what it recorded', async () => {
    show()

    expect(await screen.findByText('R$150.00')).toBeInTheDocument()
    expect(screen.getByText('R$165.00')).toBeInTheDocument()
    expect(screen.getByText('R$15.00')).toBeInTheDocument()
    const [acme, usco] = screen.getAllByRole('listitem')
    expect(acme).toHaveTextContent('ACME')
    expect(acme).toHaveTextContent(`ACME Inc · ${t('assetIncome.taxShort', { amount: 'R$15.00' })}`)
    expect(usco).toHaveTextContent(t('assets.sold'))
    expect(usco).toHaveTextContent('USCO Inc · $10.00')
  })

  it('stacks each month by holding, then by type', async () => {
    const { user } = show()

    await screen.findByTestId('income-chart')
    expect(chart.bars.map((bar) => bar.name)).toEqual(['ACME', 'USCO'])
    expect(chart.bars.map((bar) => bar.stackId)).toEqual(['income', 'income'])
    expect(chart.data).toEqual([
      { label: 'Oct 2026', net: 85, ACME: 85, USCO: 0 },
      { label: 'Nov 2026', net: 0, ACME: 0, USCO: 0 },
      { label: 'Dec 2026', net: 65, ACME: 15, USCO: 50 },
    ])

    await user.click(screen.getByRole('button', { name: t('assetIncome.byType') }))

    expect(chart.bars.map((bar) => bar.dataKey)).toEqual(['interest_on_equity', 'dividend'])
    expect(chart.bars.map((bar) => bar.stackId)).toEqual(['income', 'income'])
    expect(chart.data[2]).toEqual({ label: 'Dec 2026', net: 65, interest_on_equity: 0, dividend: 65 })
    expect(screen.getAllByRole('listitem')[0]).toHaveTextContent(t('assetIncome.types.interest_on_equity'))
  })

  it('draws the smaller holdings as one series and still lists each', async () => {
    const ids = Array.from({ length: 9 }, (_, index) => `H${index}`)
    incomeSummary.mockResolvedValue({
      ...summary,
      months: [{ ...summary.months[0], by_holding: Object.fromEntries(ids.map((id) => [id, '2.00'])) }],
      by_holding: ids.map((id) => holding(id, '2.00')),
    })
    show()

    expect(await screen.findAllByRole('listitem')).toHaveLength(9)
    expect(chart.bars).toHaveLength(8)
    expect(chart.bars[7].name).toBe(t('reports.other'))
    expect(chart.data[0][chart.bars[7].dataKey]).toBe(4)
  })

  it('asks for the period and wallets it is given and reports a new period', async () => {
    const { user, onRangeChange } = show({ range: '1y', startDate: '2026-01-01', assetGroupIds: ['w1'] })

    await screen.findByText('R$150.00')
    expect(incomeSummary).toHaveBeenCalledWith({ startDate: '2026-01-01', assetGroupIds: ['w1'], workspaceId: 'ws' })
    const periods = screen.getByRole('group', { name: t('assets.performancePeriod') })
    expect(within(periods).getByRole('button', { name: t('reports.range1y') })).toHaveAttribute('aria-pressed', 'true')
    await user.click(within(periods).getByRole('button', { name: t('reports.range3m') }))
    expect(onRangeChange).toHaveBeenCalledWith('3m')
  })

  it('is empty, without asking, for a collection with no wallets', () => {
    show({ assetGroupIds: [] })

    expect(screen.getByText(t('assetIncome.nonePeriod'))).toBeInTheDocument()
    expect(incomeSummary).not.toHaveBeenCalled()
  })

  it('says when nothing was received', async () => {
    incomeSummary.mockResolvedValue(empty)
    show()

    expect(await screen.findByText(t('assetIncome.nonePeriod'))).toBeInTheDocument()
  })

  it('tells only who can write how to add a payout', async () => {
    incomeSummary.mockResolvedValue(empty)
    const { unmount } = show()
    expect(await screen.findByText(t('assetIncome.noneHint'))).toBeInTheDocument()
    unmount()

    show({ canWrite: false })

    expect(await screen.findByText(t('assetIncome.nonePeriod'))).toBeInTheDocument()
    expect(screen.queryByText(t('assetIncome.noneHint'))).not.toBeInTheDocument()
  })

  it('names the currencies left out instead of saying nothing was received', async () => {
    incomeSummary.mockResolvedValue({ ...empty, unconverted_currencies: ['EUR'] })
    show()

    expect(await screen.findByRole('status')).toHaveTextContent('EUR')
    expect(screen.queryByText(t('assetIncome.nonePeriod'))).not.toBeInTheDocument()
  })

  it('does not call a period empty while it is still loading', async () => {
    incomeSummary.mockResolvedValueOnce(empty)
    const props = { workspaceId: 'ws', assetGroupIds: null, currency: 'BRL', onRangeChange: vi.fn(), canWrite: true }
    const { rerender } = renderWithProviders(<AssetIncomeTab {...props} range="3m" startDate="2026-10-01" />)
    await screen.findByText(t('assetIncome.nonePeriod'))

    incomeSummary.mockReturnValue(new Promise(() => {}))
    rerender(<AssetIncomeTab {...props} range="all" startDate={undefined} />)

    expect(await screen.findByTestId('asset-income-loading')).toBeInTheDocument()
    expect(screen.queryByText(t('assetIncome.nonePeriod'))).not.toBeInTheDocument()
  })

  it('names an abbreviated period in full on hover', async () => {
    const { user } = show()

    await user.hover(screen.getByRole('button', { name: t('reports.range3y') }))

    expect(await screen.findByRole('tooltip')).toHaveTextContent(t('reports.rangeHintLast3y'))
  })

  it('offers a retry when the read fails', async () => {
    incomeSummary.mockRejectedValueOnce(new Error('down'))
    const { user } = show()

    expect(await screen.findByRole('alert')).toHaveTextContent(t('assetIncome.summaryLoadFailed'))
    await user.click(screen.getByRole('button', { name: t('common.retry') }))
    expect(await screen.findByText('R$150.00')).toBeInTheDocument()
  })

  it('reads again after a payout or its credit changes', async () => {
    const { queryClient } = show()
    await screen.findByText('R$150.00')

    incomeSummary.mockResolvedValue({ ...summary, net: '170.00' })
    invalidateFinancialQueries(queryClient)

    await waitFor(() => expect(screen.getByText('R$170.00')).toBeInTheDocument())
  })

  it('hides every amount in privacy mode', async () => {
    chart.amounts = true
    const { unmount } = show()
    expect(await screen.findByTestId('tooltip')).toHaveTextContent('Dec 2026R$65.00ACMER$15.00USCOR$50.00')
    expect(screen.getByTestId('axis-label')).toHaveTextContent('90')
    unmount()

    privacy.on = true
    const { container } = show()

    expect(await screen.findByTestId('tooltip')).toHaveTextContent('Dec 2026•••ACME•••USCO•••')
    expect(screen.getByTestId('axis-label')).toBeEmptyDOMElement()
    expect(container).not.toHaveTextContent(/\d+\.\d\d/)
  })
})
