import { beforeEach, describe, expect, it, vi } from 'vitest'
import { act, renderHook, waitFor } from '@testing-library/react'
import { QueryClientProvider } from '@tanstack/react-query'
import type { ContextType, ReactNode } from 'react'

import { useLayout } from '@/hooks/use-layout'
import { WorkspaceContext } from '@/contexts/workspace-context'
import { createTestQueryClient } from '@/test/utils'

const server = vi.hoisted(() => ({
  // While true, every request fails, as if the server were down.
  down: false,
  saved: {} as Record<string, { id: string }[] | null>,
  // A save to a surface listed here waits until it's released.
  holds: {} as Record<string, Promise<void>>,
  // Reads wait on this, so a test can look before the server answers.
  gate: Promise.resolve() as Promise<void>,
}))

vi.mock('@/lib/api', () => ({
  uiLayouts: {
    get: async () => {
      await server.gate
      if (server.down) throw new Error('down')
      return { dashboard: null, reports: null, ...server.saved }
    },
    save: async (surface: string, items: { id: string }[]) => {
      await server.holds[surface]
      if (server.down) throw new Error('down')
      server.saved = { ...server.saved, [surface]: items }
    },
    reset: async (surface: string) => {
      server.saved = { ...server.saved, [surface]: null }
    },
  },
}))

beforeEach(() => {
  server.down = false
  server.saved = {}
  server.holds = {}
  server.gate = Promise.resolve()
})

function renderBoth() {
  const client = createTestQueryClient()
  const wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>
  return renderHook(() => ({ dashboard: useLayout('dashboard'), reports: useLayout('reports') }), { wrapper })
}

function renderInWorkspace(workspaceId: string) {
  const client = createTestQueryClient()
  const workspace = { requestWorkspaceId: workspaceId } as unknown as ContextType<typeof WorkspaceContext>
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>
      <WorkspaceContext.Provider value={workspace}>{children}</WorkspaceContext.Provider>
    </QueryClientProvider>
  )
  return renderHook(() => useLayout('dashboard'), { wrapper })
}

describe('remembered arrangement', () => {
  it('is ready at once with what this browser read last, then takes the server answer', async () => {
    localStorage.setItem('securo.layouts.ws-1', JSON.stringify({ dashboard: [{ id: 'goals' }], reports: null }))
    let release: () => void = () => {}
    server.gate = new Promise((done) => { release = done })
    server.saved = { dashboard: [{ id: 'overview' }] }

    const { result } = renderInWorkspace('ws-1')

    expect(result.current.ready).toBe(true)
    expect(result.current.ids).toEqual(['goals'])

    release()
    await waitFor(() => expect(result.current.ids).toEqual(['overview']))
    expect(JSON.parse(localStorage.getItem('securo.layouts.ws-1') ?? 'null')).toEqual({
      dashboard: [{ id: 'overview' }],
      reports: null,
    })
  })

  it('waits for the server when nothing is remembered for the workspace', async () => {
    localStorage.setItem('securo.layouts.ws-2', JSON.stringify({ dashboard: [{ id: 'goals' }], reports: null }))
    let release: () => void = () => {}
    server.gate = new Promise((done) => { release = done })

    const { result } = renderInWorkspace('ws-1')
    expect(result.current.ready).toBe(false)

    release()
    await waitFor(() => expect(result.current.ready).toBe(true))
  })

  it('ignores a remembered value it cannot read', async () => {
    localStorage.setItem('securo.layouts.ws-1', '{"dashboard": "goals"}')
    let release: () => void = () => {}
    server.gate = new Promise((done) => { release = done })

    const { result } = renderInWorkspace('ws-1')
    expect(result.current.ready).toBe(false)
    release()
  })
})

describe('useLayout', () => {
  it("doesn't let one surface's save bring back the other's old arrangement", async () => {
    const { result } = renderBoth()
    await waitFor(() => expect(result.current.reports.ready).toBe(true))

    let release: () => void = () => {}
    server.holds.reports = new Promise((done) => { release = done })
    act(() => result.current.reports.save([{ id: 'net_worth' }]))
    act(() => result.current.dashboard.save([{ id: 'overview' }]))

    // The dashboard save landed and was read back; the pending report choice stays.
    await waitFor(() => expect(server.saved.dashboard).toEqual([{ id: 'overview' }]))
    await new Promise((done) => setTimeout(done, 20))
    expect(result.current.reports.ids).toEqual(['net_worth'])
    expect(result.current.dashboard.ids).toEqual(['overview'])

    release()
    await waitFor(() => expect(server.saved.reports).toEqual([{ id: 'net_worth' }]))
    expect(result.current.reports.ids).toEqual(['net_worth'])
  })

  it('sends saves to a surface in the order they were made', async () => {
    const { result } = renderBoth()
    await waitFor(() => expect(result.current.dashboard.ready).toBe(true))
    let release: () => void = () => {}
    server.holds.dashboard = new Promise((done) => { release = done })

    act(() => result.current.dashboard.save([{ id: 'goals' }]))
    act(() => result.current.dashboard.save([{ id: 'overview' }, { id: 'goals', span: 4 }]))
    release()

    await waitFor(() => expect(server.saved.dashboard).toEqual([{ id: 'overview' }, { id: 'goals', span: 4 }]))
    expect(result.current.dashboard.ids).toEqual(['overview', 'goals'])
  })

  it('puts back the last arrangement when a save fails and the server can\'t be read either', async () => {
    server.saved = { dashboard: [{ id: 'goals' }] }
    const { result } = renderBoth()
    await waitFor(() => expect(result.current.dashboard.ids).toEqual(['goals']))

    let release: () => void = () => {}
    server.holds.dashboard = new Promise((done) => { release = done })
    act(() => result.current.dashboard.save([{ id: 'overview' }]))
    await waitFor(() => expect(result.current.dashboard.ids).toEqual(['overview']))

    server.down = true
    release()
    await waitFor(() => expect(result.current.dashboard.ids).toEqual(['goals']))
  })

  it('goes back to what the server last had, not to an unsaved arrangement in between', async () => {
    server.saved = { dashboard: [{ id: 'goals' }] }
    const { result } = renderBoth()
    await waitFor(() => expect(result.current.dashboard.ids).toEqual(['goals']))

    let release: () => void = () => {}
    server.holds.dashboard = new Promise((done) => { release = done })
    act(() => result.current.dashboard.save([{ id: 'overview' }]))
    act(() => result.current.dashboard.save([{ id: 'transactions' }]))
    await waitFor(() => expect(result.current.dashboard.ids).toEqual(['transactions']))

    server.down = true
    release()
    await waitFor(() => expect(result.current.dashboard.ids).toEqual(['goals']))
  })
})
