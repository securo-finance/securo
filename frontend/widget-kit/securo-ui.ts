/**
 * securo-ui@1, the worker's side: React, a small renderer that turns each
 * redraw into a list for Securo to draw, and what `useSecuro()` gives.
 */
import * as React from 'react'
import * as jsx from 'react/jsx-runtime'
import Reconciler from 'react-reconciler'
import { DefaultEventPriority, DiscreteEventPriority } from 'react-reconciler/constants'
import { formatAmountInput, formatCurrency, formatPercent, ltrAmount, readTypedAmount } from '@/lib/format'
import { PARTS } from './contract'

/* eslint-disable @typescript-eslint/no-explicit-any -- the renderer's own shapes, and whatever a script passes */
interface Node { id: number; c?: string; p?: any; k: Node[]; x?: string; hidden?: boolean }

let next = 1
let priority = 0
let ack = 0
let sent = false
const live = new Map<number, Node>()
const root: Node = { id: 0, k: [] }
const send = postMessage as (message: unknown) => void

const shown = (all: Node[]) => all.filter((n) => !n.hidden).map(plain)
const plain = (n: Node): unknown => n.x ?? {
  i: n.id, c: n.c, k: shown(n.k),
  p: Object.fromEntries(Object.entries(n.p)
    .filter(([name, value]) => name !== 'children' && name !== 'ref' && value !== undefined)
    .map(([name, value]) => [name, typeof value === 'function' ? { fn: 1 } : value])),
}
const failed = (error: any) => send({ failed: String(error?.message || error) })
const redraw = () => {
  sent = true
  // Something that holds itself, say, can't be sent.
  try { send({ tree: shown(root.k), ack }) } catch (error) { failed(error) }
}
const remove = (parent: Node, child: Node) => { const at = parent.k.indexOf(child); if (at >= 0) parent.k.splice(at, 1) }
const forget = (n: Node) => { live.delete(n.id); n.k.forEach(forget) }
const add = (parent: Node, child: Node) => { remove(parent, child); parent.k.push(child) }
const insert = (parent: Node, child: Node, before: Node) => { remove(parent, child); parent.k.splice(parent.k.indexOf(before), 0, child) }
const drop = (parent: Node, child: Node) => { remove(parent, child); forget(child) }
const hide = (n: Node) => { n.hidden = true }
const unhide = (n: Node) => { n.hidden = false }
const nothing = () => {}
const none = () => null
const no = () => false

// What react-reconciler asks of a renderer. This one keeps a tree of plain objects and sends all of it after each change.
const renderer: any = Reconciler({
  supportsMutation: true, supportsPersistence: false, supportsHydration: false, isPrimaryRenderer: true, supportsMicrotasks: true,
  noTimeout: -1, scheduleTimeout: setTimeout, cancelTimeout: clearTimeout, scheduleMicrotask: queueMicrotask,
  createInstance: (c: string, p: any) => { const n: Node = { id: next++, c, p, k: [] }; live.set(n.id, n); return n },
  createTextInstance: (x: string) => ({ id: next++, x, k: [] }),
  appendInitialChild: add, appendChild: add, appendChildToContainer: add, insertBefore: insert, insertInContainerBefore: insert,
  removeChild: drop, removeChildFromContainer: drop, clearContainer: (n: Node) => { n.k = [] },
  commitUpdate: (n: Node, _type: string, _before: any, p: any) => { n.p = p },
  commitTextUpdate: (n: Node, _before: string, x: string) => { n.x = x },
  resetAfterCommit: redraw, prepareForCommit: none, finalizeInitialChildren: no, shouldSetTextContent: no,
  getRootHostContext: () => ({}), getChildHostContext: (context: any) => context, getPublicInstance: none,
  getCurrentUpdatePriority: () => priority, setCurrentUpdatePriority: (p: number) => { priority = p },
  resolveUpdatePriority: () => priority || DefaultEventPriority, shouldAttemptEagerTransition: no,
  resetTextContent: nothing, hideInstance: hide, unhideInstance: unhide, hideTextInstance: hide, unhideTextInstance: unhide,
  detachDeletedInstance: nothing, preparePortalMount: nothing, getInstanceFromNode: none, beforeActiveInstanceBlur: nothing,
  afterActiveInstanceBlur: nothing, prepareScopeUpdate: nothing, getInstanceFromScope: none, resetFormInstance: nothing,
  maySuspendCommit: no, maySuspendCommitOnUpdate: no, maySuspendCommitInSyncRender: no, preloadInstance: () => true,
  startSuspendingCommit: nothing, suspendInstance: nothing, suspendOnActiveViewTransition: nothing, waitForCommitToBeReady: none,
  getSuspendedCommitReason: none, requestPostPaintCallback: nothing, trackSchedulerEvent: nothing, resolveEventType: none,
  resolveEventTimeStamp: () => -1.1, NotPendingTransition: null, HostTransitionContext: React.createContext(null),
  bindToConsole: (method: 'error', args: any[]) => console[method].bind(console, ...args),
  rendererPackageName: 'securo', rendererVersion: '1', extraDevToolsConfig: null,
} as any)

const Reader = React.createContext<any>(null)
const useSecuro = () => React.useContext(Reader)

function reader({ lang, dir, locale, dateLocale, guessed, currency, dark, colors }: any) {
  const rtl = dir === 'rtl'
  // `format.ts` asks the document for the direction, and there is none here.
  const ltr = (text: string) => ltrAmount(text, rtl)
  return {
    lang, dir, locale, currency, dark, colors,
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

function start(view: (data: any) => React.ReactNode) {
  // Only what the script's own error boundaries didn't catch ends the widget.
  const caught = (error: unknown) => console.error(error)
  const container = renderer.createContainer(root, 1, null, false, null, '', failed, caught, caught, null)
  // A component of its own, so that hooks work in it.
  const View = (props: { data: any }) => view(props.data)
  let data: any
  let current: any
  addEventListener('message', ({ data: m }: MessageEvent) => {
    if (m.data || m.reader) {
      if (m.data) data = m.data.value
      if (m.reader) current = reader(m.reader)
      const drawing = React.createElement(Reader.Provider, { value: current }, React.createElement(View, { data }))
      // A view with nothing to draw changes nothing, so React wouldn't report it.
      renderer.updateContainer(drawing, container, null, () => { if (!sent) redraw() })
    } else if (m.on) {
      if (m.seq) ack = m.seq
      const props = live.get(m.i)?.p
      priority = DiscreteEventPriority
      // Turned off since, though the page couldn't show it yet: a second click then does nothing.
      try { if (!props?.disabled) props?.[m.on]?.(m.v) } finally { priority = 0 }
      renderer.flushSyncWork()
      if (m.seq) send({ ack })
    }
  })
}

const parts = Object.fromEntries(Object.keys(PARTS).filter((name) => /^[A-Z]/.test(name)).map((name) => [name, name]))
const ui = new Proxy(parts, {
  get: (all, name) => {
    if (typeof name === 'string' && !Object.hasOwn(all, name)) console.warn(`Widget: securo-ui@1 has no "${name}"`)
    return all[name as string]
  },
})
;(globalThis as any).Securo = { React, jsx, start, ui, useSecuro }
