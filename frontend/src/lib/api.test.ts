/** @vitest-environment jsdom */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { InternalAxiosRequestConfig } from 'axios'
import { api, assetGroups, assets, notifications, rules } from '@/lib/api'
import { DATA_CHANGED_KEY } from '@/lib/data-changed'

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

describe('asset money arrives as decimal strings and reaches the pages as numbers (#688)', () => {
  const answer = (data: unknown) => {
    api.defaults.adapter = (config: InternalAxiosRequestConfig) =>
      Promise.resolve({ data, status: 200, statusText: 'OK', headers: {}, config })
  }

  beforeEach(() => {
    localStorage.clear()
  })

  it('turns the amounts of a holding into numbers and keeps nulls', async () => {
    answer([{ id: 'a', current_value: '1000.000000', units: '2.50000000', sell_price: null, value_count: 1 }])
    const [asset] = await assets.list()
    expect(asset.current_value).toBe(1000)
    expect(asset.units).toBe(2.5)
    expect(asset.sell_price).toBeNull()
    expect(asset.value_count).toBe(1)
  })

  it('turns valuations, trades, wallets and the invested line into numbers', async () => {
    answer([{ id: 'v', amount: '400000.000000', date: '2026-01-01' }])
    expect((await assets.values('a'))[0].amount).toBe(400000)

    answer([{ id: 't', quantity: '10.00000000', price: '20.123456', fee: '0.00' }])
    const [tx] = await assets.transactions('a')
    expect([tx.quantity, tx.price, tx.fee]).toEqual([10, 20.123456, 0])

    answer([{ id: 'g', current_value: '177.00', current_value_primary: '88.50' }])
    const [group] = await assetGroups.list()
    expect([group.current_value, group.current_value_primary]).toEqual([177, 88.5])

    answer([{ date: '2026-01-01', amount: '1300.00' }])
    expect((await assets.portfolioInvested())[0].amount).toBe(1300)
  })
})
