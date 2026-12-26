/**
 * Where the global chat lives: docked as the side panel, or as a window the
 * person drags around and resizes from any edge or corner. The choice, the
 * window's spot and its size are kept in localStorage; both are always
 * clamped so the window stays whole on screen.
 */

export type ChatWindowMode = 'panel' | 'floating'

export interface Point {
  x: number
  y: number
}

export interface Size {
  width: number
  height: number
}

export interface ChatWindowState {
  mode: ChatWindowMode
  position?: Point
  /** The size the person gave it; none means the preferred size. */
  size?: Size
}

export interface Rect extends Point, Size {}

/** Which edge or corner is being dragged: n, s, e, w and their corners. */
export type ResizeEdge = 'n' | 's' | 'e' | 'w' | 'ne' | 'nw' | 'se' | 'sw'

export const RESIZE_EDGES: ResizeEdge[] = ['n', 's', 'e', 'w', 'ne', 'nw', 'se', 'sw']

export const CHAT_WINDOW_STORAGE_KEY = 'securo.global-chat.window'

/** Gap kept between the window and the viewport's edges. */
export const WINDOW_MARGIN = 16

export const PREFERRED_SIZE: Size = { width: 420, height: 640 }
/** Below this the header and the composer stop fitting. */
export const MIN_WINDOW_SIZE: Size = { width: 400, height: 420 }

function maxSize(viewport: Size): Size {
  return {
    width: Math.max(0, viewport.width - 2 * WINDOW_MARGIN),
    height: Math.max(0, viewport.height - 2 * WINDOW_MARGIN),
  }
}

/** The smallest the window may get on this screen (never more than fits). */
function minSize(viewport: Size): Size {
  const max = maxSize(viewport)
  return { width: Math.min(MIN_WINDOW_SIZE.width, max.width), height: Math.min(MIN_WINDOW_SIZE.height, max.height) }
}

/** The window's size: the one the person gave it, else the preferred one,
 *  kept between the minimum and what the viewport can hold. */
export function floatingWindowSize(viewport: Size, wanted: Size = PREFERRED_SIZE): Size {
  const max = maxSize(viewport)
  const min = minSize(viewport)
  return {
    width: Math.round(Math.min(Math.max(wanted.width, min.width), max.width)),
    height: Math.round(Math.min(Math.max(wanted.height, min.height), max.height)),
  }
}

/**
 * The window after dragging one edge or corner by (dx, dy). The opposite edge
 * stays put; the dragged one stops at the minimum size and at the margin.
 */
export function resizeWindow(start: Rect, edge: ResizeEdge, dx: number, dy: number, viewport: Size): Rect {
  const min = minSize(viewport)
  let left = start.x
  let top = start.y
  let right = start.x + start.width
  let bottom = start.y + start.height
  if (edge.includes('e')) right = Math.min(Math.max(right + dx, left + min.width), viewport.width - WINDOW_MARGIN)
  if (edge.includes('w')) left = Math.max(Math.min(left + dx, right - min.width), WINDOW_MARGIN)
  if (edge.includes('s')) bottom = Math.min(Math.max(bottom + dy, top + min.height), viewport.height - WINDOW_MARGIN)
  if (edge.includes('n')) top = Math.max(Math.min(top + dy, bottom - min.height), WINDOW_MARGIN)
  return {
    x: Math.round(left),
    y: Math.round(top),
    width: Math.round(right - left),
    height: Math.round(bottom - top),
  }
}

/** Keeps the whole window inside the viewport, top-left corner first. */
export function clampToViewport(position: Point, size: Size, viewport: Size): Point {
  const maxX = Math.max(WINDOW_MARGIN, viewport.width - size.width - WINDOW_MARGIN)
  const maxY = Math.max(WINDOW_MARGIN, viewport.height - size.height - WINDOW_MARGIN)
  return {
    x: Math.round(Math.min(Math.max(position.x, WINDOW_MARGIN), maxX)),
    y: Math.round(Math.min(Math.max(position.y, WINDOW_MARGIN), maxY)),
  }
}

/** Where a window with no saved spot opens: the bottom-right corner. */
export function defaultWindowPosition(size: Size, viewport: Size): Point {
  return clampToViewport({ x: viewport.width, y: viewport.height }, size, viewport)
}

function isPoint(value: unknown): value is Point {
  const p = value as Point | null
  return Boolean(p) && Number.isFinite(p!.x) && Number.isFinite(p!.y)
}

function isSize(value: unknown): value is Size {
  const s = value as Size | null
  return Boolean(s) && Number.isFinite(s!.width) && Number.isFinite(s!.height) && s!.width > 0 && s!.height > 0
}

export function readChatWindow(): ChatWindowState {
  try {
    const raw = JSON.parse(localStorage.getItem(CHAT_WINDOW_STORAGE_KEY) ?? 'null') as Partial<ChatWindowState> | null
    if (!raw || typeof raw !== 'object') return { mode: 'panel' }
    // Mode and spot are read apart: a docked window keeps its spot for the
    // next time it floats.
    const mode: ChatWindowMode = raw.mode === 'floating' ? 'floating' : 'panel'
    const state: ChatWindowState = { mode }
    if (isPoint(raw.position)) state.position = raw.position
    if (isSize(raw.size)) state.size = raw.size
    return state
  } catch {
    return { mode: 'panel' }
  }
}

export function writeChatWindow(state: ChatWindowState) {
  try {
    localStorage.setItem(CHAT_WINDOW_STORAGE_KEY, JSON.stringify(state))
  } catch {
    // localStorage can be disabled (private mode, quota); the choice lasts the session.
  }
}
