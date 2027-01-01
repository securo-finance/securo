/**
 * Securo's side of a custom widget, inside its two sandboxed frames (ADR 0114).
 *
 * Starts the plugin's script in a stripped worker, draws the lists it sends
 * and notices when it breaks, floods or hangs.
 */
import './frame.css'
import { useEffect } from 'react'
import { flushSync } from 'react-dom'
import { createRoot } from 'react-dom/client'
import { Direction } from 'radix-ui'
import { Drawing, checkClasses, fitSuffixes, script } from './draw'
import { PRELUDE } from './prelude'
import { drawing, measure, page, saw, setShortcuts, tell } from './reader'

/** What the page knows of whoever reads: their language and formats, the colors around the widget, and Securo's shortcuts. */
interface Context { reader: Record<string, string | boolean>; tokens: Record<string, string>; shortcuts: string[] }
interface Start { script: string; libraries: string[]; data: unknown; context: Context }

/** Seconds without an answer before a script counts as hung. */
const PATIENCE = 5
/**
 * The last line of every script. Developer tools fetch the address of a
 * script's source map, whatever the policy says, and the last one counts.
 */
const NO_MAP = ['\n//# source', 'MappingURL=data:application/json;base64,eyJ2ZXJzaW9uIjozLCJzb3VyY2VzIjpbXSwibWFwcGluZ3MiOiIifQ==']

let worker: Worker | null = null
/** The list on the screen, and the one that comes next. */
let latest: unknown[] = []
let pending: unknown[] | null = null
/** The last key the script has answered. */
let answered = 0
/** Whether it has sent a list. */
let sent = false
/** For how many seconds there has been no list. */
let blank = 0
/** What the worker was last asked, which a script can't know. */
let asked = 0
/** For how many seconds the worker hasn't answered. */
let silent = 0

function fail(kind: 'broken' | 'hung', detail: unknown) {
  if (!worker) return
  worker.terminate()
  worker = null
  tell({ type: 'failed', kind, detail: typeof detail === 'string' ? detail.slice(0, 300) : '' })
}

/** Adds up what happens within so many ms, and says whether that is more than `most`. */
function limit(most: number, within: number) {
  let since = 0, sum = 0
  return (at: number, amount: number) => {
    if (at - since > within) { since = at; sum = 0 }
    sum += amount
    return sum > most
  }
}
/** Messages a second no honest widget sends. By the clock: in a hidden tab this page's timers slow down, and the worker's don't. */
const tooMany = limit(1500, 1000)
/** The most of three seconds, in ms, that reading and drawing may take. This may be the page's own thread. */
const tooBusy = limit(2000, 3000)

function flooded() {
  if (tooMany(performance.now(), 1)) fail('broken', 'The widget sends too many messages')
  return !worker
}
/** Does something and counts the time it takes: the plugin's script decides how often that is, and how much. */
function timed(work: () => void) {
  const from = performance.now()
  work()
  if (tooBusy(from, performance.now() - from)) fail('broken', 'The widget keeps the page busy')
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
  const tree = Array.isArray(m.tree) ? m.tree : null
  if (tree) sent = true
  // Counts only once its drawing is on the screen: sooner, a field would take back the value from before that key.
  if (typeof m.ack === 'number') answered = m.ack
  if (!tree && typeof m.ack !== 'number') return
  // One redraw a frame, of the latest list only. A browser gives no frames to what is off the screen, where the first
  // drawing still has to happen: the page needs its height before someone scrolls there.
  if (!pending) {
    requestAnimationFrame(show)
    setTimeout(show, drawing.done ? 200 : 50)
  }
  pending = tree ?? pending ?? latest
}

function show() {
  if (!pending) return
  latest = pending
  pending = null
  script.heard = answered
  const first = !drawing.done
  timed(() => {
    flushSync(redraw)
    // `fail` has stopped the script: this can't be drawn.
    if (!worker) return
    drawing.done = true
    drawing.empty = !latest.length
    // Both make the browser lay it all out, which can take longer than drawing it.
    fitSuffixes()
    measure()
  })
  if (first && worker) tell({ type: 'drawn' })
}

function look({ reader, tokens, shortcuts }: Context) {
  const html = document.documentElement
  html.classList.toggle('dark', !!reader.dark)
  html.lang = String(reader.lang)
  html.dir = String(reader.dir)
  for (const [name, value] of Object.entries(tokens)) html.style.setProperty(name, value)
  script.locale = String(reader.locale)
  setShortcuts(shortcuts)
}

function begin(m: Start) {
  look(m.context)
  const source = [PRELUDE, ...m.libraries, '\n(function(){', m.script, '\n})()', ...NO_MAP]
  worker = new Worker(URL.createObjectURL(new Blob(source, { type: 'text/javascript' })))
  worker.onmessage = heard
  worker.onerror = (e) => {
    e.preventDefault()
    if (flooded()) return
    // Before the first drawing an error leaves nothing to show; after it, what was typed is worth more than a clean stop.
    if (drawing.done) console.error('Widget:', e.message)
    else fail('broken', e.message)
  }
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
  else if (m.type === 'seen') {
    saw(m)
    // It may have been hidden, and drawn meanwhile.
    fitSuffixes()
  }
  else if (m.type === 'context') {
    look(m.context)
    // Stopped, perhaps because of this very list: it isn't drawn again.
    if (!worker) return
    redraw()
    worker.postMessage({ reader: m.context.reader })
  }
})

function App({ tree }: { tree: unknown[] }) {
  useEffect(() => {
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

const root = createRoot(document.getElementById('securo')!, {
  onUncaughtError: (error) => {
    console.error(error)
    fail('broken', (error as Error).message)
  },
})
function redraw() {
  root.render(<App tree={latest} />)
}
tell({ type: 'ready' })
