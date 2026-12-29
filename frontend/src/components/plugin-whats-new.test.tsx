import { fireEvent, screen, waitFor, within } from '@testing-library/react'
import { describe, expect, it } from 'vitest'

import { PluginWhatsNew } from '@/components/plugin-whats-new'
import { renderWithProviders } from '@/test/utils'

const RELEASES = [
  { version: '0.6.0', release: 'v0.6.0', published_at: null, notes: 'Adds rules.' },
  { version: '0.5.0', release: 'v0.5.0', published_at: null, notes: 'Fixes a crash.' },
]

function show(releases: typeof RELEASES) {
  return renderWithProviders(
    <PluginWhatsNew
      name="Home"
      releases={releases}
      repository="https://github.com/maria/casa"
      commit={'b'.repeat(40)}
    />,
  )
}

describe('PluginWhatsNew', () => {
  it('is only a button until it is pressed, then a dialog with every change', async () => {
    show(RELEASES)
    expect(screen.queryByText('Adds rules.')).not.toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: "What's new" }))
    const dialog = await screen.findByRole('dialog', { name: "What's new" })
    expect(within(dialog).getAllByRole('listitem').map((item) => item.textContent)).toEqual([
      '0.6.0Adds rules.',
      '0.5.0Fixes a crash.',
    ])

    fireEvent.click(within(dialog).getByRole('button', { name: 'Close' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
  })

  it('loads no image before it is opened', () => {
    show([{ ...RELEASES[0], notes: '![New rule](docs/rule.png)' }])
    expect(document.querySelector('img')).toBeNull()

    fireEvent.click(screen.getByRole('button', { name: "What's new" }))
    expect(document.querySelector('img')?.src).toBe(`https://raw.githubusercontent.com/maria/casa/${'b'.repeat(40)}/docs/rule.png`)
  })

  it('is not there without anything to tell', () => {
    show([])

    expect(screen.queryByRole('button')).not.toBeInTheDocument()
  })
})
