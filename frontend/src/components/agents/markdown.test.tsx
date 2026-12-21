import { describe, expect, it, vi } from 'vitest'
import { screen } from '@testing-library/react'

import { Markdown } from '@/components/agents/markdown'
import { renderWithProviders } from '@/test/utils'

// A chart's shares follow the workspace number format, which the app shell
// provides through the signed-in user.
vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => 'en-US',
  useDateLocale: () => 'en-US',
}))

const fence = (body: string) => '```securo-chart\n' + body + '\n```'

describe('Markdown securo-chart blocks', () => {
  it('draws a chart in place of the code block, not inside it', () => {
    const spec = { type: 'breakdown', title: 'Where it went', data: [{ name: 'Rent', value: 3 }, { name: 'Food', value: 1 }] }
    renderWithProviders(<Markdown>{`Here it is.\n\n${fence(JSON.stringify(spec))}`}</Markdown>)
    const chart = screen.getByText('Where it went').closest('figure')!
    // In the <pre> it took the code block's frame, monospace font and whitespace.
    expect(chart.closest('pre')).toBeNull()
    expect(document.querySelector('pre')).toBeNull()
    expect(screen.getByText('Rent')).toBeInTheDocument()
  })

  it('keeps a body that is not JSON as a code block, so what the model sent stays readable', () => {
    renderWithProviders(<Markdown>{fence('{ not json')}</Markdown>)
    expect(screen.getByText('{ not json').closest('pre')).not.toBeNull()
  })
})
