/**
 * securo-ui@1, the worker's side: React, a small renderer that turns each
 * redraw into a list for Securo to draw, what `useSecuro()` gives, and `run()`.
 */
import * as React from 'react'
import * as jsx from 'react/jsx-runtime'
import Reconciler from 'react-reconciler'
import { DefaultEventPriority, DiscreteEventPriority, NoEventPriority } from 'react-reconciler/constants'
import { formatAmountInput, formatCurrency, formatPercent, ltrAmount, readTypedAmount } from '@/lib/format'
import { COMPONENTS, MAX_ARGS, type Sent } from './contract'

/* eslint-disable @typescript-eslint/no-explicit-any -- the renderer's own shapes, and whatever a script passes */

// The tree ---------------------------------------------------------------------

/** An element or, when it has a `text`, only that. */
interface Node { id: number; type?: string; props?: any; text?: string; children: Node[]; hidden?: boolean }

const root: Node = { id: 0, children: [] }
let lastId = 0
/** The elements by their number, for the events that come back. */
const elements = new Map<number, Node>()

function create(type: string, props: any): Node {
  const node = { id: ++lastId, type, props, children: [] }
  elements.set(node.id, node)
  return node
}
const createText = (text: string): Node => ({ id: ++lastId, text, children: [] })
function remove(parent: Node, child: Node) {
  const at = parent.children.indexOf(child)
  if (at >= 0) parent.children.splice(at, 1)
}
function append(parent: Node, child: Node) {
  remove(parent, child)
  parent.children.push(child)
}
function insertBefore(parent: Node, child: Node, next: Node) {
  remove(parent, child)
  parent.children.splice(parent.children.indexOf(next), 0, child)
}
function forget(node: Node) {
  elements.delete(node.id)
  node.children.forEach(forget)
}
function drop(parent: Node, child: Node) {
  remove(parent, child)
  forget(child)
}

// What goes out ----------------------------------------------------------------

const send = postMessage as (message: unknown) => void
const failed = (error: any) => send({ failed: String(error?.message || error) })
/** The last key the script has heard of. */
let ack = 0
/** Whether it has drawn anything yet. */
let sent = false

/** Of a function only that it is there: an event says when to call it. */
const sendable = (props: any) => Object.fromEntries(Object.entries(props)
  .filter(([name, value]) => name !== 'children' && name !== 'ref' && value !== undefined)
  .map(([name, value]) => [name, typeof value === 'function' ? { fn: 1 } : value]))
const toSend = (nodes: Node[]): (string | Sent)[] => nodes
  .filter((node) => !node.hidden)
  .map((node) => node.text ?? { i: node.id, c: node.type!, p: sendable(node.props), k: toSend(node.children) })

function redraw() {
  sent = true
  // Something that holds itself, say, can't be sent.
  try { send({ tree: toSend(root.children), ack }) } catch (error) { failed(error) }
}

// The renderer -----------------------------------------------------------------

let priority = NoEventPriority
const hide = (node: Node) => { node.hidden = true }
const unhide = (node: Node) => { node.hidden = false }
const noop = () => {}
const returnNull = () => null
const returnFalse = () => false

/** What react-reconciler asks of a renderer. This one keeps a tree of plain objects, and sends all of it after each change. */
const renderer: any = Reconciler({
  isPrimaryRenderer: true, supportsMutation: true, supportsPersistence: false, supportsHydration: false,
  createInstance: create, createTextInstance: createText,
  appendInitialChild: append, appendChild: append, appendChildToContainer: append,
  insertBefore, insertInContainerBefore: insertBefore,
  removeChild: drop, removeChildFromContainer: drop, clearContainer: (node: Node) => { node.children = [] },
  commitUpdate: (node: Node, _type: string, _before: any, props: any) => { node.props = props },
  commitTextUpdate: (node: Node, _before: string, text: string) => { node.text = text },
  hideInstance: hide, hideTextInstance: hide, unhideInstance: unhide, unhideTextInstance: unhide,
  resetAfterCommit: redraw,

  noTimeout: -1, scheduleTimeout: setTimeout, cancelTimeout: clearTimeout, supportsMicrotasks: true, scheduleMicrotask: queueMicrotask,
  getCurrentUpdatePriority: () => priority, setCurrentUpdatePriority: (next: number) => { priority = next },
  resolveUpdatePriority: () => priority || DefaultEventPriority,

  // The rest is about a page, a form or developer tools, and there are none here.
  getRootHostContext: () => ({}), getChildHostContext: (context: any) => context, getPublicInstance: returnNull, getInstanceFromNode: returnNull,
  prepareForCommit: returnNull, finalizeInitialChildren: returnFalse, shouldSetTextContent: returnFalse, resetTextContent: noop,
  detachDeletedInstance: noop, preparePortalMount: noop, resetFormInstance: noop, shouldAttemptEagerTransition: returnFalse,
  maySuspendCommit: returnFalse, maySuspendCommitOnUpdate: returnFalse, maySuspendCommitInSyncRender: returnFalse, preloadInstance: () => true,
  startSuspendingCommit: noop, suspendInstance: noop, suspendOnActiveViewTransition: noop, waitForCommitToBeReady: returnNull, getSuspendedCommitReason: returnNull,
  NotPendingTransition: null, HostTransitionContext: React.createContext(null),
  trackSchedulerEvent: noop, resolveEventType: returnNull, resolveEventTimeStamp: () => -1.1,
  bindToConsole: (method: 'error', args: any[]) => console[method].bind(console, ...args),
  rendererPackageName: 'securo', rendererVersion: '1', extraDevToolsConfig: null,
} as any)

// What a script gets -----------------------------------------------------------

const Reader = React.createContext<any>(null)
const useSecuro = () => React.useContext(Reader)

function reader({ lang, dir, locale, dateLocale, guessed, currency, dark, colors, canSave }: any) {
  // `format.ts` asks the document for the direction, and there is none here.
  const ltr = (text: string) => ltrAmount(text, dir === 'rtl')
  return {
    lang, dir, locale, currency, dark, colors, canSave: canSave === true,
    format: {
      currency: (value: number, code: string = currency) => ltr(formatCurrency(value, code, locale)),
      percent: (value: number, digits = 2) => ltr(formatPercent(value, locale, { digits })),
      // Not isolated: this also fills fields.
      number: (value: number, digits = 2) => formatAmountInput(value, locale, digits),
      // Of a day alone, such as `params["today"]`, JavaScript makes midnight in London: the day before in New York.
      date: (when: string | number | Date, options?: Intl.DateTimeFormatOptions) =>
        new Intl.DateTimeFormat(dateLocale, options).format(new Date(/^\d{4}-\d\d-\d\d$/.test(String(when)) ? `${when}T00:00` : when)),
    },
    parseAmount: (text: string) => readTypedAmount(text, locale, guessed),
  }
}

/** The actions whose answer isn't there yet. */
const asked = new Map<number, { resolve: (result: any) => void; reject: (error: Error) => void }>()
let lastRun = 0
/** Has the plugin's code on the server work something out. What is too long goes without its `args`: as a whole it could end the widget. */
const run = (action: string, args: unknown = null) => new Promise((resolve, reject) => {
  const text = JSON.stringify(args)
  send({ run: ++lastRun, action: String(action), args: text.length > MAX_ARGS ? undefined : text })
  asked.set(lastRun, { resolve, reject })
})
addEventListener('message', ({ data: m }: MessageEvent) => {
  const waiting = asked.get(m.answer)
  if (!waiting) return
  asked.delete(m.answer)
  if (m.error === undefined) waiting.resolve(m.result)
  else waiting.reject(new Error(m.error))
})

/** Something happened to a part: `on` names the event, `v` is what it brings, and `seq` numbers a key that was typed. */
function happened({ i, on, v, seq }: any) {
  if (seq) ack = seq
  const props = elements.get(i)?.props
  priority = DiscreteEventPriority
  // Turned off since, though the page couldn't show it yet: a second click then does nothing.
  try { if (!props?.disabled) props?.[on]?.(v) } finally { priority = NoEventPriority }
  renderer.flushSyncWork()
  if (seq) send({ ack })
}

function start(view: (data: any) => React.ReactNode) {
  // Only what the script's own error boundaries didn't catch ends the widget.
  const caught = (error: unknown) => console.error(error)
  const container = renderer.createContainer(root, 1, null, false, null, '', failed, caught, caught, null)
  // A component of its own, so that hooks work in it.
  const View = (props: { data: any }) => view(props.data)
  let data: any
  let current: any
  const draw = () => {
    const drawing = React.createElement(Reader.Provider, { value: current }, React.createElement(View, { data }))
    // A view with nothing to draw changes nothing, so React wouldn't report it.
    renderer.updateContainer(drawing, container, null, () => { if (!sent) redraw() })
  }
  addEventListener('message', ({ data: m }: MessageEvent) => {
    if (m.data) data = m.data.value
    if (m.reader) current = reader(m.reader)
    if (m.data || m.reader) draw()
    else if (m.on) happened(m)
  })
}

const parts = Object.fromEntries(Object.keys(COMPONENTS).map((name) => [name, name]))
const ui = new Proxy(parts, {
  get: (all, name) => {
    if (typeof name === 'string' && !Object.hasOwn(all, name)) console.warn(`Widget: securo-ui@1 has no "${name}"`)
    return all[name as string]
  },
})
;(globalThis as any).Securo = { React, jsx, run, start, ui, useSecuro }
