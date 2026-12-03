import { fireEvent, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import { renderWithProviders } from '@/test/utils'
import type { AgentRunNow, AgentUnreadAnswer } from '@/lib/api'
import { AgentButton } from './agent-button'

const run = (over: Partial<AgentRunNow> = {}): AgentRunNow => ({
  run_id: 'r1', conversation_id: 'c1', agent_id: 'a1', label: 'Weekend spending?',
  activity: 'tool:securo__list_transactions', started_at: Date.now() / 1000 - 75, ...over,
})
const answer: AgentUnreadAnswer = { conversation_id: 'c2', agent_id: 'a1', title: 'Budgets check', answered_at: new Date().toISOString() }

function setup(runs: AgentRunNow[], unread: AgentUnreadAnswer[] = []) {
  const onOpen = vi.fn()
  const onOpenRun = vi.fn()
  const onOpenUnread = vi.fn()
  renderWithProviders(
    <AgentButton runs={runs} unread={unread} onOpen={onOpen} onOpenRun={onOpenRun} onOpenUnread={onOpenUnread} variant="pill" title="Agent" />,
  )
  return { onOpen, onOpenRun, onOpenUnread, button: screen.getByRole('button', { name: /Agent/ }) }
}

describe('AgentButton', () => {
  it('is a plain button with nothing going on, and shows no card on hover', () => {
    const { button, onOpen } = setup([])
    expect(button).not.toHaveAttribute('data-working')
    expect(screen.queryByTestId('agent-working-ring')).not.toBeInTheDocument()
    fireEvent.pointerEnter(button)
    expect(screen.queryByTestId('agent-runs-list')).not.toBeInTheDocument()
    fireEvent.click(button)
    expect(onOpen).toHaveBeenCalled()
  })

  it('moves while a run works, and hovering shows what it is doing', async () => {
    const { button, onOpenRun } = setup([run()])
    expect(button).toHaveAttribute('data-working', 'true')
    expect(screen.getByTestId('agent-working-ring')).toBeInTheDocument()
    fireEvent.pointerEnter(button)
    expect(await screen.findByText('Weekend spending?')).toBeInTheDocument()
    expect(screen.getByText('Using list transactions')).toBeInTheDocument()
    expect(screen.getByText('1m 15s')).toBeInTheDocument()
    fireEvent.click(screen.getByText('Weekend spending?'))
    expect(onOpenRun).toHaveBeenCalledWith(expect.objectContaining({ run_id: 'r1' }))
  })

  it('counts answers not seen yet and lists them on hover', async () => {
    const { button, onOpenUnread } = setup([], [answer])
    expect(screen.getByTestId('agent-unread-count')).toHaveTextContent('1')
    fireEvent.pointerEnter(button)
    fireEvent.click(await screen.findByText('Budgets check'))
    expect(onOpenUnread).toHaveBeenCalledWith(answer)
  })
})
