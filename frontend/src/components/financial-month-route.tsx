import { useContext } from 'react'

import { FinancialMonthError } from '@/components/financial-month-error'
import { WorkspaceContext } from '@/contexts/workspace-context'

/**
 * Wraps the pages that ask the server for a month by its key (ADR 0094).
 * Without the rule's spans they would name one set of dates and total another.
 */
export function FinancialMonthRoute({ children }: { children: React.ReactNode }) {
  const context = useContext(WorkspaceContext)
  if (context?.financialMonthFailed) {
    return (
      <div className="p-6">
        <FinancialMonthError onRetry={() => context.retryFinancialMonth?.()} />
      </div>
    )
  }
  return <>{children}</>
}
