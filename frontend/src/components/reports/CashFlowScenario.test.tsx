import { fireEvent, screen, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { CashFlowScenario } from '@/components/reports/CashFlowScenario'
import { reports } from '@/lib/api'
import { renderWithProviders } from '@/test/utils'
import type { ReportResponse } from '@/types'

vi.mock('@/hooks/use-display-locale', () => ({
  useDateLocale: () => 'en-US',
  useDisplayLocale: () => 'en-US',
}))
vi.mock('@/lib/api', () => ({ reports: { cashFlowScenario: vi.fn() } }))
vi.mock('@/components/ui/date-picker-input', () => ({
  DatePickerInput: ({ id, value, onChange }: { id: string; value: string; onChange: (date: string) => void }) => (
    <input id={id} type="date" value={value} onChange={(event) => onChange(event.target.value)} />
  ),
}))

const scenarioResponse: ReportResponse = {
  summary: { primary_value: 500, change_amount: 0, change_percent: 0, breakdowns: [] },
  trend: [],
  composition: [],
  category_trend: [],
  meta: {
    type: 'cash_flow', currency: 'USD', interval: 'monthly', series_keys: ['balance'],
    runway_date: null, lowest_balance: 500, lowest_balance_date: '2026-04-01',
    scenario: { runway_date: '2026-04-10', lowest_balance: '-500.25', lowest_balance_date: '2026-04-10' },
  },
}

function fillForm() {
  fireEvent.click(screen.getByText('Compare payment timing'))
  fireEvent.change(screen.getByLabelText('Original payment date'), { target: { value: '2026-04-05' } })
  fireEvent.change(screen.getByLabelText('New payment date'), { target: { value: '2026-04-15' } })
  fireEvent.change(screen.getByLabelText(/Amount \(USD\)/), { target: { value: '1000.25' } })
}

// The cell in a row's scenario column (forecast is the first, scenario the second).
function scenarioCell(table: HTMLElement, rowName: RegExp) {
  const row = within(table).getByRole('row', { name: rowName })
  return within(row).getAllByRole('cell')[1]
}

describe('CashFlowScenario', () => {
  beforeEach(() => {
    vi.mocked(reports.cashFlowScenario).mockReset()
  })

  it('compares the same account scope and clears the comparison when an input changes', async () => {
    vi.mocked(reports.cashFlowScenario).mockResolvedValue(scenarioResponse)
    renderWithProviders(
      <CashFlowScenario months={2} interval="monthly" baseline={false} accountIds={['synthetic']} currency="USD" workspaceId="ws-1" />,
    )
    fillForm()
    expect(reports.cashFlowScenario).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: 'Compare' }))

    const result = await screen.findByRole('table')
    const forecastShortfall = within(within(result).getByRole('row', { name: /First shortfall/ })).getAllByRole('cell')[0]
    expect(forecastShortfall).toHaveTextContent('No shortfall')
    // The scenario's own cells: the signed balance and the day it is reached.
    expect(scenarioCell(result, /First shortfall/)).toHaveTextContent(/^4\/10\/2026$/)
    const lowest = scenarioCell(result, /lowest/i)
    // Exact text, so a positive $500.25 or a missing date fails.
    expect(lowest.textContent).toBe('-$500.25 · 4/10/2026')
    expect(reports.cashFlowScenario).toHaveBeenCalledWith(
      {
        months: 2, interval: 'monthly', baseline: false, account_ids: ['synthetic'],
        from_date: '2026-04-05', to_date: '2026-04-15', amount: '1000.25',
      },
      'ws-1',
    )
    fireEvent.change(screen.getByLabelText(/Amount \(USD\)/), { target: { value: '1000' } })
    expect(screen.queryByRole('table')).not.toBeInTheDocument()
  })

  it('shows the result once a retry after a transient error succeeds', async () => {
    vi.mocked(reports.cashFlowScenario)
      .mockRejectedValueOnce(new Error('Temporary connection failure'))
      .mockResolvedValueOnce(scenarioResponse)
    renderWithProviders(<CashFlowScenario months={2} interval="monthly" baseline={false} currency="USD" workspaceId="ws-1" />)
    fillForm()
    const compare = screen.getByRole('button', { name: 'Compare' })
    fireEvent.click(compare)
    await screen.findByRole('alert')
    expect(screen.queryByRole('table')).not.toBeInTheDocument()
    expect(reports.cashFlowScenario).toHaveBeenCalledTimes(1)

    // Same dates and amount: Compare asks again instead of keeping the error.
    fireEvent.click(compare)
    const result = await screen.findByRole('table')
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    expect(scenarioCell(result, /lowest/i).textContent).toBe('-$500.25 · 4/10/2026')
    expect(reports.cashFlowScenario).toHaveBeenCalledTimes(2)
  })

  it('sends the comparison to the workspace the form was opened in', async () => {
    vi.mocked(reports.cashFlowScenario).mockResolvedValue(scenarioResponse)
    const { rerender } = renderWithProviders(
      <CashFlowScenario months={2} interval="monthly" baseline={false} currency="USD" workspaceId="ws-1" />,
    )
    fillForm()
    fireEvent.click(screen.getByRole('button', { name: 'Compare' }))
    await screen.findByRole('table')
    expect(vi.mocked(reports.cashFlowScenario).mock.calls[0][1]).toBe('ws-1')

    // The page keys the form by workspace, so a switch mounts a fresh, empty form.
    rerender(
      <CashFlowScenario key="ws-2" months={2} interval="monthly" baseline={false} currency="USD" workspaceId="ws-2" />,
    )
    expect(screen.queryByRole('table')).not.toBeInTheDocument()
    fillForm()
    fireEvent.click(screen.getByRole('button', { name: 'Compare' }))
    await screen.findByRole('table')
    expect(vi.mocked(reports.cashFlowScenario).mock.calls[1][1]).toBe('ws-2')
  })
})
