import type { MouseEvent } from 'react'
import { useLongPress } from '@/hooks/use-long-press'

/**
 * Selecting a phone card: a hold selects it, and while a selection is under way
 * a tap anywhere on it toggles it. Spread `cardProps` on the card.
 */
export function useCardSelection({ selectable, selected, selecting, onToggle }: {
  selectable: boolean
  selected: boolean
  selecting: boolean
  onToggle: (shiftKey: boolean) => void
}) {
  // With Shift the list selects the whole range from the last one.
  const toggle = selectable ? (shiftKey = false) => onToggle(shiftKey) : undefined
  const { takeClick, ...longPress } = useLongPress(
    // A selected row arms no hold: the finger lifting is a tap, which takes it out.
    toggle && !selected ? toggle : undefined,
  )
  const cardProps = {
    ...longPress,
    onClickCapture: (event: MouseEvent) => {
      if (!event.currentTarget.contains(event.target as Node)) return
      const held = takeClick(event)
      if (!held && !selecting) return
      // During a selection every tap on the card is the same one, whatever it lands on.
      event.preventDefault()
      event.stopPropagation()
      if (!held) toggle?.(event.shiftKey)
    },
  }
  return { toggle, cardProps }
}
