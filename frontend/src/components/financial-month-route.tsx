import { useContext } from 'react'

import { FinancialMonthError } from '@/components/financial-month-error'
import { WorkspaceContext } from '@/contexts/workspace-context'
import { useFinancialMonth } from '@/hooks/use-financial-month'

/**
 * Wraps the pages that ask the server for a month by its key (ADR 0094).
 * Without the rule's spans they would name one set of dates and total another.
 */
export function FinancialMonthRoute({ children }: { children: React.ReactNode }) {
  const context = useContext(WorkspaceContext)
  const { isDefault, ready } = useFinancialMonth()
  // Until the spans arrive the dates are calendar months, and until the
  // timezone does "today" may be the wrong one. Anything clicked meanwhile
  // would keep them.
  if (context?.isLoading || (!isDefault && !ready && !context?.financialMonthFailed)) {
    return (
      <div className="flex items-center justify-center min-h-screen">
        <div className="animate-spin rounded-full h-8 w-8 border-b-2 border-primary" />
      </div>
    )
  }
  if (context?.financialMonthFailed) {
    return (
      <div className="p-6">
        <FinancialMonthError onRetry={() => context.retryFinancialMonth?.()} />
      </div>
    )
  }
  return <>{children}</>
}
