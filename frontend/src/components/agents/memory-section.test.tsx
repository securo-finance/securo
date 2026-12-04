import { fireEvent, screen, waitFor, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { renderWithProviders } from '@/test/utils'
import type { AgentMemoryList } from '@/lib/api'

const memory = vi.hoisted(() => ({ list: vi.fn(), add: vi.fn(), edit: vi.fn(), remove: vi.fn() }))
const update = vi.hoisted(() => vi.fn())
vi.mock('@/lib/api', () => ({ agents: { memory, update } }))
vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }))

import { MemorySection } from './memory-section'
import { MemoryReceipt } from './memory-receipt'
import { isMemoryResult } from '@/lib/agent-memory'

const list = (over: Partial<AgentMemoryList> = {}): AgentMemoryList => ({
  enabled: true,
  mine: [{ id: 'm1', scope: 'person', agent_only: false, content: 'Prefers short answers', source: 'agent', created_at: null, updated_at: null }],
  general: [{ id: 'g1', scope: 'general', agent_only: false, content: 'Home covers rent and bills', source: 'person', created_at: null, updated_at: null }],
  can_edit_general: true, max_entries: 40, max_chars: 4000, ...over,
})

describe('MemorySection', () => {
  beforeEach(() => {
    Object.values(memory).forEach((fn) => fn.mockReset())
    update.mockReset()
    memory.list.mockResolvedValue(list())
  })

  it('shows what it knows about you apart from what it knows in general', async () => {
    renderWithProviders(<MemorySection agentId="a1" canEditAgent />)
    const mine = await screen.findByTestId('memory-person')
    expect(mine).toHaveTextContent('About you')
    expect(mine).toHaveTextContent('Prefers short answers')
    expect(mine).toHaveTextContent('1 of 40')
    expect(screen.getByTestId('memory-general')).toHaveTextContent('Home covers rent and bills')
  })

  const entry = (id: string, content: string) => (
    { id, scope: 'person' as const, agent_only: false, content, source: 'person' as const, created_at: null, updated_at: null }
  )

  it('adds, edits and forgets entries, and shows the list as it stands after each', async () => {
    renderWithProviders(<MemorySection agentId="a1" canEditAgent />)
    const mine = await screen.findByTestId('memory-person')

    memory.add.mockImplementation(async () => {
      memory.list.mockResolvedValue(list({ mine: [entry('m1', 'Prefers short answers'), entry('m2', 'Has two kids')] }))
    })
    fireEvent.change(within(mine).getByLabelText(/I get paid on the 5th/), { target: { value: 'Has two kids' } })
    fireEvent.click(within(mine).getByRole('button', { name: 'Add' }))
    expect(await within(mine).findByText('Has two kids')).toBeInTheDocument()
    expect(within(mine).getByLabelText(/I get paid on the 5th/)).toHaveValue('')
    expect(mine).toHaveTextContent('2 of 40')

    memory.edit.mockImplementation(async () => {
      memory.list.mockResolvedValue(list({ mine: [entry('m1', 'Prefers very short answers'), entry('m2', 'Has two kids')] }))
    })
    fireEvent.click(within(mine).getAllByRole('button', { name: 'Edit' })[0])
    fireEvent.change(within(mine).getByLabelText('Edit entry'), { target: { value: 'Prefers very short answers' } })
    fireEvent.click(within(mine).getByRole('button', { name: 'Save' }))
    expect(await within(mine).findByText('Prefers very short answers')).toBeInTheDocument()
    expect(memory.edit).toHaveBeenCalledWith('m1', { content: 'Prefers very short answers' })

    memory.remove.mockImplementation(async () => {
      memory.list.mockResolvedValue(list({ mine: [entry('m2', 'Has two kids')] }))
    })
    fireEvent.click(within(mine).getAllByRole('button', { name: 'Forget' })[0])
    await waitFor(() => expect(within(mine).queryByText('Prefers very short answers')).toBeNull())
    expect(mine).toHaveTextContent('1 of 40')
  })

  it('keeps what was typed while an earlier entry was being saved', async () => {
    let finish: () => void = () => {}
    memory.add.mockImplementation(() => new Promise<void>((resolve) => { finish = resolve }))
    renderWithProviders(<MemorySection agentId="a1" canEditAgent />)
    const mine = await screen.findByTestId('memory-person')
    const input = within(mine).getByLabelText(/I get paid on the 5th/)
    fireEvent.change(input, { target: { value: 'Has two kids' } })
    fireEvent.click(within(mine).getByRole('button', { name: 'Add' }))
    fireEvent.change(input, { target: { value: 'Lives in Lisbon' } })
    finish()
    await waitFor(() => expect(memory.add).toHaveBeenCalled())
    await waitFor(() => expect(input).toHaveValue('Lives in Lisbon'))
  })

  it('says when the memory could not be loaded, and tries again', async () => {
    memory.list.mockRejectedValueOnce(new Error('down')).mockResolvedValue(list())
    renderWithProviders(<MemorySection agentId="a1" canEditAgent />)
    fireEvent.click(await screen.findByRole('button', { name: 'Try again' }))
    expect(await screen.findByText('Prefers short answers')).toBeInTheDocument()
  })

  it('lets a look-only member keep their own entries but not teach everyone', async () => {
    memory.list.mockResolvedValue(list({ can_edit_general: false }))
    renderWithProviders(<MemorySection agentId="a1" canEditAgent={false} />)
    const general = await screen.findByTestId('memory-general')
    expect(within(general).queryByRole('button', { name: 'Add' })).toBeNull()
    expect(within(general).queryByRole('button', { name: 'Forget' })).toBeNull()
    expect(within(screen.getByTestId('memory-person')).getByRole('button', { name: 'Add' })).toBeInTheDocument()
    expect(screen.getByRole('switch', { name: 'Remember across conversations' })).toBeDisabled()
  })

  it('switches memory off for the agent', async () => {
    update.mockImplementation(async () => { memory.list.mockResolvedValue(list({ enabled: false })) })
    renderWithProviders(<MemorySection agentId="a1" canEditAgent />)
    const toggle = await screen.findByRole('switch', { name: 'Remember across conversations' })
    expect(toggle).toHaveAttribute('aria-checked', 'true')
    fireEvent.click(toggle)
    await waitFor(() => expect(toggle).toHaveAttribute('aria-checked', 'false'))
    expect(update).toHaveBeenCalledWith('a1', { memory_enabled: false })
    expect(screen.getByText(/Memory is off/)).toBeInTheDocument()
  })
})

describe('MemoryReceipt', () => {
  beforeEach(() => Object.values(memory).forEach((fn) => fn.mockReset()))

  it('recognises a remember result, with or without the server prefix', () => {
    expect(isMemoryResult('remember', { kind: 'memory', changes: [] })).toBe(true)
    expect(isMemoryResult('securo__list_accounts', { kind: 'memory', changes: [] })).toBe(false)
    expect(isMemoryResult('remember', { error: 'Not saved' })).toBe(false)
    expect(isMemoryResult('notes__remember', { kind: 'memory', changes: [] })).toBe(false)
  })

  it('says what was saved and undoes it, last change first', async () => {
    memory.remove.mockResolvedValue(undefined)
    memory.edit.mockResolvedValue({})
    memory.add.mockResolvedValue({})
    renderWithProviders(
      <MemoryReceipt agentId="a1" changes={[
        { op: 'add', scope: 'person', id: 'n1', content: 'Paid on the 5th' },
        { op: 'update', scope: 'person', id: 'm1', content: 'Prefers tables', previous: 'Prefers lists' },
        { op: 'remove', scope: 'general', id: 'g1', previous: 'Old fact' },
      ]} />,
    )
    const receipt = screen.getByTestId('memory-receipt')
    expect(receipt).toHaveTextContent('Remembered: Paid on the 5th')
    expect(receipt).toHaveTextContent('Updated: Prefers tables')
    expect(receipt).toHaveTextContent('Forgot: Old fact')
    expect(receipt).toHaveTextContent(/Forgot: Old fact\s*for everyone/)
    fireEvent.click(within(receipt).getByRole('button', { name: 'Undo' }))
    await waitFor(() => expect(screen.getByText('Undone')).toBeInTheDocument())
    expect(memory.add).toHaveBeenCalledWith('a1', 'general', 'Old fact', undefined)
    expect(memory.edit).toHaveBeenCalledWith('m1', { content: 'Prefers lists' })
    expect(memory.remove).toHaveBeenCalledWith('n1')
    expect(memory.add.mock.invocationCallOrder[0]).toBeLessThan(memory.remove.mock.invocationCallOrder[0])
  })

  it('says when memory is full and nothing was saved', () => {
    renderWithProviders(<MemoryReceipt agentId="a1" changes={[]} full />)
    expect(screen.getByTestId('memory-receipt')).toHaveTextContent(/Memory is full/)
  })

  it('treats an entry already gone as undone', async () => {
    memory.remove.mockRejectedValue({ response: { status: 404 } })
    renderWithProviders(
      <MemoryReceipt agentId="a1" changes={[{ op: 'add', scope: 'person', id: 'n1', content: 'Paid on the 5th' }]} />,
    )
    fireEvent.click(screen.getByRole('button', { name: 'Undo' }))
    expect(await screen.findByText('Undone')).toBeInTheDocument()
  })

  it('asks before replacing a fact, and saves only what the person picks', async () => {
    memory.edit.mockResolvedValue({})
    memory.add.mockResolvedValue({})
    const ask = { op: 'ask' as const, scope: 'person' as const, agent_only: false, id: 'm1',
      previous: 'Saving for a trip to Japan', content: 'Saving for a new laptop' }
    const { unmount } = renderWithProviders(<MemoryReceipt agentId="a1" changes={[ask]} />)
    const question = screen.getByTestId('memory-question')
    expect(question).toHaveTextContent('Replace “Saving for a trip to Japan” with “Saving for a new laptop”?')
    expect(screen.queryByRole('button', { name: 'Undo' })).toBeNull()
    fireEvent.click(within(question).getByRole('button', { name: 'Replace' }))
    await waitFor(() => expect(screen.getByText('Replaced')).toBeInTheDocument())
    expect(memory.edit).toHaveBeenCalledWith('m1', { content: 'Saving for a new laptop' })
    unmount()
    renderWithProviders(<MemoryReceipt agentId="a1" changes={[ask]} />)
    fireEvent.click(screen.getByRole('button', { name: 'Keep both' }))
    await waitFor(() => expect(screen.getByText('Kept both')).toBeInTheDocument())
    expect(memory.add).toHaveBeenCalledWith('a1', 'person', 'Saving for a new laptop', false)
  })
})

describe('MemorySection agents', () => {
  beforeEach(() => {
    Object.values(memory).forEach((fn) => fn.mockReset())
    memory.list.mockResolvedValue(list())
  })

  it('shows which agents read an entry and moves it between all and this one', async () => {
    memory.edit.mockResolvedValue({})
    renderWithProviders(<MemorySection agentId="a1" canEditAgent />)
    const mine = await screen.findByTestId('memory-person')
    fireEvent.click(within(mine).getByRole('button', { name: 'All agents' }))
    await waitFor(() => expect(memory.edit).toHaveBeenCalledWith('m1', { agent_only: true, agent_id: 'a1' }))
  })

  it('adds an entry for this agent only', async () => {
    memory.add.mockResolvedValue({})
    renderWithProviders(<MemorySection agentId="a1" canEditAgent />)
    const mine = await screen.findByTestId('memory-person')
    fireEvent.change(within(mine).getByLabelText(/I get paid on the 5th/), { target: { value: 'Be blunt with me' } })
    fireEvent.click(within(mine).getByLabelText('Only this agent'))
    fireEvent.click(within(mine).getByRole('button', { name: 'Add' }))
    await waitFor(() => expect(memory.add).toHaveBeenCalledWith('a1', 'person', 'Be blunt with me', true))
  })
})
