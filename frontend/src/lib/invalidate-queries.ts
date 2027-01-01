import type { QueryClient } from '@tanstack/react-query'

import { pluginItemId } from '@/lib/library'

// Invalidate every "money view" query that can reflect the outcome of a
// financial mutation — transaction list, dashboard summary/totals/charts,
// account balances (sidebar + accounts page), budget comparison, and any
// open drill-down overlay. Call this from every mutation that creates/
// updates/deletes a transaction, transfer, or anything that shifts account
// balances. Pages that also need to refresh entity-specific lists
// (payees, connections, etc.) should invalidate those keys
// on top of this call.
export function invalidateCategoryQueries(queryClient: QueryClient) {
  queryClient.invalidateQueries({ queryKey: ['categories'] })
  // Both key families are currently used across the frontend. Invalidate both
  // until callers have been migrated to a single convention.
  queryClient.invalidateQueries({ queryKey: ['categoryGroups'] })
  queryClient.invalidateQueries({ queryKey: ['category-groups'] })
}

export function invalidateFinancialQueries(queryClient: QueryClient) {
  queryClient.invalidateQueries({ queryKey: ['transactions'] })
  queryClient.invalidateQueries({ queryKey: ['dashboard'] })
  queryClient.invalidateQueries({ queryKey: ['accounts'] })
  queryClient.invalidateQueries({ queryKey: ['budgets'] })
  queryClient.invalidateQueries({ queryKey: ['groups'] })
  queryClient.invalidateQueries({ queryKey: ['reports'] })
  queryClient.invalidateQueries({ queryKey: ['goals'] })
  queryClient.invalidateQueries({ queryKey: ['drill-down'] })
  queryClient.invalidateQueries({ queryKey: ['goals'] })
  // Recurring price history is derived from linked transaction rows, so a
  // financial mutation must refresh both consumers. The series list itself is
  // not derived from transaction evidence: invalidating ['recurring'] here
  // refetched every schedule on every transaction change. Explicit recurring
  // create/update/delete/generate callbacks still invalidate the whole family.
  queryClient.invalidateQueries({ queryKey: ['recurring', 'recent-price-changes'] })
  queryClient.invalidateQueries({ queryKey: ['recurring', 'price-history'] })
  queryClient.invalidateQueries({ queryKey: ['card-recurring'] })
  // A holding's payouts read their date and whether they were received from
  // the credits behind them, so editing, posting or deleting a credit
  // changes them, and with them each holding's total return and performance.
  queryClient.invalidateQueries({ queryKey: ['asset-incomes'] })
  queryClient.invalidateQueries({ queryKey: ['asset-income-links'] })
  queryClient.invalidateQueries({ queryKey: ['assets'] })
  queryClient.invalidateQueries({ queryKey: ['asset-performance'] })
}

// What one plugin's code has drawn, as reports and on the dashboard. Its
// release changed, or its widget is to be tried again.
export function invalidatePluginViews(queryClient: QueryClient, pluginId: string) {
  return queryClient.invalidateQueries({
    predicate: ({ queryKey }) => queryKey[1] === 'plugin' && String(queryKey[2]).startsWith(pluginItemId(pluginId, '')),
  })
}

// The views whose figures depend on the financial month rule (ADR 0105). A
// request still out is cancelled first: one with nothing cached yet would be
// reused by the invalidation and answer for the old dates. Only these views,
// so that an unrelated fetch someone is awaiting is left to finish.
export async function refetchFinancialMonthQueries(queryClient: QueryClient) {
  const roots: unknown[] = ['transactions', 'dashboard', 'accounts', 'budgets', 'reports', 'goals', 'drill-down']
  const views = { predicate: (query: { queryKey: readonly unknown[] }) => roots.includes(query.queryKey[0]) }
  await queryClient.cancelQueries(views)
  await queryClient.invalidateQueries(views)
}

// A bank sync (native, plugin or a new connection) can change its connections,
// the money views and the investment side: holdings, their values and, once
// trades are mirrored, each holding's trade ledger and the Performance tab
// built from it. A new connection also takes a place in the account's usage
// limits (ADR 0049). Refresh all of them so nothing waits for staleTime or a reload.
export function invalidateSyncedRecords(queryClient: QueryClient) {
  invalidateFinancialQueries(queryClient)
  for (const key of [
    'connections',
    'quotas',
    'assets',
    'asset-groups',
    'asset-values',
    'asset-trend',
    'asset-transactions',
    'portfolio-trend',
    'asset-performance',
    'holding-trade-import',
    'import-logs',
  ]) {
    queryClient.invalidateQueries({ queryKey: [key] })
  }
}
