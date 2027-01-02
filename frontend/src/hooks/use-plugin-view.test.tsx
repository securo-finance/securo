import { beforeEach, describe, expect, it, vi } from 'vitest'
import { act, renderHook, waitFor } from '@testing-library/react'
import { QueryClientProvider } from '@tanstack/react-query'

import { usePluginView } from '@/hooks/use-plugin-view'
import { pluginReportEntries } from '@/lib/library'
import { createTestQueryClient } from '@/test/utils'
import type { InstalledPlugin, PluginReportResponse } from '@/types'

const api = vi.hoisted(() => ({ reports: { plugin: vi.fn() } }))
vi.mock('@/lib/api', () => api)

const [entry] = pluginReportEntries([{
  plugin_id: 'your-name/savings-time', name: 'Savings time', reports: [{ key: 'savings-time', name: { en: 'Savings time' }, code: true }],
} as unknown as InstalledPlugin])

const answer = (custom?: object) =>
  ({ key: 'savings-time', code: true, currency: 'USD', rows: [], total: 0, view: { blocks: [{ type: 'text', text: 'plain', custom }] } }) as unknown as PluginReportResponse
const WIDGET = answer({ workspace_id: 'ws-1' })
const PLAIN = answer()

async function open(first: PluginReportResponse) {
  api.reports.plugin.mockResolvedValue(first)
  const client = createTestQueryClient()
  const hook = renderHook(({ month }) => usePluginView(entry, 'reports', `2026-0${month}-01`, `2026-0${month}-28`, undefined), {
    initialProps: { month: 1 },
    wrapper: ({ children }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
  })
  await waitFor(() => expect(hook.result.current.view).toBe(first.view))
  return { ...hook, client, refresh: () => act(() => client.invalidateQueries({ queryKey: ['reports'] })) }
}

beforeEach(() => { api.reports.plugin.mockReset() })

describe('usePluginView', () => {
  it('keeps a widget someone may be typing in through a refresh that failed, and while another month loads', async () => {
    const { result, rerender, refresh } = await open(WIDGET)
    api.reports.plugin.mockRejectedValue(new Error('boom'))
    await refresh()
    await waitFor(() => expect(result.current.status).toBe('error'))
    expect(result.current).toMatchObject({ hasWidget: true, view: WIDGET.view })
    api.reports.plugin.mockReturnValue(new Promise(() => {}))
    rerender({ month: 2 })
    expect(result.current).toMatchObject({ isLoading: false, isPlaceholderData: true, view: WIDGET.view })
  })

  it('shows a plain view that failed as failed, and never the numbers of another month', async () => {
    const { result, rerender, refresh } = await open(PLAIN)
    api.reports.plugin.mockRejectedValue(new Error('boom'))
    await refresh()
    await waitFor(() => expect(result.current).toMatchObject({ isError: true, hasWidget: false }))
    api.reports.plugin.mockReturnValue(new Promise(() => {}))
    rerender({ month: 2 })
    expect(result.current).toMatchObject({ isLoading: true, view: null })
  })

  it("never keeps another workspace's widget", async () => {
    const { result, rerender, client } = await open(WIDGET)
    api.reports.plugin.mockReturnValue(new Promise(() => {}))
    // What a switch does (`workspace-provider.tsx`).
    void client.resetQueries()
    await waitFor(() => expect(result.current).toMatchObject({ isLoading: true, view: null }))
    rerender({ month: 2 })
    expect(result.current).toMatchObject({ isLoading: true, view: null })
  })
})
