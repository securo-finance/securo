/**
 * Where the reader is and what they do, on the drawing's side of the frame.
 *
 * A frame is as tall as what it draws, often taller than the window, and
 * knows nothing of the page around it: a list would open where nobody looks,
 * a press wouldn't close Securo's own panels, Ctrl+K would do nothing. So the
 * frame and the page tell each other the little that takes.
 */
import { useSyncExternalStore } from 'react'

// Not `top`: Securo itself may sit in someone else's frame.
export const page = parent.parent
export const tell = (message: object) => page.postMessage(message, '*')

const wait = (ms: number) => new Promise((done) => { setTimeout(done, ms) })
const listen = (events: string[], heard: (e: Event) => void) => {
  for (const on of events) addEventListener(on, heard, { capture: true, passive: true })
}

// The part on the screen -------------------------------------------------------

/** The part of the frame on the screen and not under Securo's own bar, and how much of it could be (`most`). */
interface Seen { top: number; bottom: number; most: number }
let seen: Seen | null = null
const part = () => seen ?? { top: 0, bottom: innerHeight, most: innerHeight }
const followers = new Set<() => void>()
const follow = (f: () => void) => {
  followers.add(f)
  return () => { followers.delete(f) }
}
const still = () => () => {}

/** How long after a finger is up the browser may still decide what it hit, in ms. */
const AIM = 350
let down = false
let later: Seen | null = null

/** The page's answer. What is open stays put under a finger, or a tap would end on whatever has moved there. */
export function saw({ top, bottom, most }: Seen) {
  if (down) { later = { top, bottom, most }; return }
  if (top === seen?.top && bottom === seen.bottom && most === seen.most) return
  seen = bottom > top ? { top, bottom, most } : null
  followers.forEach((f) => f())
}
let up = 0
listen(['pointerdown'], () => { clearTimeout(up); down = true })
listen(['pointerup', 'pointercancel'], () => {
  up = window.setTimeout(() => { down = false; if (later) saw(later); later = null }, AIM)
})

let looking = 0
const look = () => tell({ type: 'where' })
/** At once, and again after a stream of moves, since only the last one says where the reader ended up. */
listen(['pointerdown', 'pointermove', 'keydown', 'focusin', 'resize'], () => {
  if (looking) return
  look()
  looking = window.setTimeout(() => { looking = 0; look() }, 100)
})

/** How far from each edge of the frame an open list stays, so that all of it shows. */
export function useEdges(open: boolean) {
  useSyncExternalStore(open ? follow : still, () => seen)
  const { top, bottom } = part()
  return { top: top + 8, bottom: Math.max(0, innerHeight - bottom) + 8, left: 8, right: 8 }
}

// How tall it is ---------------------------------------------------------------

/** What is drawn, once something is. */
export const drawing: { box: HTMLElement | null; done: boolean; empty: boolean } = { box: null, done: false, empty: false }
/** Height a low frame is given while a list is open in it. */
let extra = 0
/** The wait before it is given back. */
let giving = 0
let width = innerWidth
// A list closes when the window changes size. Only the page changes this one's height, often to make room for that list.
addEventListener('resize', (e) => {
  if (innerWidth === width) e.stopImmediatePropagation()
  width = innerWidth
}, true)
let told = -1
/** Tells the page how tall the widget is. Never the frame around it, which would only grow. */
export function measure() {
  const height = drawing.done && drawing.box ? Math.ceil(drawing.box.getBoundingClientRect().height) : 0
  // Nothing yet, or hidden by the page: not a size. A script may also have nothing to draw.
  if (!height && !(drawing.done && drawing.empty)) return
  const needed = Math.max(height, extra)
  if (needed !== told) { told = needed; tell({ type: 'height', height: needed }) }
}

/**
 * Room for a list of this height at its field: a low frame grows, and a field
 * at the edge of the screen is brought up, or its list would open as an empty
 * strip. Gives nothing when there is room, or else a promise of it.
 */
export function makeRoom(field: HTMLElement, height: number): Promise<void> | undefined {
  clearTimeout(giving)
  const at = () => field.getBoundingClientRect()
  // The page makes the frame lower only a while after it was told. It has 4 pixels around.
  const sinking = () => told >= 0 && innerHeight > told + 9
  const low = () => sinking() || Math.max(at().top, innerHeight - at().bottom) < height + 16
  const least = Math.min(height, 200) + 16
  const hidden = () => Math.max(at().top - part().top, part().bottom - at().bottom) < least
  if (!low() && !hidden()) return
  return (async () => {
    if (low()) {
      extra = Math.max(Math.ceil(at().bottom + height + 16), innerHeight - 8)
      measure()
      // Not for ever: the page may have no more room.
      for (let i = 0; innerHeight < extra && i < 50; i++) await wait(20)
    }
    if (hidden()) {
      const { top, bottom } = at()
      // Under the field, or over it where the widget ends.
      if (innerHeight - bottom >= least) tell({ type: 'show', top: top - 8, bottom: bottom + height + 16 })
      else tell({ type: 'show', top: Math.max(top - height - 16, bottom + 8 - part().most), bottom: bottom + 8 })
      await wait(100)
    }
    // The page has moved under a button of the mouse that may still be down: on its way up it must not pick what is there now.
    for (let i = 0; down && i < 40; i++) await wait(50)
  })()
}
export function giveBack() {
  clearTimeout(giving)
  // Another list may want it right away.
  giving = window.setTimeout(() => { extra = 0; measure() }, 200)
}

// The keyboard -----------------------------------------------------------------

/**
 * A list opens a moment after it was asked for, and a script draws whenever it
 * likes. The keyboard follows only while the person is in this widget: or it
 * would be taken from whoever types elsewhere in Securo by then. In every
 * browser `focus` moves it across frames.
 */
let pressed = -Infinity
const here = () => document.hasFocus() || performance.now() - pressed < 500
const { focus } = HTMLElement.prototype
HTMLElement.prototype.focus = function (options) { if (here()) focus.call(this, options) }
listen(['pointerdown'], (e) => {
  if (!e.isTrusted) return
  // The press moves the keyboard here before the browser says so.
  pressed = performance.now()
  // Securo's own panels close when someone presses elsewhere, which the page can't hear in here.
  tell({ type: 'pressed' })
})
addEventListener('blur', () => {
  pressed = -Infinity
  // Firefox starts the next Tab where the text cursor was left, so someone who comes back by keyboard would land on
  // the widget's last control instead of its first.
  setTimeout(() => {
    const cursor = getSelection()
    if (document.activeElement === document.body && cursor?.isCollapsed) cursor.removeAllRanges()
  })
})

// A list calls this for the item that is chosen. In Firefox the browser's own goes on to the page around the frame,
// which then jumps to where the list was before it had its place. So this one stops at the frame.
Element.prototype.scrollIntoView = function () {
  for (let box = this.parentElement; box && box !== document.body; box = box.parentElement) {
    if (box.scrollHeight <= box.clientHeight) continue
    const it = this.getBoundingClientRect(), within = box.getBoundingClientRect()
    if (it.top < within.top) box.scrollTop -= within.top - it.top
    else if (it.bottom > within.bottom) box.scrollTop += it.bottom - within.bottom
  }
}

/** The letters of Securo's own shortcuts, with Ctrl or Cmd: its page doesn't hear the keyboard while that is in here. */
let shortcuts: string[] = []
export const setShortcuts = (keys: string[]) => { shortcuts = keys }
addEventListener('keydown', (e) => {
  const key = e.key.toLowerCase()
  if (!e.isTrusted || !(e.ctrlKey || e.metaKey) || e.altKey || e.shiftKey || !shortcuts.includes(key)) return
  e.preventDefault()
  if (!e.repeat) tell({ type: 'shortcut', key, ctrlKey: e.ctrlKey, metaKey: e.metaKey })
}, true)
