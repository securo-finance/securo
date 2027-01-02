import { useCallback, useEffect, useEffectEvent, useLayoutEffect, useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { EyeOff, RefreshCw, Table2, TriangleAlert, WandSparkles } from 'lucide-react'

import { Button } from '@/components/ui/button'
import { Skeleton } from '@/components/ui/skeleton'
import { useWorkspace } from '@/contexts/workspace-context'
import { useAmountNotation } from '@/hooks/use-amount-reader'
import { useDateLocale, useDisplayLocaleSettled } from '@/hooks/use-display-locale'
import { useFeatureFlags } from '@/hooks/use-feature-flags'
import { usePrivacyMode } from '@/hooks/use-privacy-mode'
import { plugins } from '@/lib/api'
import { invalidatePluginViews } from '@/lib/invalidate-queries'
import { cn } from '@/lib/utils'
import type { CustomWidget } from '@/types'
// Built by widget-kit/build.mjs.
import frameUrl from '@/widget-kit/frame.txt?url'
import uiUrl from '@/widget-kit/securo-ui-1.txt?url'
import { COLORS } from '../../../widget-kit/contract'
import { actionLine, problemText, runWidgetAction } from './widget-actions'

const LIBRARIES: Record<string, string> = { 'securo-ui@1': uiUrl }
/** About fifteen screens. Taller than this, a widget scrolls inside. */
const MAX_HEIGHT = 12000
/** Seconds without a word from the frame before it counts as hung. The frame itself stops a script after five. */
const PATIENCE = 8
/** Seconds its code may take to arrive, and then the frame to say its first word. */
const LOADING = 30

type Failure = 'broken' | 'hung'

async function text(url: string, signal: AbortSignal): Promise<string> {
  const answer = await fetch(url, { signal })
  if (!answer.ok) throw new Error(`${url} answered ${answer.status}`)
  return answer.text()
}

/** The frame Securo's drawing code runs in: the first one inside the outer frame. Asking a frame that is still loading for it throws. */
function drawing(outer: HTMLIFrameElement | null): Window | null {
  try {
    return outer?.contentWindow?.[0] ?? null
  } catch {
    return null
  }
}

/** The colors of the page around the widget. */
function theme() {
  const style = getComputedStyle(document.documentElement)
  const read = (name: string) => style.getPropertyValue(`--${name}`).trim()
  const colors = COLORS.map((name) => [name, read(name)]).filter(([, value]) => value)
  // An empty one too: it takes back what the theme before had set.
  const tokens = [...COLORS, 'popover', 'popover-foreground', 'radius', 'app-font'].map((name) => [`--${name}`, read(name)])
  return { dark: document.documentElement.classList.contains('dark'), colors: Object.fromEntries(colors), tokens: Object.fromEntries(tokens) }
}

/** How far down Securo's own bar covers the window. */
function covered() {
  const bars = [...document.querySelectorAll('[data-top-bar]')].filter((bar) => getComputedStyle(bar).position === 'sticky')
  return Math.max(0, ...bars.map((bar) => bar.getBoundingClientRect().bottom))
}

/** Which part of the frame is on the screen, in the frame's own pixels, and how much of it could be. */
function part(frame: Element) {
  const { top, height } = frame.getBoundingClientRect(), bar = covered()
  const inside = (y: number) => Math.min(height, Math.max(0, y - top))
  return { type: 'seen', top: inside(bar), bottom: inside(window.innerHeight), most: Math.min(height, window.innerHeight - bar) }
}

/** Scrolls the page as little as it takes until a part of the frame shows, or at least its top. */
function bringUp(frame: Element, top: number, bottom: number) {
  const at = frame.getBoundingClientRect().top
  const above = at + top - covered(), below = at + bottom - window.innerHeight
  window.scrollBy({ top: below > 0 ? Math.min(below, above) : Math.min(above, 0), behavior: 'instant' })
}

function Notice({ icon, warns, button, onClick, children }: { icon: React.ReactNode; warns?: boolean; button: string; onClick: () => void; children: React.ReactNode }) {
  return (
    <div role="status" className={cn('mb-3 flex flex-wrap items-center gap-2 rounded-lg border px-3 py-2 text-sm', warns ? 'border-amber-500/40 bg-amber-500/10 [&_svg]:text-amber-700 dark:[&_svg]:text-amber-400' : 'border-border bg-muted/40 text-muted-foreground')}>
      {/* Where the sentence would get too narrow to read, the button goes below it. */}
      <div className="flex min-w-[min(100%,15rem)] flex-1 items-center gap-2 [&_svg]:size-4 [&_svg]:shrink-0">{icon}<span className="min-w-0">{children}</span></div>
      <Button size="sm" variant="outline" className="min-h-11 text-foreground sm:min-h-0" onClick={onClick}>{button}</Button>
    </div>
  )
}

/**
 * A block a plugin's own script draws (ADR 0114). The script runs in a worker
 * inside two sandboxed frames, and only sends lists of components, and what it
 * wants the plugin's code on the server to work out (ADR 0116). The plain
 * block from the same view (`fallback`) takes its place in privacy mode, when
 * the script fails or hangs, and for whoever prefers it.
 */
export function CustomBlock({ widget, currency, fallback, label }: { widget: CustomWidget; currency: string; fallback: React.ReactNode; label: string }) {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const { privacyMode } = usePrivacyMode()
  // The widget keeps the number format it opens with, so not before that is known.
  const settled = useDisplayLocaleSettled()
  const [asData, setAsData] = useState(false)
  const [anyway, setAnyway] = useState(false)
  // Once open, the widget stays mounted while something else covers it: what was typed is only in there.
  const [opened, setOpened] = useState(false)
  // The release that is open, with its latest data; how often it was started, and what came of it.
  const [shown, setShown] = useState(widget)
  const [round, setRound] = useState(0)
  const [drawn, setDrawn] = useState(false)
  const [failure, setFailure] = useState<Failure | null>(null)
  const start = () => {
    setShown(widget)
    setRound(round + 1)
    setDrawn(false)
    setFailure(null)
  }

  const samePlugin = widget.plugin_id === shown.plugin_id && widget.workspace_id === shown.workspace_id
  const sameRelease = samePlugin && widget.commit === shown.commit
  // A newer release waits until it is asked for, or it would clear what was typed. Another plugin or workspace doesn't:
  // the one before it mustn't stay on the screen.
  const updated = drawn && !failure && samePlugin && !sameRelease
  if (widget !== shown && !updated) {
    if (sameRelease && widget.script === shown.script) setShown(widget)
    else {
      // Another widget: nothing that was chosen for the one before counts for it. It isn't open either, or its script
      // would run behind the plain version while values are hidden.
      start()
      setAsData(false)
      setAnyway(false)
      setOpened(false)
    }
  }
  const hiding = privacyMode && !anyway
  const plain = hiding || asData || failure !== null
  if (!plain && !opened) setOpened(true)
  if (!privacyMode && anyway) setAnyway(false)

  return (
    <div>
      {failure ? (
        <Notice icon={<TriangleAlert />} warns button={t('common.retry')} onClick={() => { start(); void invalidatePluginViews(queryClient, widget.plugin_id) }}>
          {t(`customWidget.${failure}`)}
        </Notice>
      ) : hiding ? (
        <Notice icon={<EyeOff />} button={t('customWidget.showAnyway')} onClick={() => setAnyway(true)}>{t('customWidget.private')}</Notice>
      ) : updated && !asData && (
        <Notice icon={<RefreshCw />} button={t('customWidget.reload')} onClick={start}>{t('customWidget.updated')}</Notice>
      )}
      {plain && fallback}
      {opened && failure === null && (
        <div hidden={plain}>
          {settled ? (
            <Frame key={round} widget={shown} currency={currency} label={label} hidden={plain} drawn={drawn} onDrawn={setDrawn} onFail={setFailure} />
          ) : (
            <Skeleton style={{ height: shown.height }} />
          )}
        </div>
      )}
      {!failure && !hiding && (
        <button type="button" onClick={() => setAsData(!asData)} className="mt-2 inline-flex min-h-11 items-center gap-1.5 rounded text-xs text-muted-foreground hover:text-foreground hover:underline sm:min-h-0">
          {asData ? <WandSparkles className="size-3.5" /> : <Table2 className="size-3.5" />}
          {t(asData ? 'customWidget.asWidget' : 'customWidget.asData')}
        </button>
      )}
    </div>
  )
}

/** The frame's document, the script and its libraries. */
function useCode({ script, libraries }: CustomWidget) {
  const known = libraries.every((name) => Object.hasOwn(LIBRARIES, name))
  const { data: code, isError } = useQuery({
    queryKey: ['plugin-widget-code', script, libraries],
    queryFn: async () => {
      // A request that never ends would leave the reader without the widget and without its plain version.
      const signal = AbortSignal.timeout(LOADING * 1000)
      const [frame, own, ...others] = await Promise.all([
        text(frameUrl, signal), plugins.script(script, signal), ...libraries.map((name) => text(LIBRARIES[name], signal)),
      ])
      return { frame, script: own, libraries: others }
    },
    enabled: known,
    // The plain version has a button for it, and would come only after twice as long.
    retry: false,
    // Its address is its checksum.
    staleTime: Infinity,
  })
  return { code, failed: !known || isError }
}

/** Gives what a script is told of its reader. The theme is the page's, so it is read again each time. */
function useWidgetContext(currency: string, canSave: boolean) {
  const { i18n } = useTranslation()
  const { canWrite } = useWorkspace()
  const { agentsEnabled } = useFeatureFlags()
  // Held while the widget is open: another format would read what was typed as another number.
  const { locale, guessed } = useAmountNotation()
  const dateLocale = useDateLocale()
  const lang = i18n.language
  const chat = agentsEnabled && canWrite
  return useCallback(() => {
    const { dark, colors, tokens } = theme()
    const dir = document.documentElement.dir || 'ltr'
    return {
      reader: { lang, dir, locale, dateLocale, guessed, currency, dark, colors, canSave },
      tokens,
      // Search, and the chat for those who have it: Securo's shortcuts work while the keyboard is in the widget too.
      shortcuts: chat ? ['k', 'j'] : ['k'],
    }
  }, [lang, locale, dateLocale, guessed, currency, chat, canSave])
}

/** The frame a widget is drawn in, and what it and the page tell each other. */
function Frame({ widget, currency, label, hidden, drawn, onDrawn, onFail }: {
  widget: CustomWidget
  currency: string
  label: string
  hidden: boolean
  drawn: boolean
  onDrawn: (drawn: boolean) => void
  onFail: (kind: Failure) => void
}) {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const { code, failed } = useCode(widget)
  const context = useWidgetContext(currency, widget.can_save === true)
  const iframe = useRef<HTMLIFrameElement>(null)
  // As tall as what it draws; the plugin's `height` only holds its place until then.
  const [tall, setTall] = useState<number | null>(null)
  const send = useCallback((message: object) => drawing(iframe.current)?.postMessage(message, '*'), [])

  useEffect(() => { if (failed) onFail('broken') }, [failed, onFail])
  // Nothing in it had a size while it was hidden.
  useEffect(() => { if (!hidden && iframe.current) send(part(iframe.current)) }, [hidden, send])
  useEffect(() => { if (drawn) send({ type: 'data', data: widget.data }) }, [widget.data, drawn, send])
  useEffect(() => {
    if (!drawn) return
    const push = () => send({ type: 'context', context: context() })
    push()
    const watch = new MutationObserver(push)
    watch.observe(document.documentElement, { attributes: true, attributeFilter: ['class', 'style', 'data-theme'] })
    return () => watch.disconnect()
  }, [context, drawn, send])

  useEffect(() => {
    let resting = 0
    // A list that is open in the widget goes where the reader is, but only once the page rests: never while someone aims at it.
    const moved = () => {
      clearTimeout(resting)
      resting = window.setTimeout(() => { if (iframe.current) send(part(iframe.current)) }, 150)
    }
    document.addEventListener('scroll', moved, { capture: true, passive: true })
    window.addEventListener('resize', moved)
    return () => {
      clearTimeout(resting)
      document.removeEventListener('scroll', moved, { capture: true })
      window.removeEventListener('resize', moved)
    }
  }, [send])

  /** Read when the frame asks for it: new data or another theme mustn't start the listening below again. */
  const latest = useEffectEvent(() => ({ data: widget.data, context: context() }))
  const run = useEffectEvent((action: string, args: string) => runWidgetAction(widget, action, args, t, queryClient))
  const say = useEffectEvent((problem: Parameters<typeof problemText>[0]) => problemText(problem, t))
  // Before the browser goes on. WebKit starts a frame it has seen before so fast that it would say "ready" to nobody.
  useLayoutEffect(() => {
    if (!code) return
    // Below zero while it loads: LOADING ticks until its first word, PATIENCE after that.
    let silent = PATIENCE - LOADING, lower = 0
    const newLine = () => actionLine({
      run: (action, args) => run(action, args),
      // After a save the page has read the views again: the widget gets what is kept before the answer.
      reply: (id, { fresh, ...answer }) => {
        if (fresh) send({ type: 'data', data: latest().data })
        send({ type: 'answer', id, ...answer })
      },
      say: (problem) => say(problem),
    })
    let actions = newLine()
    // Where the frame has a process of its own, only the page notices when that one hangs or is gone. Ticks, not the
    // clock, and none in a hidden tab: there the frame's timers sleep too.
    const watch = window.setInterval(() => {
      if (!document.hidden && ++silent > PATIENCE) onFail('hung')
    }, 1000)
    const heard = ({ source, data: m }: MessageEvent) => {
      const frame = iframe.current
      if (!frame || !source || source !== drawing(frame)) return
      silent = 0
      switch (m?.type) {
        // Again after the frame was moved in the page, which reloads it.
        case 'ready':
          actions.close()
          actions = newLine()
          return send({ type: 'start', script: code.script, libraries: code.libraries, ...latest() })
        case 'drawn':
          return onDrawn(true)
        case 'run':
          return actions.add(m)
        case 'height': {
          if (!Number.isFinite(m.height)) return
          const height = Math.min(MAX_HEIGHT, Math.max(24, m.height))
          // Taller at once, lower once it rests: what is below must not jump up under someone's second click.
          clearTimeout(lower)
          setTall((before) => Math.max(before ?? 0, height))
          lower = window.setTimeout(() => setTall(height), 400)
          return
        }
        case 'where':
          return send(part(frame))
        case 'show':
          if (!Number.isFinite(m.top) || !Number.isFinite(m.bottom)) return
          bringUp(frame, m.top, m.bottom)
          return send(part(frame))
        // Neither a press nor a key in the frame is heard out here. Panels of Securo's own close at a press elsewhere;
        // after one with the left button Radix would wait for a click, and none comes.
        case 'pressed':
          frame.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true, button: 1 }))
          return
        case 'shortcut':
          if (latest().context.shortcuts.includes(m.key)) {
            document.dispatchEvent(new KeyboardEvent('keydown', { key: m.key, ctrlKey: m.ctrlKey === true, metaKey: m.metaKey === true, bubbles: true }))
          }
          return
        case 'failed':
          console.error('Widget failed:', m.kind, m.detail)
          return onFail(m.kind === 'hung' ? 'hung' : 'broken')
      }
    }
    window.addEventListener('message', heard)
    return () => {
      actions.close()
      clearInterval(watch)
      clearTimeout(lower)
      window.removeEventListener('message', heard)
    }
  }, [code, send, onDrawn, onFail])

  return (
    <div className="relative" style={{ height: drawn && tall !== null ? tall : widget.height }}>
      {!drawn && <Skeleton className="absolute inset-0" />}
      {code && (
        <iframe
          ref={iframe}
          title={label}
          sandbox="allow-scripts"
          srcDoc={code.frame}
          // Room on every side for the ring of a control that has the focus. And the same scheme as the frame's document,
          // or the browser paints it opaque in dark mode.
          className={cn('absolute -inset-[4px] size-[calc(100%+8px)] border-0 scheme-light', !drawn && 'pointer-events-none opacity-0')}
        />
      )}
    </div>
  )
}
