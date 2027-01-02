import { useEffect, useRef, useState, type ReactNode } from 'react'
import { MonthStepper } from '@/components/month-stepper'
import { MobileSecondaryMenu, type TransactionsPageActionsProps } from '@/components/transactions-page-actions'
import { cn } from '@/lib/utils'

/**
 * The top of the Transactions page on a phone: month and menu, then search,
 * filters and add, then the totals. It stays fixed, and only the list scrolls
 * under it, unless the screen is too short for that.
 */
export function MobileTransactionsHeader({
  title,
  month,
  actions,
  filterBar,
  summary,
}: {
  title: string
  month: TransactionsPageActionsProps['month']
  actions: TransactionsPageActionsProps
  filterBar: ReactNode
  summary: ReactNode
}) {
  const ref = useRef<HTMLDivElement>(null)
  const [stuck, setStuck] = useState(false)

  // The line and shadow show only once the list is passing behind.
  useEffect(() => {
    const update = () => {
      const header = ref.current
      if (!header) return
      // Where it sticks, under the app bar: a rem, so it follows the font size.
      const stickyTop = parseFloat(getComputedStyle(header).top) || 0
      setStuck(window.scrollY > 0 && header.getBoundingClientRect().top <= stickyTop)
    }
    update()
    window.addEventListener('scroll', update, { passive: true })
    return () => window.removeEventListener('scroll', update)
  }, [])

  return (
    <div
      ref={ref}
      data-top-bar
      className={cn(
        // Bleeds over the page padding, so no row shows beside or above it.
        '-mx-4 -mt-5 bg-background px-4 pt-2 pb-2.5 sm:-mx-6 sm:px-6',
        // Fixed only on a screen tall enough to leave room for the list.
        '[@media(min-height:30rem)]:sticky [@media(min-height:30rem)]:top-14 [@media(min-height:30rem)]:z-30',
        stuck && '[@media(min-height:30rem)]:shadow-[0_1px_0_var(--border),0_3px_6px_color-mix(in_srgb,var(--foreground)_10%,transparent)]',
      )}
    >
      <h1 className="sr-only">{title}</h1>
      <div className="mb-2 flex items-center justify-between gap-2">
        <MonthStepper {...month} longLabel />
        <MobileSecondaryMenu
          {...actions}
          className="relative shrink-0 rounded-[11px] bg-card text-foreground/85 [&_svg:not([class*='size-'])]:size-[18px] after:absolute after:-inset-y-[5px] after:-start-[9px] after:-end-px"
        />
      </div>
      {filterBar}
      {summary}
    </div>
  )
}
