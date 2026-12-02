/**
 * Where the global chat lives: docked as the side panel, or as a window the
 * person drags around. The choice and the window's spot are kept in
 * localStorage; the spot is always clamped so the window stays on screen.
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
}

export const CHAT_WINDOW_STORAGE_KEY = 'securo.global-chat.window'

/** Gap kept between the window and the viewport's edges. */
export const WINDOW_MARGIN = 16

const PREFERRED_SIZE: Size = { width: 420, height: 640 }

/** The window's size: its preferred size, shrunk to fit a small viewport. */
export function floatingWindowSize(viewport: Size): Size {
  return {
    width: Math.max(0, Math.min(PREFERRED_SIZE.width, viewport.width - 2 * WINDOW_MARGIN)),
    height: Math.max(0, Math.min(PREFERRED_SIZE.height, viewport.height - 2 * WINDOW_MARGIN)),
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

export function readChatWindow(): ChatWindowState {
  try {
    const raw = JSON.parse(localStorage.getItem(CHAT_WINDOW_STORAGE_KEY) ?? 'null') as Partial<ChatWindowState> | null
    if (!raw || typeof raw !== 'object') return { mode: 'panel' }
    // Mode and spot are read apart: a docked window keeps its spot for the
    // next time it floats.
    const mode: ChatWindowMode = raw.mode === 'floating' ? 'floating' : 'panel'
    return isPoint(raw.position) ? { mode, position: raw.position } : { mode }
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
