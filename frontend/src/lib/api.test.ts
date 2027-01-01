/** @vitest-environment jsdom */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { InternalAxiosRequestConfig } from 'axios'
import { api, assets, notifications, plugins, reports, rules } from '@/lib/api'
import { DATA_CHANGED_KEY } from '@/lib/data-changed'
import type { CustomWidget } from '@/types'

// The interceptor under test only looks at method + success, so a fake
// adapter that always resolves 200 is all the transport it needs.
const okAdapter = (config: InternalAxiosRequestConfig) =>
  Promise.resolve({ data: {}, status: 200, statusText: 'OK', headers: {}, config })

describe('api data-change signal (issue #763)', () => {
  beforeEach(() => {
    localStorage.clear()
    api.defaults.adapter = okAdapter
    vi.restoreAllMocks()
  })

  it('bumps the signal after a successful mutation', async () => {
    await api.post('/transactions', { description: 'x' })
    expect(localStorage.getItem(DATA_CHANGED_KEY)).toBeTruthy()
  })

  it('bumps with a new value on each mutation, so repeated changes both notify', async () => {
    vi.spyOn(Date, 'now').mockReturnValue(1000)
    await api.patch('/transactions/1', { description: 'a' })
    const first = localStorage.getItem(DATA_CHANGED_KEY)
    await api.delete('/transactions/1')
    const second = localStorage.getItem(DATA_CHANGED_KEY)
    expect(first).toBeTruthy()
    expect(second).not.toBe(first)
  })

  it('does not bump on reads', async () => {
    await api.get('/transactions')
    expect(localStorage.getItem(DATA_CHANGED_KEY)).toBeNull()
  })

  it('does not bump on a read-only POST such as the rule preview', async () => {
    await rules.preview({ conditions: [], actions: [] } as unknown as Parameters<typeof rules.preview>[0])
    expect(localStorage.getItem(DATA_CHANGED_KEY)).toBeNull()
  })

  it("sends a widget's action where its data came from, and tells other tabs nothing", async () => {
    localStorage.setItem('workspace_id', 'ws-now')
    const sent = vi.spyOn(api, 'post')
    const widget = { plugin_id: 'acme/price', workspace_id: 'ws-then', commit: 'c' } as CustomWidget
    await plugins.runAction(widget, 'check', { price: 1 })
    expect(sent.mock.lastCall!.slice(0, 2)).toEqual(['/plugins/acme/price/actions/check', { commit: 'c', args: { price: 1 } }])
    expect((await sent.mock.results[0].value).config.headers['X-Workspace-Id']).toBe('ws-then')
    expect(localStorage.getItem(DATA_CHANGED_KEY)).toBeNull()
  })

  it('sends an action that saves to its own route, and tells other tabs once it is saved', async () => {
    const sent = vi.spyOn(api, 'post')
    const widget = { plugin_id: 'acme/goal', workspace_id: 'ws-then', commit: 'c', saves: ['save'] } as CustomWidget
    await plugins.runAction(widget, 'save', { plan: 1 }, true)
    expect(sent.mock.lastCall![0]).toBe('/plugins/acme/goal/actions/save/save')
    expect((await sent.mock.results[0].value).config.headers['X-Workspace-Id']).toBe('ws-then')
    expect(localStorage.getItem(DATA_CHANGED_KEY)).toBeTruthy()
    // Its other actions only calculate.
    localStorage.removeItem(DATA_CHANGED_KEY)
    await plugins.runAction(widget, 'check', {})
    expect(sent.mock.lastCall![0]).toBe('/plugins/acme/goal/actions/check')
    expect(localStorage.getItem(DATA_CHANGED_KEY)).toBeNull()
  })

  it('still bumps on a real POST mutation that sits next to the preview', async () => {
    await rules.applyAll()
    expect(localStorage.getItem(DATA_CHANGED_KEY)).toBeTruthy()
  })

  it('does not bump when the mutation fails', async () => {
    api.defaults.adapter = (config: InternalAxiosRequestConfig) =>
      Promise.reject(
        Object.assign(new Error('boom'), { config, response: { status: 500 } }),
      )
    await expect(api.post('/transactions', {})).rejects.toThrow()
    expect(localStorage.getItem(DATA_CHANGED_KEY)).toBeNull()
  })
})

describe('api data-change signal on a rate-limited price refresh (issue #778)', () => {
  const reject429 = (detail: unknown) => {
    api.defaults.adapter = (config: InternalAxiosRequestConfig) =>
      Promise.reject(
        Object.assign(new Error('rate limited'), {
          config,
          response: { status: 429, data: { detail } },
        }),
      )
  }

  beforeEach(() => {
    localStorage.clear()
    vi.restoreAllMocks()
  })

  it('bumps when the provider stopped after some prices were committed', async () => {
    // The other tabs never see that partial write otherwise: the response
    // interceptor only signals on success.
    const detail = { message: 'slow down', refreshed: 2, skipped: 1, rate_limited: 1 }
    reject429(detail)
    // The caller still gets the real 429 and its counters: the page reads
    // `detail.refreshed` to refetch and to say how many prices came in.
    await expect(assets.refreshPrices('ws-1')).rejects.toMatchObject({
      response: { status: 429, data: { detail } },
    })
    expect(localStorage.getItem(DATA_CHANGED_KEY)).toBeTruthy()
  })

  it('leaves the signal alone when nothing was written before the 429', async () => {
    const detail = { message: 'slow down', refreshed: 0, skipped: 3, rate_limited: 1 }
    reject429(detail)
    await expect(assets.refreshPrices('ws-1')).rejects.toMatchObject({
      response: { status: 429, data: { detail } },
    })
    expect(localStorage.getItem(DATA_CHANGED_KEY)).toBeNull()
  })
})

describe('a notification preference that waited in line', () => {
  it('goes to the workspace it was chosen in, whatever another tab made current', async () => {
    const sent: unknown[] = []
    api.defaults.adapter = (config: InternalAxiosRequestConfig) => {
      sent.push(config.headers['X-Workspace-Id'])
      return okAdapter(config)
    }
    localStorage.setItem('workspace_id', 'ws-2')
    await notifications.list()
    const change = { kind: 'backup_failed', channel: 'in_app', enabled: false } as const
    await notifications.setPreference({ ...change, workspaceId: 'ws-1' })
    expect(sent).toEqual(['ws-2', 'ws-1'])
  })
})

describe('the income summary', () => {
  it('reads the workspace it is cached under, whatever another tab made current', async () => {
    let sent: InternalAxiosRequestConfig | undefined
    api.defaults.adapter = (config: InternalAxiosRequestConfig) => {
      sent = config
      return okAdapter(config)
    }
    localStorage.setItem('workspace_id', 'ws-2')
    await assets.incomeSummary({ startDate: '2026-01-01', assetGroupIds: ['w1'], workspaceId: 'ws-1' })
    expect(sent?.headers['X-Workspace-Id']).toBe('ws-1')
    expect(sent?.params).toEqual({ start_date: '2026-01-01', asset_group_ids: ['w1'] })
  })
})

describe('the cash flow scenario request', () => {
  const body = {
    months: 2, interval: 'monthly', baseline: false,
    from_date: '2026-04-05', to_date: '2026-04-15', amount: '1000.25',
  }
  let sent: InternalAxiosRequestConfig[]

  beforeEach(() => {
    localStorage.clear()
    sent = []
    api.defaults.adapter = (config: InternalAxiosRequestConfig) => {
      sent.push(config)
      return okAdapter(config)
    }
  })

  it('goes to the workspace the form was opened in, whatever another tab made current', async () => {
    localStorage.setItem('workspace_id', 'ws-2')
    await reports.cashFlowScenario(body, 'ws-1')
    expect(sent).toHaveLength(1)
    expect(sent[0].method).toBe('post')
    expect(sent[0].url).toBe('/reports/cash-flow/scenario')
    expect(sent[0].headers['X-Workspace-Id']).toBe('ws-1')
  })

  it('does not tell other tabs that data changed', async () => {
    // Two tabs with a comparison open would otherwise refetch each other forever.
    await reports.cashFlowScenario(body, 'ws-1')
    expect(localStorage.getItem(DATA_CHANGED_KEY)).toBeNull()
  })
})

describe('setDayValue', () => {
  it('asks the server to replace that day', async () => {
    let sent: InternalAxiosRequestConfig | undefined
    api.defaults.adapter = (config: InternalAxiosRequestConfig) => {
      sent = config
      return okAdapter(config)
    }

    await assets.setDayValue('asset-1', { amount: 25, date: '2026-01-05' })

    expect(sent?.url).toBe('/assets/asset-1/values')
    expect(sent?.params).toEqual({ replace_day: true })
    expect(JSON.parse(sent?.data as string)).toEqual({ amount: 25, date: '2026-01-05' })
  })
})
