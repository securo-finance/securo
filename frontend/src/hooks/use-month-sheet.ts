import { useQuery } from '@tanstack/react-query'

import type { DashboardScope } from '@/components/dashboard-widgets'
import { dashboard } from '@/lib/api'

/** The month behind the balance card's detailed view. */
export function useMonthSheet(scope: Pick<DashboardScope, 'month' | 'activeAccountIds'>, enabled: boolean) {
  return useQuery({
    queryKey: ['dashboard', 'month-sheet', scope.month, scope.activeAccountIds],
    queryFn: () => dashboard.monthSheet(`${scope.month}-01`, scope.activeAccountIds ?? undefined),
    enabled,
  })
}
