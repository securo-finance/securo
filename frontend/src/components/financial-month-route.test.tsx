import { fireEvent, render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import { FinancialMonthRoute } from '@/components/financial-month-route'
import { WorkspaceContext } from '@/contexts/workspace-context'
import '@/test/utils'

function renderWith(value: object) {
  return render(
    <WorkspaceContext.Provider value={value as never}>
      <FinancialMonthRoute>
        <p>the page</p>
      </FinancialMonthRoute>
    </WorkspaceContext.Provider>,
  )
}

describe('FinancialMonthRoute', () => {
  it('shows the page once the spans are known', () => {
    renderWith({ financialMonthFailed: false })
    expect(screen.getByText('the page')).toBeInTheDocument()
  })

  it('holds the page back while the spans are loading', () => {
    renderWith({ isLoading: true })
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
