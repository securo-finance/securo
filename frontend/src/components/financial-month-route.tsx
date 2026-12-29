import { useContext, useState } from 'react'

import { FinancialMonthError } from '@/components/financial-month-error'
import { WorkspaceContext } from '@/contexts/workspace-context'
import { useFinancialMonth } from '@/hooks/use-financial-month'

/**
 * Wraps the pages that ask the server for a month by its key (ADR 0105).
 * Without the rule's spans they would name one set of dates and total another.
 */
export function FinancialMonthRoute({ children }: { children: React.ReactNode }) {
  const context = useContext(WorkspaceContext)
  const { isDefault, ready } = useFinancialMonth()
  // Until the spans arrive the dates are calendar months, and until the
  // timezone does "today" may be the wrong one. Anything clicked meanwhile
  // would keep them.
  const pending = !!context?.financialMonthPending
  const failed = !!context?.financialMonthFailed
  const waiting = !!context?.isLoading || (!isDefault && !ready && !pending && !failed)
  // Once the page has been shown it is only hidden or blocked: unmounting it
  // would lose what is being typed.
  const [shown, setShown] = useState(false)
  if (!shown && !waiting && !failed) setShown(true)
  if (context?.isLoading || (waiting && !shown)) {
    return (
      <div className="flex items-center justify-center min-h-screen">
        <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-primary" />
      </div>
    )
  }
  // A rule changed, or a timezone still unknown, while the page is open blocks
  // it in place, so that an unsaved edit survives the wait. The wrapper stays either way: adding it
  // only now would remount the page.
  const blocked = pending || waiting
  return (
    <>
      {failed && (
        <div className="p-6">
          <FinancialMonthError onRetry={() => context?.retryFinancialMonth?.()} />
        </div>
      )}
      <div className={failed ? 'hidden' : 'contents'} inert={blocked || failed}>
        {shown || !failed ? children : null}
      </div>
      {blocked && !failed && (
        <div className="fixed inset-0 z-40 flex items-center justify-center bg-background/60">
          <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-primary" />
        </div>
      )}
    </>
  )
}
