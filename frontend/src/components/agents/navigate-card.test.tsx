import { fireEvent, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { Route, Routes, useLocation } from 'react-router-dom'

import { renderWithProviders } from '@/test/utils'
import { NavigateCard } from './navigate-card'
import { Markdown } from './markdown'
import { OpenPageContext, isNavigateResult, type NavigateResult } from '@/lib/agent-navigation'

const page: NavigateResult = {
  kind: 'navigate', page: 'transactions', title: 'Transactions', url: '/transactions?uncategorized=1',
  filters: { uncategorized: '1' }, label: 'Uncategorized this month', open: false,
}

function Where() {
  const location = useLocation()
  return <p data-testid="where">{location.pathname + location.search}</p>
}

describe('pages the assistant opens', () => {
  it('recognises a show_page result and nothing else', () => {
    expect(isNavigateResult('show_page', page)).toBe(true)
    expect(isNavigateResult('securo__show_page', page)).toBe(false)
    expect(isNavigateResult('show_page', { ...page, url: 'https://evil.example' })).toBe(false)
    expect(isNavigateResult('show_page', { error: 'No page' })).toBe(false)
  })

  it('offers the page with what it shows, and goes there', () => {
    renderWithProviders(
      <Routes><Route path="*" element={<><NavigateCard data={page} /><Where /></>} /></Routes>,
      { route: '/agents/a1' },
    )
    expect(screen.getByTestId('navigate-card')).toHaveTextContent('Uncategorized this month')
    expect(screen.getByTestId('navigate-card')).toHaveTextContent('Transactions')
    fireEvent.click(screen.getByRole('button', { name: /Open/ }))
    expect(screen.getByTestId('where')).toHaveTextContent('/transactions?uncategorized=1')
  })

  it('lets the chat around it decide how a page opens', () => {
    const openPage = vi.fn()
    renderWithProviders(
      <OpenPageContext.Provider value={openPage}><NavigateCard data={{ ...page, open: true }} /></OpenPageContext.Provider>,
    )
    fireEvent.click(screen.getByRole('button', { name: /Open again/ }))
    expect(openPage).toHaveBeenCalledWith('/transactions?uncategorized=1')
  })

  it('opens links inside Securo in place and other sites in a new tab', () => {
    const openPage = vi.fn()
    renderWithProviders(
      <OpenPageContext.Provider value={openPage}>
        <Markdown>{'See [your budgets](/budgets?month=2026-11) or [the docs](https://docs.usesecuro.com).'}</Markdown>
      </OpenPageContext.Provider>,
    )
    fireEvent.click(screen.getByRole('link', { name: 'your budgets' }))
    expect(openPage).toHaveBeenCalledWith('/budgets?month=2026-11')
    const external = screen.getByRole('link', { name: 'the docs' })
    expect(external).toHaveAttribute('target', '_blank')
  })
})
