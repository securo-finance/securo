import { describe, expect, it } from 'vitest'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'

import { InfoTip } from '@/components/ui/info-tip'
import { TooltipProvider } from '@/components/ui/tooltip'

const TEXT = 'Estimates future inflows and outflows from your history average'

function renderTip() {
  const user = userEvent.setup()
  render(
    <TooltipProvider delayDuration={0}>
      <InfoTip label={TEXT}>
        <button type="button" aria-label="Explain">?</button>
      </InfoTip>
      <button type="button">Elsewhere</button>
    </TooltipProvider>,
  )
  return { user, help: screen.getByRole('button', { name: 'Explain' }) }
}

const pinned = () => screen.queryByRole('dialog')

describe('InfoTip', () => {
  it('pins the explanation open on a click and closes it on the next one', async () => {
    const { user, help } = renderTip()

    await user.click(help)
    expect(await screen.findByRole('dialog')).toHaveTextContent(TEXT)
    expect(help).toHaveAttribute('aria-expanded', 'true')
    // The pinned one replaces the hint; the text is not shown twice.
    expect(screen.queryByRole('tooltip')).not.toBeInTheDocument()

    await user.click(help)
    await waitFor(() => expect(pinned()).not.toBeInTheDocument())
  })

  it('opens on a tap, which a tooltip alone ignores, and closes on a tap outside', async () => {
    const { user, help } = renderTip()

    await user.pointer([{ keys: '[TouchA]', target: help }])
    expect(await screen.findByRole('dialog')).toHaveTextContent(TEXT)

    await user.pointer([{ keys: '[TouchA]', target: screen.getByRole('button', { name: 'Elsewhere' }) }])
    await waitFor(() => expect(pinned()).not.toBeInTheDocument())
  })

  it('opens on Enter and on Space, and Esc closes it', async () => {
    const { user, help } = renderTip()
    help.focus()

    await user.keyboard('{Enter}')
    expect(await screen.findByRole('dialog')).toHaveTextContent(TEXT)
    await user.keyboard('{Escape}')
    await waitFor(() => expect(pinned()).not.toBeInTheDocument())
    // Focus is back on the "?", and the same text does not pop up again as a hint.
    expect(help).toHaveFocus()
    expect(screen.queryByRole('tooltip')).not.toBeInTheDocument()

    await user.keyboard(' ')
    expect(await screen.findByRole('dialog')).toHaveTextContent(TEXT)
  })

  it('keeps the hint open while the pointer moves from the button into it', async () => {
    const { user, help } = renderTip()

    await user.hover(help)
    const hint = await screen.findByRole('tooltip')
    // Radix renders the text twice (one copy for screen readers); hover the visible one.
    await user.hover(hint.parentElement!)
    expect(screen.getByRole('tooltip')).toHaveTextContent(TEXT)
  })

  it('stays quiet after the pinned one closes until the pointer leaves, then hints again', async () => {
    const { user, help } = renderTip()

    await user.click(help)
    await screen.findByRole('dialog')
    await user.keyboard('{Escape}')
    await waitFor(() => expect(pinned()).not.toBeInTheDocument())
    expect(screen.queryByRole('tooltip')).not.toBeInTheDocument()

    await user.unhover(help)
    expect(screen.queryByRole('tooltip')).not.toBeInTheDocument()
    await user.hover(help)
    expect(await screen.findByRole('tooltip')).toHaveTextContent(TEXT)
  })

  it('still shows the explanation as a hint on hover and on keyboard focus', async () => {
    const { user, help } = renderTip()

    await user.hover(help)
    expect(await screen.findByRole('tooltip')).toHaveTextContent(TEXT)
    expect(pinned()).not.toBeInTheDocument()

    // Radix closes it once the pointer moves on outside the button, the hint and the
    // path between them; jsdom lays nothing out, so the move needs coordinates.
    const elsewhere = screen.getByRole('button', { name: 'Elsewhere' })
    await user.pointer([
      { target: elsewhere, coords: { clientX: 0, clientY: 0 } },
      { target: elsewhere, coords: { clientX: 500, clientY: 500 } },
    ])
    await waitFor(() => expect(screen.queryByRole('tooltip')).not.toBeInTheDocument())

    await user.tab()
    expect(help).toHaveFocus()
    expect(await screen.findByRole('tooltip')).toHaveTextContent(TEXT)
  })
})
