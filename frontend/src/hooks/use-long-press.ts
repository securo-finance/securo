import { useEffect, useRef, type MouseEvent, type PointerEvent } from 'react'

const HOLD_MS = 450
/** A finger that travels further than this is scrolling or dragging. */
const SLOP_PX = 10

/**
 * Press and hold with a finger or a pen; a mouse has its own controls. Fires
 * once per gesture, and takes the click that may end it, so that releasing the
 * finger does not also act. Spread the handlers on the element to hold.
 */
export function useLongPress(onLongPress: (() => void) | undefined) {
  const timer = useRef<number | undefined>(undefined)
  const press = useRef({ x: 0, y: 0, touch: false, held: false })
  const cancel = () => window.clearTimeout(timer.current)
  useEffect(() => cancel, [])

  return {
    onPointerDown: (event: PointerEvent) => {
      cancel()
      const touch = event.pointerType !== 'mouse'
      press.current = { x: event.clientX, y: event.clientY, touch, held: false }
      // Events from a portal (a popover's content) bubble here too.
      const inside = event.currentTarget.contains(event.target as Node)
      if (!onLongPress || !touch || !event.isPrimary || !inside) return
      timer.current = window.setTimeout(() => {
        press.current.held = true
        navigator.vibrate?.(15)
        onLongPress()
      }, HOLD_MS)
    },
    onPointerMove: (event: PointerEvent) => {
      if (Math.hypot(event.clientX - press.current.x, event.clientY - press.current.y) > SLOP_PX) cancel()
    },
    onPointerUp: cancel,
    onPointerCancel: cancel,
    onPointerLeave: cancel,
    // A held finger also asks for the system menu.
    onContextMenu: (event: MouseEvent) => {
      // The hold that selects takes the handler away while the finger is still
      // down, so a press that has fired keeps the menu off too.
      if (press.current.touch && (onLongPress || press.current.held)) event.preventDefault()
    },
    /** True once for the click that ends a held press; a keyboard click is never it. */
    takeClick: (event: MouseEvent) => {
      const held = press.current.held && event.detail !== 0
      press.current.held = false
      return held
    },
  }
}
