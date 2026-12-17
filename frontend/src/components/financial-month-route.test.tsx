import { fireEvent, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import { FinancialMonthRoute } from '@/components/financial-month-route'
import { WorkspaceContext } from '@/contexts/workspace-context'
import { renderWithProviders } from '@/test/utils'

function renderWith(value: object) {
  return renderWithProviders(
    <WorkspaceContext.Provider value={value as never}>
      <FinancialMonthRoute>
        <p>the page</p>
      </FinancialMonthRoute>
    </WorkspaceContext.Provider>,
  )
}

// Never answers: the timezone stays unknown.
vi.mock('@/lib/api', () => ({ timezones: { list: () => new Promise(() => {}) } }))

describe('FinancialMonthRoute', () => {
  it('shows the page once the spans are known', () => {
    renderWith({ financialMonthFailed: false })
    expect(screen.getByText('the page')).toBeInTheDocument()
  })

  it('holds the page back while the spans are loading', () => {
    renderWith({ isLoading: true })
    expect(screen.queryByText('the page')).not.toBeInTheDocument()
  })

  it('holds a page under a rule back while the timezone is loading', () => {
    renderWith({ current: { id: 'ws-1', financial_month_mode: 'fixed_day', financial_month_day: 21 } })
    expect(screen.queryByText('the page')).not.toBeInTheDocument()
  })

  it('offers a retry in place of the page when they could not be loaded', () => {
    const retry = vi.fn()
    renderWith({ financialMonthFailed: true, retryFinancialMonth: retry })
    expect(screen.queryByText('the page')).not.toBeInTheDocument()
    fireEvent.click(screen.getByRole('button'))
    expect(retry).toHaveBeenCalled()
  })
})
