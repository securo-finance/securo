import { describe, expect, it, vi } from 'vitest'
import { screen, fireEvent } from '@testing-library/react'
import { renderWithProviders } from '@/test/utils'
import { BudgetHeaderCharts } from '@/components/budgets/budget-header-charts'
import type { BudgetHeaderAnalyticsResponse } from '@/types'

vi.mock('@/hooks/use-display-locale', () => ({ useDisplayLocale: () => 'pt-BR' }))

vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({
    user: { preferences: { currency_display: 'BRL' } },
  }),
}))

const mockAnalyticsData: BudgetHeaderAnalyticsResponse = {
  daily_burnup: [
    {
      day: 1,
      date: '2026-09-01',
      budget_limit: 5000,
      cumulative_budgeted_actual: 200,
      cumulative_unbudgeted_actual: 50,
      projected_actual: 250,
      is_future: false,
    },
    {
      day: 2,
      date: '2026-09-02',
      budget_limit: 5000,
      cumulative_budgeted_actual: 500,
      cumulative_unbudgeted_actual: 100,
      projected_actual: 600,
      is_future: false,
    },
    {
      day: 3,
      date: '2026-09-03',
      budget_limit: 5000,
      cumulative_budgeted_actual: 500,
      cumulative_unbudgeted_actual: 100,
      projected_actual: 900,
      is_future: true,
    },
  ],
  historical_trend: [
    {
      month: '2026-07',
      month_label: 'Jul 26',
      total_budgeted: 4500,
      total_actual: 4200,
      total_unbudgeted: 300,
      is_current_month: false,
    },
    {
      month: '2026-08',
      month_label: 'Ago 26',
      total_budgeted: 4800,
      total_actual: 4700,
      total_unbudgeted: 200,
      is_current_month: false,
    },
    {
      month: '2026-09',
      month_label: 'Set 26',
      total_budgeted: 5000,
      total_actual: 600,
      total_unbudgeted: 100,
      is_current_month: true,
    },
  ],
  category_composition: [
    {
      category_id: 'cat-groceries',
      category_name: 'Supermercado',
      category_color: '#10B981',
      category_icon: 'shopping-cart',
      amount: 400,
      percentage: 57.1,
      is_unbudgeted: false,
    },
    {
      category_id: 'cat-dining',
      category_name: 'Restaurante',
      category_color: '#F59E0B',
      category_icon: 'utensils',
      amount: 200,
      percentage: 28.6,
      is_unbudgeted: false,
    },
    {
      category_id: null,
      category_name: 'Despesas sem Orçamento',
      category_color: '#F43F5E',
      category_icon: 'alert-circle',
      amount: 100,
      percentage: 14.3,
      is_unbudgeted: true,
    },
  ],
}

describe('BudgetHeaderCharts', () => {
  it('renders tab buttons and defaults to burnup view', () => {
    renderWithProviders(
      <BudgetHeaderCharts
        data={mockAnalyticsData}
        selectedMonths={6}
        onSelectMonths={vi.fn()}
      />
    )

    expect(screen.getByRole('tab', { name: /daily burn-up|ritmo diário/i })).toBeInTheDocument()
    expect(screen.getByRole('tab', { name: /historical trend|tendência histórica/i })).toBeInTheDocument()
    expect(screen.getByRole('tab', { name: /category composition|composição por categoria/i })).toBeInTheDocument()

    // Burn-up pace metric should be visible
    expect(screen.getByText(/average daily pace|ritmo diário médio/i)).toBeInTheDocument()
  })

  it('switches to historical trend tab and displays period buttons, monthly average and compliance', () => {
    const onSelectMonths = vi.fn()
    renderWithProviders(
      <BudgetHeaderCharts
        data={mockAnalyticsData}
        selectedMonths={6}
        onSelectMonths={onSelectMonths}
      />
    )

    const trendTab = screen.getByRole('tab', { name: /historical trend|tendência histórica/i })
    fireEvent.click(trendTab)

    const btn3m = screen.getByRole('button', { name: /^(3 months|3 meses)$/i })
    expect(btn3m).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /^(6 months|6 meses)$/i })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /^(12 months|12 meses)$/i })).toBeInTheDocument()

    // Monthly average metric and compliance badge should be rendered
    expect(screen.getAllByText(/média mensal realizada|monthly average/i).length).toBeGreaterThan(0)
    expect(screen.getAllByText(/dentro do teto|within budget/i).length).toBeGreaterThan(0)

    fireEvent.click(btn3m)
    expect(onSelectMonths).toHaveBeenCalledWith(3)
  })

  it('switches to composition tab and calls onCategorySelect on item click', () => {
    const onCategorySelect = vi.fn()
    renderWithProviders(
      <BudgetHeaderCharts
        data={mockAnalyticsData}
        selectedMonths={6}
        onSelectMonths={vi.fn()}
        onCategorySelect={onCategorySelect}
      />
    )

    const compTab = screen.getByRole('tab', { name: /category composition|composição por categoria/i })
    fireEvent.click(compTab)
    expect(screen.getByText('57,1%')).toBeInTheDocument()
    expect(screen.getByText(/57,1%\)/)).toBeInTheDocument()

    expect(screen.getByText('Supermercado')).toBeInTheDocument()
    expect(screen.getByText('Restaurante')).toBeInTheDocument()
    expect(screen.getByText('Despesas sem Orçamento')).toBeInTheDocument()

    fireEvent.click(screen.getByText('Supermercado'))
    expect(onCategorySelect).toHaveBeenCalledWith('cat-groceries')
  })

  it('renders loading skeletons when isLoading is true', () => {
    const { container } = renderWithProviders(
      <BudgetHeaderCharts
        isLoading={true}
        selectedMonths={6}
        onSelectMonths={vi.fn()}
      />
    )

    expect(container.querySelectorAll('.animate-pulse').length).toBeGreaterThan(0)
  })

  it('renders burnup legend with budgeted, unbudgeted and projection for current month', () => {
    renderWithProviders(
      <BudgetHeaderCharts
        data={mockAnalyticsData}
        selectedMonths={6}
        onSelectMonths={vi.fn()}
      />
    )

    expect(screen.getAllByText(/total realized|total realizado/i).length).toBeGreaterThan(0)
    expect(screen.getByText(/cumulative budgeted|gastos orçados|orçado acumulado/i)).toBeInTheDocument()
    expect(screen.getByText(/cumulative unbudgeted|gastos não orçados|não orçado/i)).toBeInTheDocument()
    expect(screen.getByText(/month-end projection|projeção de fechamento|projeção/i)).toBeInTheDocument()
    expect(screen.getAllByText(/budget ceiling|teto orçado/i).length).toBeGreaterThan(0)
  })

  it('hides projection legend when displaying a past month with no future days', () => {
    const pastMonthData: BudgetHeaderAnalyticsResponse = {
      ...mockAnalyticsData,
      daily_burnup: mockAnalyticsData.daily_burnup.map((p) => ({
        ...p,
        is_future: false,
        projected_actual: null,
      })),
    }

    renderWithProviders(
      <BudgetHeaderCharts
        data={pastMonthData}
        selectedMonths={6}
        onSelectMonths={vi.fn()}
      />
    )

    expect(screen.getByText(/cumulative budgeted|gastos orçados|orçado acumulado/i)).toBeInTheDocument()
    expect(screen.queryByText(/projeção de fechamento/i)).not.toBeInTheDocument()
  })

  it('displays budget exceeded message instead of risk/projection warning for past month', () => {
    const exceededPastMonthData: BudgetHeaderAnalyticsResponse = {
      ...mockAnalyticsData,
      daily_burnup: [
        {
          day: 1,
          date: '2026-08-01',
          budget_limit: 1000,
          cumulative_budgeted_actual: 800,
          cumulative_unbudgeted_actual: 500,
          projected_actual: null,
          is_future: false,
        },
      ],
    }

    renderWithProviders(
      <BudgetHeaderCharts
        data={exceededPastMonthData}
        selectedMonths={6}
        onSelectMonths={vi.fn()}
      />
    )

    expect(screen.getByText(/orçamento ultrapassado|budget exceeded/i)).toBeInTheDocument()
    expect(screen.queryByText(/risco de ultrapassar|risk of exceeding/i)).not.toBeInTheDocument()
  })
})
