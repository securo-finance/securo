import { startTransition, useState } from 'react'
import { onlineManager, useQuery } from '@tanstack/react-query'
import { act, fireEvent, screen, waitFor } from '@testing-library/react'
import { AxiosError } from 'axios'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { CustomBlock } from '@/components/reports/CustomBlock'
import { ReportView } from '@/components/reports/ReportView'
import { pluginItemId } from '@/lib/library'
import { createTestQueryClient, renderWithProviders, t } from '@/test/utils'
import type { CustomWidget } from '@/types'

const page = vi.hoisted(() => ({ privacy: false, settled: true, failed: false, agents: true, locale: 'en-US' }))
vi.mock('@/hooks/use-display-locale', () => ({
  useDateLocale: () => 'en-GB', useDisplayLocale: () => page.locale, useDisplayLocaleSettled: () => page.settled, useDisplayLocaleFailed: () => page.failed,
}))
vi.mock('@/hooks/use-privacy-mode', () => ({ usePrivacyMode: () => ({ privacyMode: page.privacy, mask: (v: string) => v }) }))
vi.mock('@/hooks/use-feature-flags', () => ({ useFeatureFlags: () => ({ agentsEnabled: page.agents }) }))
vi.mock('@/contexts/workspace-context', () => ({ useWorkspace: () => ({ canWrite: true }) }))
const api = vi.hoisted(() => ({ plugins: { script: vi.fn(), runAction: vi.fn() } }))
vi.mock('@/lib/api', () => api)

const WIDGET: CustomWidget = {
  plugin_id: 'your-name/savings-time', workspace_id: 'ws-1', commit: 'a'.repeat(40), script: 'f'.repeat(64),
  libraries: ['securo-ui@1'], height: 300, data: { goal: 30 },
}

/** An error as axios gives it: with a response, or none for a connection that broke. */
const refusalOf = (status: number, detail?: unknown) => Object.assign(new AxiosError('x'), { response: status ? { status, data: { detail } } : undefined })

/** The frame, as the page sees it: what it was sent, and what it says back. */
let sent: Record<string, unknown>[]
const frame = { postMessage: (m: Record<string, unknown>) => { sent.push(m) } }
const say = (data: object, source: unknown = frame) => act(async () => { window.dispatchEvent(Object.assign(new Event('message'), { data, source })) })
const iframe = () => document.querySelector('iframe')
const block = (widget: CustomWidget) => <CustomBlock widget={widget} currency="USD" fallback={<p>plain table</p>} label="Savings" />

async function show(widget = WIDGET) {
  const shown = renderWithProviders(block(widget))
  await waitFor(() => expect(iframe()).not.toBeNull())
  await say({ type: 'ready' })
  await say({ type: 'drawn' })
  return { ...shown, again: (next: CustomWidget) => shown.rerender(block(next)) }
}

beforeEach(() => {
  sent = []
  Object.assign(page, { privacy: false, settled: true, failed: false, agents: true, locale: 'en-US' })
  api.plugins.script.mockReset().mockResolvedValue('the script')
  api.plugins.runAction.mockReset()
  vi.stubGlobal('fetch', vi.fn(async (url: string) => new Response(`text of ${url}`)))
  vi.spyOn(HTMLIFrameElement.prototype, 'contentWindow', 'get').mockReturnValue([frame] as unknown as Window)
})
afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals() })

describe('CustomBlock', () => {
  it('starts the script with its data and what it needs to know about the reader, and nothing else', async () => {
    await show()
    const start = sent.find((m) => m.type === 'start') as { data: unknown; script: string; libraries: string[]; context: { reader: object } }
    expect(start).toMatchObject({ data: { goal: 30 }, script: 'the script' })
    expect(start.libraries).toHaveLength(1)
    expect(start.context.reader).toEqual({ lang: 'en', dir: 'ltr', locale: 'en-US', dateLocale: 'en-GB', guessed: false, currency: 'USD', dark: false, colors: {}, canSave: false })
    expect(api.plugins.script).toHaveBeenCalledExactlyOnceWith(WIDGET.script, expect.any(AbortSignal))
    expect(iframe()).toHaveAttribute('sandbox', 'allow-scripts')
    expect(iframe()).toHaveAttribute('title', 'Savings')
    expect(screen.queryByText('plain table')).not.toBeInTheDocument()
  })

  it('keeps the number format it opened with, or a typed 1,000 could turn into 1', async () => {
    const { again } = await show()
    page.locale = 'de-DE'
    again({ ...WIDGET, data: { goal: 40 } })
    await act(async () => {})
    const readers = sent.flatMap((m) => (m.context ? [(m.context as { reader: { locale: string } }).reader.locale] : []))
    expect(new Set(readers)).toEqual(new Set(['en-US']))
  })

  it('waits for the number format', async () => {
    page.settled = false
    renderWithProviders(block(WIDGET))
    await act(async () => {})
    expect(api.plugins.script).not.toHaveBeenCalled()
  })

  it('holds the place until it is drawn, then follows its height within bounds', async () => {
    await show()
    const box = iframe()!.parentElement!
    expect(box.style.height).toBe('300px')
    vi.useFakeTimers()
    const rest = () => act(async () => { vi.advanceTimersByTime(500) })
    await say({ type: 'height', height: 612 })
    expect(box.style.height).toBe('612px')
    // Lower only once it rests, so that a widget can't jump about.
    for (const height of [30, 500, 3]) await say({ type: 'height', height })
    expect(box.style.height).toBe('612px')
    await rest()
    expect(box.style.height).toBe('24px')
    await say({ type: 'height', height: 1e9 })
    await say({ type: 'height', height: 'x' })
    await rest()
    expect(box.style.height).toBe('12000px')
    vi.useRealTimers()
  })

  it('hears a frame that speaks up at once, as WebKit starts one it has seen before', async () => {
    // As the reports page opens one: in a transition, and with everything loaded already.
    function Page() {
      const [open, setOpen] = useState(true)
      return <><button type="button" onClick={() => startTransition(() => setOpen(!open))}>Switch</button>{open && block(WIDGET)}</>
    }
    const queryClient = createTestQueryClient()
    queryClient.setDefaultOptions({ queries: { gcTime: Infinity } })
    renderWithProviders(<Page />, { queryClient })
    await waitFor(() => expect(iframe()).not.toBeNull())
    fireEvent.click(screen.getByRole('button', { name: 'Switch' }))
    expect(iframe()).toBeNull()
    // `act` would leave no time between the frame and what React does after it.
    vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', false)
    // Longer than React works without a break.
    const create = document.createElement.bind(document)
    vi.spyOn(document, 'createElement').mockImplementation((tag: string, options?: ElementCreationOptions) => {
      if (tag === 'iframe') for (const until = performance.now() + 30; performance.now() < until;);
      return create(tag, options)
    })
    // The first thing that happens once the frame is on the page.
    const placed = new MutationObserver(() => {
      if (!iframe()) return
      placed.disconnect()
      window.dispatchEvent(Object.assign(new Event('message'), { data: { type: 'ready' }, source: frame }))
    })
    placed.observe(document.body, { childList: true, subtree: true })
    screen.getByRole('button', { name: 'Switch' }).click()
    await waitFor(() => expect(sent.map((m) => m.type)).toEqual(['start']))
  })

  it('gives the plain block when the frame never says a word, but lets it take its time to load', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
    renderWithProviders(block(WIDGET))
    await waitFor(() => expect(iframe()).not.toBeNull())
    const seconds = (n: number) => act(async () => { vi.advanceTimersByTime(n * 1000) })
    await seconds(25)
    expect(screen.queryByText('plain table')).not.toBeInTheDocument()
    await seconds(10)
    vi.useRealTimers()
    expect(screen.getByText('plain table')).toBeInTheDocument()
    expect(screen.getByText(t('customWidget.hung'))).toBeInTheDocument()
  })

  it('notices when the frame itself has stopped, but not in a hidden tab', async () => {
    vi.useFakeTimers({ toFake: ['setInterval', 'clearInterval'] })
    await show()
    const seconds = (n: number) => act(async () => { vi.advanceTimersByTime(n * 1000) })
    for (let i = 0; i < 20; i++) { await seconds(1); await say({ type: 'alive' }) }
    const hidden = vi.spyOn(document, 'hidden', 'get').mockReturnValue(true)
    await seconds(60)
    expect(screen.queryByText('plain table')).not.toBeInTheDocument()
    hidden.mockReturnValue(false)
    await seconds(10)
    vi.useRealTimers()
    expect(screen.getByText(t('customWidget.hung'))).toBeInTheDocument()
  })

  it('listens to its own frame only', async () => {
    await show()
    await say({ type: 'failed', kind: 'broken' }, { postMessage: () => {} })
    await say({ type: 'failed', kind: 'broken' }, null)
    expect(screen.queryByText('plain table')).not.toBeInTheDocument()
  })

  it('gives the plain block in privacy mode without loading anything, and the widget when asked', async () => {
    page.privacy = true
    renderWithProviders(block(WIDGET))
    expect(screen.getByText('plain table')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: t('customWidget.asWidget') })).not.toBeInTheDocument()
    expect(api.plugins.script).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: t('customWidget.showAnyway') }))
    await waitFor(() => expect(iframe()).not.toBeNull())
    expect(screen.queryByText('plain table')).not.toBeInTheDocument()
  })

  it("takes \"Show anyway\" for the widget it was said of, not for another one in its place", async () => {
    page.privacy = true
    const { rerender } = renderWithProviders(block(WIDGET))
    fireEvent.click(screen.getByRole('button', { name: t('customWidget.showAnyway') }))
    await waitFor(() => expect(iframe()).not.toBeNull())
    rerender(block({ ...WIDGET, data: { goal: 40 } }))
    expect(screen.queryByText('plain table')).not.toBeInTheDocument()
    api.plugins.script.mockClear()
    rerender(block({ ...WIDGET, script: 'e'.repeat(64), data: { goal: 60 } }))
    await act(async () => {})
    expect(screen.getByText('plain table')).toBeInTheDocument()
    expect(iframe()).toBeNull()
    expect(api.plugins.script).not.toHaveBeenCalled()
  })

  it.each(['broken', 'hung'] as const)('gives the plain block when the script is %s, and tries again with fresh data when asked', async (kind) => {
    vi.spyOn(console, 'error').mockImplementation(() => {})
    const { queryClient } = await show()
    const [mine, namesake] = ['savings-time', 'savings-time-plus'].map((name) => ['reports', 'plugin', `plugin:your-name/${name}:x`, null])
    queryClient.setDefaultOptions({ queries: { gcTime: Infinity } })
    for (const key of [mine, namesake]) queryClient.setQueryData(key, {})
    await say({ type: 'failed', kind })
    expect(screen.getByText('plain table')).toBeInTheDocument()
    expect(screen.getByText(t(`customWidget.${kind}`))).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: t('common.retry') }))
    await waitFor(() => expect(iframe()).not.toBeNull())
    expect(screen.queryByText('plain table')).not.toBeInTheDocument()
    expect([mine, namesake].map((key) => queryClient.getQueryState(key)?.isInvalidated)).toEqual([true, false])
  })

  it('gives the plain block when its script is gone', async () => {
    api.plugins.script.mockRejectedValue(new Error('404'))
    renderWithProviders(block(WIDGET))
    expect(await screen.findByText(t('customWidget.broken'))).toBeInTheDocument()
    expect(screen.getByText('plain table')).toBeInTheDocument()
  })

  it.each(['the script', 'the frame', 'the library'])('gives the plain block when a download of %s never ends, and loads it afresh on Retry', async (which) => {
    // The clock for downloads, which ends them all once it is up.
    const clocks: AbortController[] = []
    vi.spyOn(AbortSignal, 'timeout').mockImplementation(() => {
      clocks.push(new AbortController())
      return clocks.at(-1)!.signal
    })
    const never = (signal?: AbortSignal | null) => new Promise<never>((_, reject) => { signal?.addEventListener('abort', () => reject(signal.reason)) })
    if (which === 'the script') api.plugins.script.mockImplementationOnce((_, signal) => never(signal))
    if (which === 'the library') vi.mocked(fetch).mockResolvedValueOnce(new Response('the frame'))
    if (which !== 'the script') vi.mocked(fetch).mockImplementationOnce((_, init) => never(init?.signal))
    // The app tries most things twice, which would take twice as long.
    const queryClient = createTestQueryClient()
    queryClient.setDefaultOptions({ queries: { retry: 1 } })
    renderWithProviders(block(WIDGET), { queryClient })
    await waitFor(() => expect(api.plugins.script).toHaveBeenCalled())
    expect(AbortSignal.timeout).toHaveBeenCalledExactlyOnceWith(30_000)
    expect(screen.queryByText('plain table')).not.toBeInTheDocument()
    await act(async () => { clocks[0].abort(new DOMException('too late', 'TimeoutError')) })
    expect(await screen.findByText(t('customWidget.broken'))).toBeInTheDocument()
    expect(screen.getByText('plain table')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: t('common.retry') }))
    await waitFor(() => expect(iframe()).not.toBeNull())
  })

  it('gives the plain block, and loads nothing, when a script needs a library this Securo has not', async () => {
    renderWithProviders(block({ ...WIDGET, libraries: ['securo-ui@2'] }))
    expect(await screen.findByText('plain table')).toBeInTheDocument()
    expect(api.plugins.script).not.toHaveBeenCalled()
  })

  it('keeps the widget, and what was typed in it, behind "View as data"', async () => {
    await show()
    const open = iframe()
    fireEvent.click(screen.getByRole('button', { name: t('customWidget.asData') }))
    expect(screen.getByText('plain table')).toBeInTheDocument()
    sent = []
    fireEvent.click(screen.getByRole('button', { name: t('customWidget.asWidget') }))
    expect(iframe()).toBe(open)
    // Nothing in it had a size meanwhile.
    expect(sent.map((m) => m.type)).toEqual(['seen'])
  })

  it('sends new data to the open widget, and waits with a new release until it is asked for', async () => {
    const { again } = await show()
    const old = iframe()
    again({ ...WIDGET, data: { goal: 40 } })
    expect(sent.at(-1)).toEqual({ type: 'data', data: { goal: 40 } })
    again({ ...WIDGET, commit: 'b'.repeat(40), data: { goal: 50 } })
    expect(sent.at(-1)).toEqual({ type: 'data', data: { goal: 40 } })
    expect(iframe()).toBe(old)
    fireEvent.click(screen.getByRole('button', { name: t('customWidget.reload') }))
    await waitFor(() => expect(iframe()).not.toBe(old))
    await say({ type: 'ready' })
    expect(sent.at(-1)).toMatchObject({ type: 'start', data: { goal: 50 } })
    expect(screen.queryByText(t('customWidget.updated'))).not.toBeInTheDocument()
  })

  it('takes a new release at once when nothing was typed yet', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => {})
    const { again } = await show()
    await say({ type: 'failed', kind: 'broken' })
    again({ ...WIDGET, commit: 'b'.repeat(40) })
    await waitFor(() => expect(iframe()).not.toBeNull())
    expect(screen.queryByText('plain table')).not.toBeInTheDocument()
  })

  it("never hands one script another one's data, when a view has fewer blocks for another month", async () => {
    const { again } = await show()
    const old = iframe()
    again({ ...WIDGET, script: 'e'.repeat(64), data: { goal: 60 } })
    expect(sent.filter((m) => m.type === 'data')).toEqual([{ type: 'data', data: { goal: 30 } }])
    await waitFor(() => expect(iframe()).not.toBe(old))
  })

  it.each([['workspace', { workspace_id: 'ws-2' }], ['plugin', { plugin_id: 'your-name/other' }]])("never leaves another %s's data on the screen, whatever its release", async (_, other) => {
    const { again } = await show()
    const old = iframe()
    again({ ...WIDGET, ...other, commit: 'b'.repeat(40), data: { goal: 70 } })
    await waitFor(() => expect(iframe()).not.toBe(old))
    await say({ type: 'ready' })
    expect(sent.at(-1)).toMatchObject({ type: 'start', data: { goal: 70 } })
  })

  it('shows another widget in its place as a widget, though this one was shown as data', async () => {
    const { again } = await show()
    fireEvent.click(screen.getByRole('button', { name: t('customWidget.asData') }))
    expect(screen.getByText('plain table')).toBeInTheDocument()
    again({ ...WIDGET, plugin_id: 'your-name/other', commit: 'b'.repeat(40) })
    await waitFor(() => expect(screen.queryByText('plain table')).not.toBeInTheDocument())
  })

  it('starts again after its card was moved, which reloads the frame', async () => {
    await show()
    await say({ type: 'ready' })
    expect(sent.filter((m) => m.type === 'start')).toHaveLength(2)
  })

  describe('actions', () => {
    const ask = (id: number, more: object = {}) => say({ type: 'run', id, action: 'split', args: JSON.stringify({ n: id }), asked: true, ...more })
    const answers = () => sent.filter((m) => m.type === 'answer').map(({ id, result, error }) => (error === undefined ? [id, result] : [id, 'error', error]))
    const refusal = (status: number, detail?: unknown) => Object.assign(new AxiosError('x'), { response: detail === undefined && !status ? undefined : { status, data: { detail } } })
    /** Calls that stay open until they are answered by hand. */
    function byHand() {
      const open: ((result: unknown) => void)[] = []
      api.plugins.runAction.mockImplementation(() => new Promise((resolve) => { open.push(resolve) }))
      return { open, answer: (at: number, result: unknown) => act(async () => { open[at](result) }) }
    }

    it("runs one where the widget's data came from, and hands back the answer", async () => {
      api.plugins.runAction.mockResolvedValue({ left: 3 })
      await show()
      await ask(1)
      expect(api.plugins.runAction).toHaveBeenCalledExactlyOnceWith(WIDGET, 'split', { n: 1 }, false)
      expect(answers()).toEqual([[1, { left: 3 }]])
    })

    it('runs none that nobody asked for, none that is too long, and none whose name could be another address', async () => {
      vi.spyOn(console, 'warn').mockImplementation(() => {})
      await show()
      await ask(1, { asked: false })
      await ask(2, { args: undefined })
      await ask(3, { action: '..' })
      await ask(4, { action: 'x/../../apply' })
      const failed = t('customWidget.action.failed')
      expect(answers()).toEqual([[1, 'error', t('customWidget.action.unasked')], [2, 'error', failed], [3, 'error', failed], [4, 'error', failed]])
      expect(api.plugins.runAction).not.toHaveBeenCalled()
    })

    it("keeps the person's place in the line from what nobody asked for", async () => {
      const { open, answer } = byHand()
      await show()
      await ask(1)
      await ask(2)
      for (let id = 3; id <= 9; id++) await ask(id, { asked: false })
      expect(answers()).toHaveLength(7)
      await answer(0, 'a')
      await answer(1, 'b')
      expect(answers().slice(7)).toEqual([[1, 'a'], [2, 'b']])
      expect(open).toHaveLength(2)
    })

    it('runs them one by one, and lets the oldest go when too many wait', async () => {
      const { open, answer } = byHand()
      await show()
      for (let id = 1; id <= 7; id++) await ask(id)
      expect(open).toHaveLength(1)
      expect(answers()).toEqual([[2, 'error', t('customWidget.action.busy')]])
      await answer(0, 'a')
      await answer(1, 'b')
      expect(answers().slice(1)).toEqual([[1, 'a'], [3, 'b']])
      expect(api.plugins.runAction.mock.calls.map(([, , { n }]) => n)).toEqual([1, 3, 4])
    })

    it.each([
      ['refused', 422, { code: 'plugin_action_refused', message: 'Only up to 100%.' }, 'Only up to 100%.'],
      ['failed', 422, { code: 'plugin_action_failed', message: 'for the author' }, 'customWidget.action.failed'],
      ['slow', 503, { code: 'plugin_action_slow', message: 'for the author' }, 'customWidget.action.slow'],
      ['busy', 429, { code: 'plugin_action_busy', message: 'for the author' }, 'customWidget.action.busy'],
      ['unavailable', 503, { code: 'plugin_action_unavailable', message: 'for the author' }, 'customWidget.action.unavailable'],
      ['an answer of another kind', 404, 'Workspace not found', 'customWidget.action.failed'],
      ["a proxy's own page", 502, undefined, 'customWidget.action.unavailable'],
      ['a broken connection', 0, undefined, 'customWidget.action.unavailable'],
    ])('says in plain words what went wrong: %s', async (_, status, detail, said) => {
      const warned = vi.spyOn(console, 'warn').mockImplementation(() => {})
      api.plugins.runAction.mockRejectedValue(refusal(status, detail))
      await show()
      await ask(1)
      expect(answers()).toEqual([[1, 'error', said.startsWith('customWidget') ? t(said) : said]])
      expect(warned).toHaveBeenCalledTimes(said.startsWith('customWidget') ? 1 : 0)
      // The widget stays, and with it what was typed.
      expect(iframe()).not.toBeNull()
      expect(screen.queryByText('plain table')).not.toBeInTheDocument()
    })

    it.each(['updated', 'gone'])('reads the view again when the plugin is %s, so that the page says so', async (problem) => {
      vi.spyOn(console, 'warn').mockImplementation(() => {})
      api.plugins.runAction.mockRejectedValue(refusal(409, { code: `plugin_action_${problem}`, message: 'x' }))
      const queryClient = createTestQueryClient()
      const again = vi.spyOn(queryClient, 'invalidateQueries')
      renderWithProviders(block(WIDGET), { queryClient })
      await waitFor(() => expect(iframe()).not.toBeNull())
      await say({ type: 'ready' })
      await ask(1)
      expect(answers()).toEqual([[1, 'error', t(`customWidget.action.${problem}`)]])
      expect(again).toHaveBeenCalledWith({ queryKey: ['plugins', 'installed'] })
      const [{ predicate }] = again.mock.calls.find(([filters]) => filters?.predicate)! as [{ predicate: (query: object) => boolean }]
      expect([WIDGET.plugin_id, 'other/one'].map((id) => predicate({ queryKey: ['dashboard', 'plugin', pluginItemId(id, 'key')] }))).toEqual([true, false])
    })

    describe('that save', () => {
      const SAVING: CustomWidget = { ...WIDGET, saves: ['save'], can_save: true }
      let version: number
      let down: boolean
      /** A card whose view is read again each time its plugin's views are: as on the dashboard. */
      function Card() {
        const { data } = useQuery({
          queryKey: ['dashboard', 'plugin', pluginItemId(SAVING.plugin_id, 'key')],
          queryFn: async () => {
            if (down) throw new Error('the server is down')
            return { ...SAVING, data: { goal: 30, version: version++ } }
          },
        })
        return data ? block(data) : null
      }
      async function open() {
        version = 1
        down = false
        renderWithProviders(<Card />)
        await waitFor(() => expect(iframe()).not.toBeNull())
        await say({ type: 'ready' })
        await say({ type: 'drawn' })
      }
      const save = () => say({ type: 'run', id: 1, action: 'save', args: '{"plan":1}', asked: true })
      /** What the frame got from the answer on, and the message before it. */
      async function answered() {
        await waitFor(() => expect(sent.some((m) => m.type === 'answer')).toBe(true))
        const at = sent.findIndex((m) => m.type === 'answer')
        return [sent[at - 1], sent[at]]
      }

      it('tells the widget whether its reader may save', async () => {
        await open()
        const start = sent.find((m) => m.type === 'start') as { context: { reader: { canSave: boolean } } }
        expect(start.context.reader.canSave).toBe(true)
      })

      it('reads the views again, and hands the widget its new data before the answer', async () => {
        api.plugins.runAction.mockResolvedValue({ saved: true })
        await open()
        await save()
        expect(api.plugins.runAction).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ saves: ['save'] }), 'save', { plan: 1 }, true)
        expect(await answered()).toEqual([{ type: 'data', data: { goal: 30, version: 2 } }, { type: 'answer', id: 1, result: { saved: true } }])
      })

      it.each([
        ['someone saved meanwhile', refusalOf(409, { code: 'plugin_action_conflict', message: 'x' }), 'customWidget.action.conflict'],
        ['the reader may no longer save', refusalOf(403, { code: 'plugin_action_forbidden', message: 'x' }), 'customWidget.action.forbidden'],
        ["the save route's own gate refused it", refusalOf(403, 'Read-only role'), 'customWidget.action.forbidden'],
        ['no answer came', refusalOf(0), 'customWidget.action.unknown'],
        ["a proxy's own page", refusalOf(502), 'customWidget.action.unknown'],
      ])('hands the widget what is kept, and says so, when %s', async (_, error, said) => {
        vi.spyOn(console, 'warn').mockImplementation(() => {})
        api.plugins.runAction.mockRejectedValue(error)
        await open()
        await save()
        expect(await answered()).toEqual([{ type: 'data', data: { goal: 30, version: 2 } }, { type: 'answer', id: 1, error: t(said) }])
      })

      it.each(['a read fails', 'the browser is offline'])("answers without new data when %s", async (why) => {
        api.plugins.runAction.mockResolvedValue({ saved: true })
        await open()
        if (why === 'a read fails') down = true
        else onlineManager.setOnline(false)
        try {
          await save()
          const [before, answer] = await answered()
          expect(answer).toEqual({ type: 'answer', id: 1, result: { saved: true } })
          expect(before).not.toMatchObject({ type: 'data' })
        } finally {
          onlineManager.setOnline(true)
        }
      })

      it('says in plain words when the plugin keeps too much, and reads nothing again', async () => {
        vi.spyOn(console, 'warn').mockImplementation(() => {})
        api.plugins.runAction.mockRejectedValue(refusalOf(422, { code: 'plugin_action_full', message: 'x' }))
        await open()
        await save()
        const [before, answer] = await answered()
        expect(answer).toEqual({ type: 'answer', id: 1, error: t('customWidget.action.full') })
        expect(before).not.toMatchObject({ type: 'data' })
      })
    })

    it('keeps an open widget to its own release', async () => {
      api.plugins.runAction.mockResolvedValue(null)
      const { again } = await show()
      again({ ...WIDGET, commit: 'b'.repeat(40) })
      await ask(1)
      expect(api.plugins.runAction.mock.lastCall![0]).toMatchObject({ commit: WIDGET.commit })
    })

    it.each(['the widget starts again', 'another widget takes its place', 'the widget is gone'])('tells nobody the answer when %s meanwhile', async (what) => {
      const { open, answer } = byHand()
      const { again, unmount } = await show()
      await ask(1)
      await ask(2)
      if (what === 'the widget starts again') await say({ type: 'ready' })
      else if (what === 'the widget is gone') unmount()
      else {
        again({ ...WIDGET, workspace_id: 'ws-2' })
        await waitFor(() => expect(iframe()).not.toBeNull())
        await say({ type: 'ready' })
      }
      await answer(0, 'late')
      expect(answers()).toEqual([])
      // Nor is the one that waited sent any more.
      expect(open).toHaveLength(1)
      if (what === 'the widget is gone') return
      await ask(1)
      await answer(1, 'new')
      expect(answers()).toEqual([[1, 'new']])
      expect(api.plugins.runAction.mock.lastCall![0].workspace_id).toBe(what === 'the widget starts again' ? 'ws-1' : 'ws-2')
    })
  })

  it('closes a panel of the page when someone presses in the widget', async () => {
    await show()
    const pressed = vi.fn()
    document.addEventListener('pointerdown', pressed)
    await say({ type: 'pressed' })
    document.removeEventListener('pointerdown', pressed)
    expect(pressed).toHaveBeenCalledOnce()
    // After one with the left button Radix would wait for a click, which stays in the frame.
    expect(pressed.mock.calls[0][0].button).not.toBe(0)
  })

  it.each([['with the chat', true, ['k', 'j']], ['without the chat', false, ['k']]])("hears Securo's shortcuts in the widget %s, and no other key", async (_, agents, shortcuts) => {
    page.agents = agents
    await show()
    const keys: string[] = []
    const listen = (e: KeyboardEvent) => { if (e.ctrlKey) keys.push(e.key) }
    document.addEventListener('keydown', listen)
    for (const key of ['k', 'j', 'a', 'Enter', 'kj', '']) await say({ type: 'shortcut', key, ctrlKey: true, metaKey: false })
    document.removeEventListener('keydown', listen)
    expect(keys).toEqual(shortcuts)
  })

  describe('where the reader is', () => {
    const bar = Object.assign(document.createElement('header'), { style: 'position: sticky' })
    bar.dataset.topBar = ''
    /** The bar covers 56 px of a window of 768, and the frame, 2,000 px tall, starts at `top`. */
    const at = (top: number) => vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
      return (this === bar ? { top: 0, bottom: 56, height: 56 } : { top, bottom: top + 2000, height: 2000 }) as DOMRect
    })
    const scrolled = vi.fn()
    beforeEach(() => { document.body.append(bar); vi.spyOn(window, 'scrollBy').mockImplementation(scrolled.mockReset()) })
    afterEach(() => bar.remove())

    it.each([
      ['begins below the bar', 100, { top: 0, bottom: 668 }],
      ['begins just under the bar', 2, { top: 54, bottom: 766 }],
      ['began further up', -500, { top: 556, bottom: 1268 }],
      ['is below the screen', 900, { top: 0, bottom: 0 }],
    ])('says which part of the frame shows when it %s', async (_, top, shows) => {
      await show()
      at(top)
      await say({ type: 'where' })
      expect(sent.at(-1)).toEqual({ type: 'seen', ...shows, most: 712 })
    })

    it.each([
      ['a list below the screen comes up', 700, 10, 300, 232],
      ['as far as the bar and no further', 700, 10, 900, 654],
      ['what is above comes down', -500, 100, 300, -456],
      ['what shows already stays', 100, 10, 300, 0],
    ])('scrolls as little as it takes: %s', async (_, top, from, to, by) => {
      await show()
      at(top)
      await say({ type: 'show', top: from, bottom: to })
      expect(scrolled).toHaveBeenCalledExactlyOnceWith({ top: by, behavior: 'instant' })
    })
  })
})

describe('ReportView with a custom block', () => {
  it.each([['House', 'Plain Salary', 1], ['Salary', undefined, 0]])('knows a widget by its title when another month lacks the one before it: "Show anyway" said of %s', (said, plain, buttons) => {
    page.privacy = true
    const titles = ['House', 'Salary']
    const view = (shown: string[]) => (
      <ReportView currency="USD" view={{ blocks: shown.map((title) => ({ type: 'text', text: `Plain ${title}`, title, custom: WIDGET })) }} />
    )
    const { rerender } = renderWithProviders(view(titles))
    fireEvent.click(screen.getAllByRole('button', { name: t('customWidget.showAnyway') })[titles.indexOf(said)])
    expect(screen.queryByText(`Plain ${said}`)).not.toBeInTheDocument()
    rerender(view(['Salary']))
    expect(screen.queryByText('Plain Salary')?.textContent).toBe(plain)
    expect(screen.queryAllByRole('button', { name: t('customWidget.showAnyway') })).toHaveLength(buttons)
  })

  it('gives the plain block one card and the whole row, also when it is a figure', () => {
    page.privacy = true
    const { container } = renderWithProviders(
      <ReportView currency="USD" name="Savings" view={{ blocks: [{ type: 'kpi', label: 'Goal', value: 5, custom: WIDGET }] }} />,
    )
    expect(screen.getByText('Goal')).toBeInTheDocument()
    expect(container.querySelector('.grid > div')).toHaveClass('col-span-12')
    expect(container.querySelector('.grid > div')!.className).not.toContain('col-span-3')
    expect(container.querySelectorAll('.bg-card')).toHaveLength(1)
  })
})
