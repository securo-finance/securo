import { describe, expect, it } from 'vitest'

import {
  WINDOW_MARGIN,
  clampToViewport,
  defaultWindowPosition,
  floatingWindowSize,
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
