import { afterEach, describe, expect, it, vi } from 'vitest'
import { screen } from '@testing-library/react'

import { AgentChart, type ChartSpec } from '@/components/agents/agent-chart'
import { formatCurrency } from '@/lib/format'
import { renderWithProviders } from '@/test/utils'

// The number format the workspace writes in, which can differ from the
// interface language (a Portuguese interface set to 1,234.56).
const display = vi.hoisted(() => ({ locale: 'en-US' }))

vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => display.locale,
  useDateLocale: () => display.locale,
}))

afterEach(() => {
  display.locale = 'en-US'
})

const parts = (type: ChartSpec['type']): ChartSpec => ({
  type,
  title: 'Where it went',
  currency: 'EUR',
  data: [
    { name: 'Food', value: 100 },
    { name: 'Rent', value: 300 },
    { name: 'Refund', value: -20 },
  ],
})

describe('AgentChart breakdown', () => {
  // `pie` is what chats saved before #2403 hold: it draws as a breakdown too.
  it.each(['breakdown', 'pie'] as const)('draws a %s as ranked bars, each share and value written out', (type) => {
    renderWithProviders(<AgentChart spec={parts(type)} />)
    const rows = screen.getAllByRole('listitem')
    // Largest first; nothing at zero or below, which takes no share of a whole.
    expect(rows.map((row) => row.querySelector('span')!.textContent)).toEqual(['Rent', 'Food'])
    expect(rows[0]).toHaveTextContent('75.0%')
    expect(rows[0]).toHaveTextContent(formatCurrency(300, 'EUR', undefined))
    expect(rows[0].querySelector<HTMLElement>('[aria-hidden] > div')!.style.width).toBe('75%')
    expect(screen.queryByText('Refund')).not.toBeInTheDocument()
  })

  it('writes each share in the workspace number format', () => {
    display.locale = 'pt-BR'
    renderWithProviders(<AgentChart spec={parts('breakdown')} />)
    expect(screen.getAllByRole('listitem')[0]).toHaveTextContent('75,0%')
  })

  it('keeps small parts in proportion to each other', () => {
    renderWithProviders(<AgentChart spec={{ type: 'breakdown', data: [{ name: 'Big', value: 990 }, { name: 'Small', value: 9 }, { name: 'Tiny', value: 1 }] }} />)
    const widths = screen.getAllByRole('listitem').map((row) => parseFloat(row.querySelector<HTMLElement>('[aria-hidden] > div')!.style.width))
    expect(widths[1]).toBeCloseTo(0.9)
    expect(widths[2]).toBeCloseTo(0.1)
  })
})
