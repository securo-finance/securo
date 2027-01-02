import * as React from 'react'

import { cn } from '@/lib/utils'
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover'
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'

/**
 * An explanation behind a small "?" or "i" button. Hover and keyboard focus show it
 * as a tooltip, like any hint; a click, a tap, Enter or Space pin it open as a
 * popover, which a second click, a tap outside or Esc closes. A tooltip alone
 * never opens on touch (Radix ignores it on purpose), so on a phone the button
 * would do nothing.
 *
 * The child must be a button that accepts a ref and carries its own accessible
 * name. `className` sizes the explanation in both forms.
 */
function InfoTip({
  label,
  side,
  className,
  children,
}: {
  label: React.ReactNode
  side?: React.ComponentProps<typeof TooltipContent>['side']
  className?: string
  children: React.ReactElement
}) {
  const [pinned, setPinned] = React.useState(false)
  const [hinted, setHinted] = React.useState(false)
  // Closing the popover hands focus back to the button, which would reopen the
  // same text as a tooltip right away. Stay quiet until the pointer or focus leaves.
  const [quiet, setQuiet] = React.useState(false)
  // While quiet, Radix still counts the refocused button as hinted, so leaving it
  // drops that too; otherwise the hint would pop up the moment quiet ends. Out of
  // quiet, Radix decides when the hint closes, which lets the pointer cross from
  // the button into the hint's text without losing it.
  const settle = () => {
    if (quiet) setHinted(false)
    setQuiet(false)
  }

  return (
    <Popover
      open={pinned}
      onOpenChange={(open) => {
        setPinned(open)
        setHinted(false)
        if (!open) setQuiet(true)
      }}
    >
      <Tooltip open={hinted && !pinned && !quiet} onOpenChange={setHinted}>
        <TooltipTrigger asChild onPointerEnter={() => setQuiet(false)} onPointerLeave={settle} onBlur={settle}>
          <PopoverTrigger asChild>{children}</PopoverTrigger>
        </TooltipTrigger>
        <TooltipContent side={side} className={className}>
          {label}
        </TooltipContent>
      </Tooltip>
      <PopoverContent
        side={side}
        collisionPadding={8}
        // The tooltip's surface (components/ui/tooltip.tsx), so both forms read the same.
        className={cn(
          'bg-card text-foreground max-w-xs rounded-xl px-2.5 py-1.5 text-xs leading-snug shadow-[0_4px_12px_rgba(0,0,0,0.08)]',
          className,
        )}
      >
        {label}
      </PopoverContent>
    </Popover>
  )
}

/**
 * Classes for the small button inside an InfoTip: on a phone they center an
 * invisible 44 x 44 px tap area on it (docs/DESIGN.md, Touch targets) without
 * changing how it looks. From `sm` up the area goes away, so the pointer has to
 * reach the icon itself before the hint opens.
 */
const INFO_TIP_TAP_AREA =
  "relative after:absolute after:left-1/2 after:top-1/2 after:size-11 after:-translate-1/2 after:content-[''] sm:after:hidden"

export { InfoTip, INFO_TIP_TAP_AREA }
