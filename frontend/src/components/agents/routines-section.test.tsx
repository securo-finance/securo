import { fireEvent, screen, waitFor, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { renderWithProviders } from '@/test/utils'
import type { AgentRoutine } from '@/lib/api'

const api = vi.hoisted(() => ({
  list: vi.fn(), create: vi.fn(), update: vi.fn(), remove: vi.fn(), runNow: vi.fn(), runs: vi.fn(), run: vi.fn(),
}))
const role = vi.hoisted(() => ({ canWrite: true }))
vi.mock('@/lib/api', () => ({ agents: { routines: api } }))
vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn() } }))
vi.mock('@/contexts/workspace-context', () => ({ useWorkspace: () => role }))
vi.mock('@/hooks/use-timezone', () => ({ useEffectiveTimezone: () => 'America/Sao_Paulo' }))

import { RoutinesSection } from './routines-section'

const routine = (over: Partial<AgentRoutine> = {}): AgentRoutine => ({
  id: 'r1', agent_id: 'a1', name: 'Cheaper subscriptions', instructions: 'Search the web for cheaper plans.',
  schedule: { frequency: 'weekly', weekdays: [0], time: '09:00' }, notify: 'new', active: true, paused_reason: null,
  next_run_at: '2026-12-07T12:00:00Z', last_run_at: null, created_by: 'u1', mine: true, can_manage: true,
  last_run: null, ...over,
})

function render(path = '/agents/a1', onAsk = vi.fn()) {
  renderWithProviders(<RoutinesSection agentId="a1" onAsk={onAsk} />, { route: path })
  return onAsk
}

describe('RoutinesSection', () => {
  beforeEach(() => {
    role.canWrite = true
    Object.values(api).forEach((fn) => fn.mockReset())
    api.list.mockResolvedValue([routine()])
    api.runs.mockResolvedValue([])
  })

  it('lists each routine with when it runs and how its last run went', async () => {
    api.list.mockResolvedValue([routine({
      last_run: { id: 'run1', status: 'reported', trigger: 'schedule', report_title: 'Found a cheaper internet plan',
        error: null, reason: null, conversation_id: 'c1', created_at: '2026-12-03T12:00:00Z', finished_at: '2026-12-03T12:01:00Z' },
    })])
    render()
    const row = await screen.findByTestId('routine-r1')
    expect(row).toHaveTextContent('Cheaper subscriptions')
    expect(row).toHaveTextContent(/Every week \(Mon\) at 09:00/)
    expect(within(row).getByTestId('routine-last-run')).toHaveTextContent('Reported')
    expect(within(row).getByRole('button', { name: 'Found a cheaper internet plan' })).toBeInTheDocument()
  })

  it('says why a run failed in words, with the detail on hover', async () => {
    api.list.mockResolvedValue([routine({
      last_run: { id: 'run9', status: 'failed', trigger: 'schedule', report_title: null, error: 'took too long',
        reason: 'timeout', conversation_id: null, created_at: '2026-12-03T12:00:00Z', finished_at: '2026-12-03T12:10:00Z' },
    })])
    render()
    const last = within(await screen.findByTestId('routine-r1')).getByTestId('routine-last-run')
    expect(last).toHaveTextContent('Failed')
    expect(within(last).getByText('Took longer than 10 minutes')).toHaveAttribute('title', 'took too long')
  })

  it('sets a routine up with its schedule and closes the form', async () => {
    api.list.mockResolvedValue([])
    api.create.mockImplementation(async () => {
      api.list.mockResolvedValue([routine()])
      return routine()
    })
    render()
    fireEvent.click(await screen.findByRole('button', { name: 'New routine' }))
    fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'Cheaper subscriptions' } })
    fireEvent.change(screen.getByLabelText('Instructions'), { target: { value: 'Search the web for cheaper plans.' } })
    fireEvent.change(screen.getByLabelText('Time'), { target: { value: '07:30' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(api.create).toHaveBeenCalledWith('a1', {
      name: 'Cheaper subscriptions', instructions: 'Search the web for cheaper plans.',
      schedule: { frequency: 'daily', time: '07:30' }, notify: 'new',
    }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    expect(await screen.findByTestId('routine-r1')).toBeInTheDocument()
  })

  it('runs one now, and shows it running', async () => {
    api.runNow.mockImplementation(async () => {
      api.list.mockResolvedValue([routine({ last_run: { id: 'run2', status: 'running', trigger: 'manual', report_title: null,
        error: null, reason: null, conversation_id: null, created_at: '2026-12-04T12:00:00Z', finished_at: null } })])
      return { id: 'run2' }
    })
    render()
    fireEvent.click(await screen.findByRole('button', { name: 'Run now' }))
    await waitFor(() => expect(api.runNow).toHaveBeenCalledWith('r1'))
    expect(await screen.findByText('Running')).toBeInTheDocument()
  })

  it('opens the report a notification points at, and asking continues it in the chat', async () => {
    api.run.mockResolvedValue({ id: 'run1', routine_id: 'r1', status: 'reported', trigger: 'schedule',
      report_title: 'Found a cheaper internet plan', report: 'Plan X costs **R$ 40 less**.', error: null, reason: null,
      conversation_id: 'c1', created_at: '2026-12-03T12:00:00Z', finished_at: '2026-12-03T12:01:00Z' })
    const onAsk = render('/agents/a1?tab=routines&run=run1')
    const dialog = await screen.findByTestId('routine-report')
    expect(await within(dialog).findByText('Found a cheaper internet plan')).toBeInTheDocument()
    expect(await within(dialog).findByText('R$ 40 less')).toBeInTheDocument()
    fireEvent.click(within(dialog).getByRole('button', { name: 'Ask about this' }))
    expect(onAsk).toHaveBeenCalledWith('c1')
  })

  it('says the list could not load, apart from an empty one, and retries', async () => {
    api.list.mockRejectedValue(new Error('500'))
    render()
    expect(await screen.findByText("Couldn't load the routines.", {}, { timeout: 4000 })).toBeInTheDocument()
    expect(screen.queryByText(/No routines yet/)).not.toBeInTheDocument()
    api.list.mockResolvedValue([routine()])
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }))
    expect(await screen.findByTestId('routine-r1')).toBeInTheDocument()
  })

  it('keeps an open history current after Run now', async () => {
    api.runs.mockResolvedValue([])
    api.runNow.mockImplementation(async () => {
      api.runs.mockResolvedValue([{ id: 'run3', status: 'reported', trigger: 'manual', report_title: 'Done',
        error: null, reason: null, conversation_id: 'c3', created_at: '2026-12-04T12:00:00Z', finished_at: '2026-12-04T12:01:00Z' }])
      return { id: 'run3' }
    })
    render()
    fireEvent.click(await screen.findByRole('button', { name: 'History' }))
    fireEvent.click(screen.getByRole('button', { name: 'Run now' }))
    const history = await screen.findByTestId('routine-history')
    expect(await within(history).findByRole('button', { name: 'Done' })).toBeInTheDocument()
  })

  it('lets someone who cannot change it only look', async () => {
    role.canWrite = false
    api.list.mockResolvedValue([routine({ can_manage: false, mine: false })])
    render()
    await screen.findByTestId('routine-r1')
    expect(screen.queryByRole('button', { name: 'New routine' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Run now' })).not.toBeInTheDocument()
    expect(screen.queryByRole('switch')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'History' })).toBeInTheDocument()
  })
})
