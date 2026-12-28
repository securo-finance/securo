import { describe, expect, it, vi } from 'vitest'
import { screen } from '@testing-library/react'
import { renderWithProviders } from '@/test/utils'
import { BudgetCategoryTrend } from '@/components/budgets/budget-category-trend'
import type { BudgetCategoryTrendResponse } from '@/types'

vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({
    user: { preferences: { currency_display: 'BRL' } },
  }),
}))

const mockTrendData: BudgetCategoryTrendResponse = {
  category_id: 'cat-123',
  category_name: 'Alimentação',
  category_color: '#F59E0B',
  category_icon: 'utensils',
  points: [
    {
      month: '2026-04',
      month_label: 'Abr 26',
      actual_amount: 1000,
      projected_amount: 1000,
      budget_amount: 1200,
      difference: 200,
      percentage_used: 83.3,
      is_current_month: false,
      is_exceeded: false,
    },
    {
      month: '2026-05',
      month_label: 'Mai 26',
      actual_amount: 1400,
      projected_amount: 1400,
      budget_amount: 1200,
      difference: -200,
      percentage_used: 116.7,
      is_current_month: false,
      is_exceeded: true,
    },
    {
      month: '2026-06',
      month_label: 'Jun 26',
      actual_amount: 1100,
      projected_amount: 1100,
      budget_amount: 1200,
      difference: 100,
      percentage_used: 91.7,
      is_current_month: true,
      is_exceeded: false,
    },
  ],
  summary: {
    average_actual: 1166.67,
    total_actual: 3500,
    total_budget: 3600,
    highest_month: {
      month: '2026-05',
      amount: 1400,
    },
    months_exceeded: 1,
    total_months: 3,
  },
}

describe('BudgetCategoryTrend', () => {
  it('renders trend summary metrics and period buttons', () => {
    renderWithProviders(
      <BudgetCategoryTrend
        categoryId="cat-123"
        categoryName="Alimentação"
        categoryColor="#F59E0B"
        trendData={mockTrendData}
        selectedMonths={3}
        onSelectMonths={vi.fn()}
      />
    )

    expect(screen.getByRole('button', { name: /3 (Meses|Months)|3M/i })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /6 (Meses|Months)|6M/i })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /12 (Meses|Months)|12M/i })).toBeInTheDocument()
  })

  it('renders average and total metrics correctly', () => {
    renderWithProviders(
      <BudgetCategoryTrend
        categoryId="cat-123"
        categoryName="Alimentação"
        categoryColor="#F59E0B"
        trendData={mockTrendData}
        selectedMonths={3}
        onSelectMonths={vi.fn()}
      />
    )

    expect(screen.getByText(/Média Mensal|Monthly Average/i)).toBeInTheDocument()
    expect(screen.getByText(/Total no Período|Total in Period/i)).toBeInTheDocument()
  })

  it('shows create budget suggestion button when category has no budget', () => {
    const unbudgetedData: BudgetCategoryTrendResponse = {
      ...mockTrendData,
      summary: {
        ...mockTrendData.summary,
        total_budget: null,
      },
    }

    const onSetBudget = vi.fn()

    renderWithProviders(
      <BudgetCategoryTrend
        categoryId="cat-123"
        categoryName="Alimentação"
        categoryColor="#F59E0B"
        trendData={unbudgetedData}
        selectedMonths={3}
        onSelectMonths={vi.fn()}
        onSetBudgetFromAverage={onSetBudget}
        canWrite={true}
      />
    )

    const btn = screen.getByRole('button', { name: /Definir orçamento|Set budget/i })
    expect(btn).toHaveClass('max-w-full', 'whitespace-normal', 'h-auto')
  })

  it('renders accessible month buttons and triggers onMonthClick', async () => {
    const onMonthClick = vi.fn()

    const { user } = renderWithProviders(
      <BudgetCategoryTrend
        categoryId="cat-123"
        categoryName="Alimentação"
        categoryColor="#F59E0B"
        trendData={mockTrendData}
        selectedMonths={3}
        onSelectMonths={vi.fn()}
        onMonthClick={onMonthClick}
      />
    )

    const monthButtons = screen.getAllByRole('button', { name: /Audit month|Auditar mês/i })
    expect(monthButtons.length).toBe(3)
    await user.click(monthButtons[0])
    expect(onMonthClick).toHaveBeenCalledWith('2026-04')
  })
})
