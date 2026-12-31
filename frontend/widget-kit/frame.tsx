/**
 * Securo's side of a custom widget, inside its two sandboxed frames (ADR 0112).
 *
 * Starts the plugin's script in a stripped worker, draws the lists it sends
 * and notices when it breaks, floods or hangs.
 */
import './frame.css'
import * as React from 'react'
import { flushSync } from 'react-dom'
import { createRoot } from 'react-dom/client'
import { Direction } from 'radix-ui'
import { Drawing, checkClasses, script } from './draw'
import { PRELUDE } from './prelude'
import { drawing, measure, page, saw, setShortcuts, tell } from './reader'

/** Seconds without an answer before a script counts as hung. */
const PATIENCE = 5
/** Messages a second no honest widget sends. */
const FLOOD = 1500
/** The most of three seconds, in ms, that reading and drawing may take. This may be the page's own thread. */
const BUSY = 2000
/**
 * The last line of every script. Developer tools fetch the address of a
 * script's source map, whatever the policy says, and the last one counts.
 */
const NO_MAP = ['\n//# source', 'MappingURL=data:application/json;base64,eyJ2ZXJzaW9uIjozLCJzb3VyY2VzIjpbXSwibWFwcGluZ3MiOiIifQ==']

let worker: Worker | null = null
/** The list on the screen, and the one that comes next. */
let latest: unknown[] = []
let pending: unknown[] | null = null
let answered = 0
let sent = false
let messages = 0
let since = 0
let busy = 0
let busySince = 0
let silent = 0
/** What the worker was last asked, which a script can't know. */
let asked = 0
let blank = 0
let setTree: (tree: unknown[]) => void = () => {}

function fail(kind: 'broken' | 'hung', detail: unknown) {
  if (!worker) return
  worker.terminate()
  worker = null
  tell({ type: 'failed', kind, detail: typeof detail === 'string' ? detail.slice(0, 300) : '' })
}

/** Counts the time something takes. The plugin's script decides how often it happens and how much it is. */
function timed(work: () => void) {
  const from = performance.now()
  if (from - busySince > 3000) { busySince = from; busy = 0 }
  work()
  busy += performance.now() - from
  if (busy > BUSY) fail('broken', 'The widget keeps the page busy')
}
/** By the clock: in a hidden tab this page's timers slow down, and the worker's don't. */
function flooded() {
  if (performance.now() - since > 1000) { since = performance.now(); messages = 0 }
  if (++messages > FLOOD) fail('broken', 'The widget sends too many messages')
  return !worker
}

/** The worker's opening lines send text only. */
function heard({ data }: MessageEvent) {
  if (flooded() || typeof data !== 'string') return
  timed(() => read(JSON.parse(data)))
}
function read(m: { failed?: unknown; pong?: unknown; ack?: unknown; tree?: unknown } | null) {
  if (!m || typeof m !== 'object') return
  if (m.failed) return fail('broken', m.failed)
  if (m.pong === asked) silent = 0
  // Counts only once its drawing is on the screen: sooner, a field would take back the value from before that key.
  if (typeof m.ack === 'number') answered = m.ack
  if (Array.isArray(m.tree)) sent = true
  if (!Array.isArray(m.tree) && typeof m.ack !== 'number') return
  // One redraw a frame, of the latest list only. A browser gives no frames to what is off the screen, where the first
  // drawing still has to happen: the page needs its height before someone scrolls there.
  if (!pending) { requestAnimationFrame(show); setTimeout(show, drawing.done ? 200 : 50) }
  pending = Array.isArray(m.tree) ? m.tree : (pending ?? latest)
}

function show() {
  if (!pending) return
  latest = pending
  pending = null
  script.heard = answered
  timed(() => flushSync(() => setTree([...latest])))
  const first = !drawing.done && worker
  drawing.done ||= !!worker
  drawing.empty = !latest.length
  measure()
  if (first) tell({ type: 'drawn' })
}

function look({ reader, tokens, shortcuts }: { reader: Record<string, string | boolean>; tokens: Record<string, string>; shortcuts: string[] }) {
  const html = document.documentElement
  html.classList.toggle('dark', !!reader.dark)
  html.lang = String(reader.lang)
  html.dir = String(reader.dir)
  for (const [name, value] of Object.entries(tokens)) html.style.setProperty(name, value)
  script.locale = String(reader.locale)
  setShortcuts(shortcuts)
}

function begin(m: { script: string; libraries: string[]; data: unknown; context: Parameters<typeof look>[0] }) {
  look(m.context)
  const source = [PRELUDE, ...m.libraries, '\n(function(){', m.script, '\n})()', ...NO_MAP]
  worker = new Worker(URL.createObjectURL(new Blob(source, { type: 'text/javascript' })))
  worker.onmessage = heard
  // Before the first drawing an error leaves nothing to show; after it, what was typed is worth more than a clean stop.
  worker.onerror = (e) => { e.preventDefault(); if (flooded()) return; if (drawing.done) console.error('Widget:', e.message); else fail('broken', e.message) }
  script.tell = (event) => worker?.postMessage(event)
  worker.postMessage({ data: { value: m.data }, reader: m.context.reader })
}

// The worker is asked, not the drawing: a browser doesn't paint a frame that is off the screen, and that widget is fine.
setInterval(() => {
  if (!worker) return
  // For the page, which can't tell otherwise when this frame itself has stopped.
  tell({ type: 'alive' })
  checkClasses()
  // Ticks, not the clock: after the laptop slept, or in a hidden tab, both sides were asleep.
  if (++silent > PATIENCE) return fail('hung', 'No answer')
  if (!sent && ++blank > PATIENCE + 3) return fail('hung', 'It never drew anything')
  asked = Math.random()
  worker.postMessage({ ping: asked })
}, 1000)

addEventListener('message', ({ source, data: m }) => {
  if (source !== page) return
  if (m.type === 'start' && !worker && !drawing.done) begin(m)
  else if (m.type === 'data') worker?.postMessage({ data: { value: m.data } })
  else if (m.type === 'context') { look(m.context); setTree([...latest]); worker?.postMessage({ reader: m.context.reader }) }
  else if (m.type === 'seen') saw(m)
})

class Guard extends React.Component<{ children: React.ReactNode }, { broken: boolean }> {
  state = { broken: false }
  static getDerivedStateFromError() { return { broken: true } }
  componentDidCatch(error: Error) { fail('broken', error.message) }
  render() { return this.state.broken ? null : this.props.children }
}

function App() {
  const [tree, set] = React.useState<unknown[]>([])
  React.useEffect(() => {
    setTree = set
    const size = new ResizeObserver(measure)
    size.observe(drawing.box!)
    return () => size.disconnect()
  }, [])
  return (
    <Direction.DirectionProvider dir={document.documentElement.dir === 'rtl' ? 'rtl' : 'ltr'}>
      <div ref={(el) => { drawing.box = el }}><Drawing tree={tree} /></div>
    </Direction.DirectionProvider>
  )
}

createRoot(document.getElementById('securo')!).render(<Guard><App /></Guard>)
tell({ type: 'ready' })
