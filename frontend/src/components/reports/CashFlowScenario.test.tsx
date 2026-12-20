import { fireEvent, screen, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { CashFlowScenario } from '@/components/reports/CashFlowScenario'
import { reports } from '@/lib/api'
import { renderWithProviders } from '@/test/utils'

vi.mock('@/hooks/use-display-locale', () => ({
  useDateLocale: () => 'en-US',
  useDisplayLocale: () => 'en-US',
}))
vi.mock('@/lib/api', () => ({ reports: { cashFlow: vi.fn() } }))
vi.mock('@/components/ui/date-picker-input', () => ({
  DatePickerInput: ({ id, value, onChange }: { id: string; value: string; onChange: (date: string) => void }) => (
    <input id={id} type="date" value={value} onChange={(event) => onChange(event.target.value)} />
  ),
}))

describe('CashFlowScenario', () => {
  beforeEach(() => {
    vi.mocked(reports.cashFlow).mockReset()
  })

  it('compares the same account scope and clears the comparison when an input changes', async () => {
    vi.mocked(reports.cashFlow).mockResolvedValue({
      summary: { primary_value: 500, change_amount: 0, change_percent: 0, breakdowns: [] },
      trend: [],
      composition: [],
      category_trend: [],
      meta: {
        type: 'cash_flow', currency: 'USD', interval: 'monthly', series_keys: ['balance'],
        runway_date: null, lowest_balance: 500, lowest_balance_date: '2026-04-01',
        scenario: { runway_date: '2026-04-10', lowest_balance: '-500.25', lowest_balance_date: '2026-04-10' },
      },
    })
    renderWithProviders(<CashFlowScenario months={2} interval="monthly" baseline={false} accountIds={['synthetic']} currency="USD" />)
    fireEvent.click(screen.getByText('Compare payment timing'))
    expect(reports.cashFlow).not.toHaveBeenCalled()
    fireEvent.change(screen.getByLabelText('Original payment date'), { target: { value: '2026-04-05' } })
    fireEvent.change(screen.getByLabelText('New payment date'), { target: { value: '2026-04-15' } })
    const amount = screen.getByLabelText(/Amount \(USD\)/)
    fireEvent.change(amount, { target: { value: '1000.25' } })
    fireEvent.click(screen.getByRole('button', { name: 'Compare' }))

    const result = await screen.findByRole('table')
    expect(within(result).getByText('No shortfall')).toBeVisible()
    expect(within(result).getByText(/500\.25/)).toBeVisible()
    expect(reports.cashFlow).toHaveBeenCalledWith(2, 'monthly', false, ['synthetic'], {
      scenario_from: '2026-04-05', scenario_to: '2026-04-15', scenario_amount: '1000.25',
    })
    fireEvent.change(amount, { target: { value: '1000' } })
    expect(screen.queryByRole('table')).not.toBeInTheDocument()
  })

  it('retries after a transient error without changing the payment dates or amount', async () => {
    vi.mocked(reports.cashFlow).mockRejectedValue(new Error('Temporary connection failure'))
    renderWithProviders(<CashFlowScenario months={2} interval="monthly" baseline={false} currency="USD" />)
    fireEvent.click(screen.getByText('Compare payment timing'))
    fireEvent.change(screen.getByLabelText('Original payment date'), { target: { value: '2026-04-05' } })
    fireEvent.change(screen.getByLabelText('New payment date'), { target: { value: '2026-04-15' } })
    fireEvent.change(screen.getByLabelText(/Amount \(USD\)/), { target: { value: '1000.25' } })
    const compare = screen.getByRole('button', { name: 'Compare' })
    fireEvent.click(compare)
    await screen.findByRole('alert')
    expect(reports.cashFlow).toHaveBeenCalledTimes(1)
    fireEvent.click(compare)
    await screen.findByRole('alert')
    expect(reports.cashFlow).toHaveBeenCalledTimes(2)
  })
})
