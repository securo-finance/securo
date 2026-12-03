// @vitest-environment jsdom
import { describe, expect, it } from 'vitest'

import {
  CHAT_WINDOW_STORAGE_KEY,
  MIN_WINDOW_SIZE,
  WINDOW_MARGIN,
  clampToViewport,
  defaultWindowPosition,
  floatingWindowSize,
  readChatWindow,
  resizeWindow,
} from '@/lib/floating-chat-window'

const desktop = { width: 1440, height: 900 }

describe('floating chat window', () => {
  it('keeps its preferred size on a large screen and shrinks to fit a small one', () => {
    expect(floatingWindowSize(desktop)).toEqual({ width: 420, height: 640 })
    expect(floatingWindowSize({ width: 800, height: 500 })).toEqual({ width: 420, height: 500 - 2 * WINDOW_MARGIN })
  })

  it('opens in the bottom-right corner, inside the margin', () => {
    const size = floatingWindowSize(desktop)
    expect(defaultWindowPosition(size, desktop)).toEqual({
      x: desktop.width - size.width - WINDOW_MARGIN,
      y: desktop.height - size.height - WINDOW_MARGIN,
    })
  })

  it('never lets the window leave the screen, on any side', () => {
    const size = { width: 420, height: 640 }
    expect(clampToViewport({ x: -300, y: -50 }, size, desktop)).toEqual({ x: WINDOW_MARGIN, y: WINDOW_MARGIN })
    expect(clampToViewport({ x: 5000, y: 5000 }, size, desktop)).toEqual({
      x: desktop.width - size.width - WINDOW_MARGIN,
      y: desktop.height - size.height - WINDOW_MARGIN,
    })
    expect(clampToViewport({ x: 300, y: 120 }, size, desktop)).toEqual({ x: 300, y: 120 })
  })

  it('pulls a window saved on a wide screen back in when the screen shrinks', () => {
    const saved = { x: 1000, y: 240 }
    const narrow = { width: 1024, height: 700 }
    const size = floatingWindowSize(narrow)
    const placed = clampToViewport(saved, size, narrow)
    expect(placed.x + size.width).toBeLessThanOrEqual(narrow.width - WINDOW_MARGIN)
    expect(placed.y + size.height).toBeLessThanOrEqual(narrow.height - WINDOW_MARGIN)
  })
})

describe('resizing the floating chat window', () => {
  const start = { x: 500, y: 100, width: 420, height: 640 }

  it('keeps a size the person gave it, between the minimum and what fits', () => {
    expect(floatingWindowSize(desktop, { width: 700, height: 800 })).toEqual({ width: 700, height: 800 })
    expect(floatingWindowSize(desktop, { width: 100, height: 100 })).toEqual(MIN_WINDOW_SIZE)
    expect(floatingWindowSize(desktop, { width: 5000, height: 5000 })).toEqual({
      width: desktop.width - 2 * WINDOW_MARGIN, height: desktop.height - 2 * WINDOW_MARGIN,
    })
  })

  it('grows from the right and bottom, keeping the top-left corner', () => {
    expect(resizeWindow(start, 'se', 100, 50, desktop)).toEqual({ x: 500, y: 100, width: 520, height: 690 })
  })

  it('grows from the left and top, keeping the bottom-right corner', () => {
    expect(resizeWindow(start, 'nw', -100, -50, desktop)).toEqual({ x: 400, y: 50, width: 520, height: 690 })
  })

  it('moves only the dragged edge', () => {
    expect(resizeWindow(start, 'e', 80, 999, desktop)).toEqual({ ...start, width: 500 })
    expect(resizeWindow(start, 'n', 999, -40, desktop)).toEqual({ ...start, y: 60, height: 680 })
  })

  it('stops at the minimum size, with the opposite edge still in place', () => {
    const shrunk = resizeWindow(start, 'w', 1000, 0, desktop)
    expect(shrunk.width).toBe(MIN_WINDOW_SIZE.width)
    expect(shrunk.x + shrunk.width).toBe(start.x + start.width)
  })

  it('stops at the screen margin', () => {
    expect(resizeWindow(start, 'e', 5000, 0, desktop).x + resizeWindow(start, 'e', 5000, 0, desktop).width)
      .toBe(desktop.width - WINDOW_MARGIN)
    expect(resizeWindow(start, 'n', 0, -5000, desktop).y).toBe(WINDOW_MARGIN)
  })

  it('reads a saved size back, and ignores a broken one', () => {
    localStorage.setItem(CHAT_WINDOW_STORAGE_KEY, JSON.stringify({ mode: 'floating', size: { width: 600, height: 700 } }))
    expect(readChatWindow()).toEqual({ mode: 'floating', size: { width: 600, height: 700 } })
    localStorage.setItem(CHAT_WINDOW_STORAGE_KEY, JSON.stringify({ mode: 'floating', size: { width: 'big' } }))
    expect(readChatWindow()).toEqual({ mode: 'floating' })
  })
})
