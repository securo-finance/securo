import { fireEvent, screen, waitFor, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { renderWithProviders } from '@/test/utils'
import type { AgentMemoryList } from '@/lib/api'

const memory = vi.hoisted(() => ({ list: vi.fn(), add: vi.fn(), edit: vi.fn(), remove: vi.fn() }))
const update = vi.hoisted(() => vi.fn())
vi.mock('@/lib/api', () => ({ agents: { memory, update } }))
vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }))

import { MemorySection } from './memory-section'
import { MemoryReceipt, isMemoryResult } from './memory-receipt'

const list = (over: Partial<AgentMemoryList> = {}): AgentMemoryList => ({
  enabled: true,
  mine: [{ id: 'm1', scope: 'person', content: 'Prefers short answers', source: 'agent', created_at: null, updated_at: null }],
  general: [{ id: 'g1', scope: 'agent', content: 'Home covers rent and bills', source: 'person', created_at: null, updated_at: null }],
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
    expect(screen.getByTestId('memory-agent')).toHaveTextContent('Home covers rent and bills')
  })

  it('adds, edits and forgets entries', async () => {
    memory.add.mockResolvedValue({})
    memory.edit.mockResolvedValue({})
    memory.remove.mockResolvedValue(undefined)
    renderWithProviders(<MemorySection agentId="a1" canEditAgent />)
    const mine = await screen.findByTestId('memory-person')
    fireEvent.change(within(mine).getByLabelText(/I get paid on the 5th/), { target: { value: 'Has two kids' } })
    fireEvent.click(within(mine).getByRole('button', { name: 'Add' }))
    await waitFor(() => expect(memory.add).toHaveBeenCalledWith('a1', 'person', 'Has two kids'))
    fireEvent.click(within(mine).getByRole('button', { name: 'Edit' }))
    fireEvent.change(within(mine).getByLabelText('Edit entry'), { target: { value: 'Prefers very short answers' } })
    fireEvent.click(within(mine).getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(memory.edit).toHaveBeenCalledWith('m1', 'Prefers very short answers'))
    fireEvent.click(within(mine).getByRole('button', { name: 'Forget' }))
    await waitFor(() => expect(memory.remove).toHaveBeenCalledWith('m1'))
  })

  it('lets a look-only member keep their own entries but not teach everyone', async () => {
    memory.list.mockResolvedValue(list({ can_edit_general: false }))
    renderWithProviders(<MemorySection agentId="a1" canEditAgent={false} />)
    const general = await screen.findByTestId('memory-agent')
    expect(within(general).queryByRole('button', { name: 'Add' })).toBeNull()
    expect(within(general).queryByRole('button', { name: 'Forget' })).toBeNull()
    expect(within(screen.getByTestId('memory-person')).getByRole('button', { name: 'Add' })).toBeInTheDocument()
    expect(screen.getByRole('switch', { name: 'Remember across conversations' })).toBeDisabled()
  })

  it('switches memory off for the agent', async () => {
    update.mockResolvedValue({})
    renderWithProviders(<MemorySection agentId="a1" canEditAgent />)
    fireEvent.click(await screen.findByRole('switch', { name: 'Remember across conversations' }))
    await waitFor(() => expect(update).toHaveBeenCalledWith('a1', { memory_enabled: false }))
  })
})

describe('MemoryReceipt', () => {
  beforeEach(() => Object.values(memory).forEach((fn) => fn.mockReset()))

  it('recognises a remember result, with or without the server prefix', () => {
    expect(isMemoryResult('remember', { kind: 'memory', changes: [] })).toBe(true)
    expect(isMemoryResult('securo__list_accounts', { kind: 'memory', changes: [] })).toBe(false)
    expect(isMemoryResult('remember', { error: 'Not saved' })).toBe(false)
  })

  it('says what was saved and undoes it, last change first', async () => {
    memory.remove.mockResolvedValue(undefined)
    memory.edit.mockResolvedValue({})
    memory.add.mockResolvedValue({})
    renderWithProviders(
      <MemoryReceipt agentId="a1" changes={[
        { op: 'add', scope: 'person', id: 'n1', content: 'Paid on the 5th' },
        { op: 'update', scope: 'person', id: 'm1', content: 'Prefers tables', previous: 'Prefers lists' },
        { op: 'remove', scope: 'agent', id: 'g1', previous: 'Old fact' },
      ]} />,
    )
    const receipt = screen.getByTestId('memory-receipt')
    expect(receipt).toHaveTextContent('Remembered: Paid on the 5th')
    expect(receipt).toHaveTextContent('Updated: Prefers tables')
    expect(receipt).toHaveTextContent('Forgot: Old fact')
    expect(receipt).toHaveTextContent(/Forgot: Old fact\s*for everyone/)
    fireEvent.click(within(receipt).getByRole('button', { name: 'Undo' }))
    await waitFor(() => expect(screen.getByText('Undone')).toBeInTheDocument())
    expect(memory.add).toHaveBeenCalledWith('a1', 'agent', 'Old fact')
    expect(memory.edit).toHaveBeenCalledWith('m1', 'Prefers lists')
    expect(memory.remove).toHaveBeenCalledWith('n1')
    expect(memory.add.mock.invocationCallOrder[0]).toBeLessThan(memory.remove.mock.invocationCallOrder[0])
  })

  it('treats an entry already gone as undone', async () => {
    memory.remove.mockRejectedValue({ response: { status: 404 } })
    renderWithProviders(
      <MemoryReceipt agentId="a1" changes={[{ op: 'add', scope: 'person', id: 'n1', content: 'Paid on the 5th' }]} />,
    )
    fireEvent.click(screen.getByRole('button', { name: 'Undo' }))
    expect(await screen.findByText('Undone')).toBeInTheDocument()
  })
})
