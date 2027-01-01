import { useState, useEffect, useLayoutEffect, useEffectEvent, useMemo, useRef, useContext, type ReactNode } from 'react'
import { getAccountLabel, getAccountName, hasFxEstimate, sortAccountsByAbsoluteBalance, sumAccountBalances } from '@/lib/account-utils'
import { goalRemainingAmount, isDebtCleared, isDebtPayoffGoal } from '@/lib/goal-debt'
import { cn } from '@/lib/utils'
import { shiftMonth, monthRange } from '@/lib/month-utils'
import { useFinancialMonth } from '@/hooks/use-financial-month'
import { coversKey, addDays, daysBetween } from '@/lib/financial-month'
import { useTranslation } from 'react-i18next'
import { useDisplayLocale, useDateLocale } from '@/hooks/use-display-locale'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { admin, dashboard, transactions, budgets, categories as categoriesApi, categoryGroups as categoryGroupsApi, accounts as accountsApi, goals as goalsApi, groups as groupsApi, payees as payeesApi, rules as rulesApi } from '@/lib/api'
import { invalidateFinancialQueries } from '@/lib/invalidate-queries'
import { toast } from 'sonner'
import { Skeleton } from '@/components/ui/skeleton'
import { Button } from '@/components/ui/button'
import { ProjectedTransactionBadge } from '@/components/projected-transaction-badge'
import { PaybackBadge } from '@/components/payback-badge'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { Popover, PopoverTrigger, PopoverContent } from '@/components/ui/popover'
import { Tooltip, TooltipTrigger, TooltipContent } from '@/components/ui/tooltip'
import { InfoTip, INFO_TIP_TAP_AREA } from '@/components/ui/info-tip'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import {
  ComposedChart,
  Area,
  Line,
  XAxis,
  YAxis,
  Tooltip as RechartsTooltip,
  DefaultTooltipContent,
  ResponsiveContainer,
} from 'recharts'
import { Check, CheckCircle2, CalendarIcon, ChevronDown, Clock, Paperclip, Plus, RotateCcw, ArrowUpDown, HelpCircle, EyeClosed, AlertCircle, LayoutDashboard } from 'lucide-react'
import { Link, useNavigate, useSearchParams } from 'react-router-dom'
import { PageHeader } from '@/components/page-header'
import { GettingStartedCard } from '@/components/getting-started-card'
import { MonthStepper } from '@/components/month-stepper'
import { PageRefreshButton } from '@/components/page-refresh-button'
import { BudgetSpendingProgress } from '@/components/budget-spending-progress'
import { CategoryIcon } from '@/components/category-icon'
import { CategorySplitBadge, TransactionCategoryIcon } from '@/components/category-lines-display'
import { isSplitByCategory, projectedSplitSource } from '@/lib/category-lines'
import { AccountIcon } from '@/components/account-icon'
import { TransactionDrillDown, type DrillDownFilter } from '@/components/transaction-drill-down'
import { TransactionDialog, type SaveAction, type TransactionSavePayload } from '@/components/transaction-dialog'
import { extractApiError } from '@/lib/api-errors'
import { TransactionCalendarView } from '@/components/transaction-calendar-view'
import { TransactionsViewSwitcher, type TransactionsViewMode } from '@/components/transactions-view-switcher'
import { RuleDialog, type RuleDialogInitialData } from '@/components/rule-dialog'
import { usePrivacyMode } from '@/hooks/use-privacy-mode'
import { useIsMobile } from '@/hooks/use-mobile'
import { useAuth } from '@/contexts/auth-context'
import { WorkspaceContext, useHasModule } from '@/contexts/workspace-context'
import { useCollectionFilter } from '@/contexts/collection-filter-context'
import type { Rule, Transaction, TransactionApplyScope } from '@/types'
import { formatCompactCurrency, formatCurrency, formatOutflow, formatPercent, ltrAmount } from '@/lib/format'
import { shouldShowPendingBadge } from '@/lib/transaction-status'
import { readCalendarDateBasis } from '@/lib/transaction-calendar'
import { listDate } from '@/lib/list-date'
import { ReportingDateBadge } from '@/components/reporting-date-badge'
import { WidgetGrid } from '@/components/widget-grid'
import {
  AgingWidget,
  AssistantWidget,
  CardSubscriptionsWidget,
  CreditCardsWidget,
  InvoicesDueWidget,
  PluginWidget,
  FlaggedWidget,
  InvoiceTotalsWidget,
  MonthResultWidget,
  RecurringRevenueWidget,
  SpendingDistributionWidget,
  SpendingPaceWidget,
  UpcomingWidget,
  type DashboardScope,
} from '@/components/dashboard-widgets'
import { MonthSheetDetail, MonthSheetStory } from '@/components/month-sheet'
import { DASHBOARD_WIDGETS, type WidgetEntry } from '@/lib/library'
import { useMonthSheet } from '@/hooks/use-month-sheet'
import { useLayout } from '@/hooks/use-layout'
import { usePluginWidgets } from '@/hooks/use-plugin-reports'
import { useEntryAvailability } from '@/hooks/use-entry-availability'
import { useLibrary } from '@/contexts/library-context'

function formatDate(dateStr: string, locale = 'pt-BR') {
  return new Date(dateStr + 'T00:00:00').toLocaleDateString(locale)
}

function parseHashtags(notes: string | null): string[] {
  if (!notes) return []
  const matches = notes.match(/#[\w\u00C0-\u017E-]+/g)
  return matches ?? []
}

const MONTH_REGEX = /^\d{4}-\d{2}$/
const MONTH_STRING_LENGTH = 7
const COMPARISON_MONTH_PARAM = 'comparison_month'
const EMPTY_COMPARISON_MONTHS: string[] = []

function parseMonthFromParams(params: URLSearchParams): string | null {
  const monthParam = params.get('month')
  if (monthParam && MONTH_REGEX.test(monthParam)) {
    return monthParam
  }

  const fromParam = params.get('from')
  if (fromParam && fromParam.length >= MONTH_STRING_LENGTH) {
    const parsedMonth = fromParam.substring(0, MONTH_STRING_LENGTH)
    if (MONTH_REGEX.test(parsedMonth)) {
      return parsedMonth
    }
  }

  return null
}

function normalizeComparisonMonths(months: string[], availableMonths: string[], viewedMonth: string): string[] {
  const available = new Set(availableMonths)
  return [...new Set(months)]
    .filter((month) => MONTH_REGEX.test(month) && month < viewedMonth && available.has(month))
    .sort()
    .slice(-24)
}

function defaultComparisonMonths(availableMonths: string[], viewedMonth: string): string[] {
  const firstMonth = shiftMonth(viewedMonth, -12)
  return availableMonths
    .filter((month) => MONTH_REGEX.test(month) && month >= firstMonth && month < viewedMonth)
    .sort()
}


// Storage can be blocked: a choice then lasts only for the visit.
function readStored(key: string): string | null {
  try {
    return localStorage.getItem(key)
  } catch {
    return null
  }
}

function writeStored(key: string, value: string) {
  try {
    localStorage.setItem(key, value)
  } catch {
    // See readStored.
  }
}

export default function DashboardPage() {
  const { t, i18n } = useTranslation()
  const navigate = useNavigate()
  const { mask, privacyMode, MASK } = usePrivacyMode()
  const isMobile = useIsMobile()
  const { user } = useAuth()
  const userCurrency = user?.preferences?.currency_display ?? 'USD'
  const displayName = user?.preferences?.display_name || ''
  const locale = useDisplayLocale()
  const dateLocale = useDateLocale()
  // The installed plugins' widgets join Securo's own (ADR 0034).
  const { entries: pluginWidgets, off: pluginsOff } = usePluginWidgets()
  const dashboardLayout = useLayout('dashboard', pluginWidgets, pluginsOff)
  const { openLibrary } = useLibrary()
  const [editing, setEditing] = useState(false)
  // A widget this workspace can't run (invoices in a Personal one, the agent
  // with agents off) isn't drawn, but stays in the saved arrangement.
  const unavailable = useEntryAvailability()
  const availableWidgets: WidgetEntry[] = [
    ...DASHBOARD_WIDGETS.filter((entry) => unavailable(entry) === null),
    ...(pluginWidgets ?? []),
  ]
  const availableIds = new Set(availableWidgets.map((entry) => entry.id))
  const gridItems = dashboardLayout.items.filter((item) => availableIds.has(item.id))
  const keptItems = dashboardLayout.items.filter((item) => !availableIds.has(item.id))
  // A widget that isn't on the dashboard doesn't load its data.
  const shows = (id: string) => dashboardLayout.ready && dashboardLayout.ids.includes(id)
  // A module off the workspace's list answers 404, so its reads are skipped.
  const hasModule = useHasModule()

  const greeting = (() => {
    const hour = new Date().getHours()
    const key = hour < 12 ? 'greetingMorning' : hour < 18 ? 'greetingAfternoon' : 'greetingEvening'
    const base = t(`dashboard.${key}`)
    return displayName ? `${base}, ${displayName}` : base
  })()
  const financialMonth = useFinancialMonth()
  const [searchParams, setSearchParams] = useSearchParams()
  // Null follows the current financial month, which is only known once the
  // workspace has loaded.
  const [chosenMonth, setSelectedMonth] = useState<string | null>(() => parseMonthFromParams(searchParams))
  // A link to a month outside the spans would show one set of dates and total another.
  const selectedMonth = chosenMonth && (financialMonth.isDefault || coversKey(financialMonth.table, chosenMonth))
    ? chosenMonth
    : financialMonth.currentKey
  const [drillDown, setDrillDown] = useState<DrillDownFilter | null>(null)
  // An open panel holds the dates and title of the rule it was opened under.
  const ruleKey = JSON.stringify(financialMonth.rule)
  const [drillDownRule, setDrillDownRule] = useState(ruleKey)
  const [rulePanelCloses, setRulePanelCloses] = useState(0)
  if (ruleKey !== drillDownRule) {
    setDrillDownRule(ruleKey)
    if (drillDown?.from) {
      setDrillDown(null)
      setRulePanelCloses((n) => n + 1)
    }
  }
  // Transactions section view, mirroring the transactions page: the choice
  // lives in the URL so the section can be refreshed, bookmarked or shared.
  const [txViewMode, setTxViewMode] = useState<TransactionsViewMode>(() => (
    searchParams.get('view') === 'calendar' ? 'calendar' : 'list'
  ))
  const [calendarSelectedDate, setCalendarSelectedDate] = useState<string>(() => searchParams.get('day') ?? '')
  const [calendarDateBasis, setCalendarDateBasis] = useState(readCalendarDateBasis)

  const prevSearchRef = useRef<string | null>(null)
  const searchParamsRef = useRef(searchParams)
  searchParamsRef.current = searchParams

  // Sync state from URL when navigating (e.g. back/forward button)
  useEffect(() => {
    const search = searchParams.toString()
    if (prevSearchRef.current === search) return
    const isInitial = prevSearchRef.current === null
    prevSearchRef.current = search

    const parsedMonth = parseMonthFromParams(searchParams)
    if (parsedMonth) {
      setSelectedMonth(parsedMonth)
    } else if (!isInitial) {
      setSelectedMonth(null)
    }
    setTxViewMode(searchParams.get('view') === 'calendar' ? 'calendar' : 'list')
    setCalendarSelectedDate(searchParams.get('day') ?? '')
  }, [searchParams])

  // Sync selectedMonth and the transactions view back to URL
  useEffect(() => {
    const params = new URLSearchParams(searchParamsRef.current.toString())
    if (chosenMonth || (financialMonth.ready && financialMonth.timeZoneKnown)) {
      params.set('month', selectedMonth)
      params.delete('from')
      params.delete('to')
    }

    if (txViewMode === 'calendar') {
      params.set('view', 'calendar')
      if (calendarSelectedDate) params.set('day', calendarSelectedDate)
      else params.delete('day')
    } else {
      params.delete('view')
      params.delete('day')
    }

    setSearchParams(params, { replace: true })
  }, [chosenMonth, selectedMonth, financialMonth.ready, financialMonth.timeZoneKnown, txViewMode, calendarSelectedDate, setSearchParams])
  const [editingTx, setEditingTx] = useState<Transaction | null>(null)
  // Snapshot of the drill-down rows for "Save & next", so rows a save removes don't shift "next".
  const [editQueue, setEditQueue] = useState<Transaction[]>([])
  const nextInQueue = (id: string) => {
    const index = editQueue.findIndex((tx) => tx.id === id)
    return index >= 0 ? editQueue[index + 1] ?? null : null
  }
  const [dialogOpen, setDialogOpen] = useState(false)
  const editorReturnFocus = useRef<HTMLButtonElement | null>(null)
  const [createRuleOpen, setCreateRuleOpen] = useState(false)
  const [createRuleInitialData, setCreateRuleInitialData] = useState<RuleDialogInitialData | undefined>(undefined)
  const queryClient = useQueryClient()
  const [comparisonPickerOpen, setComparisonPickerOpen] = useState(false)
  const [hoveredDay, setHoveredDay] = useState<number | null>(null)
  const { from: monthStart } = monthRange(selectedMonth)
  const monthParam = monthStart
  // What the dashboard covers: the financial month (ADR 0105). Only the
  // transaction calendar keeps the calendar month (`monthStart`).
  const { from: spanStart, to: spanEnd } = financialMonth.range(selectedMonth)
  const spanDays = daysBetween(spanStart, spanEnd) + 1
  // The balance chart numbers days from the start of the span.
  const dateOfDay = (day: number) => addDays(spanStart, day - 1)
  const uiLocale = i18n.resolvedLanguage ?? i18n.language
  const monthLabelStr = financialMonth.label(selectedMonth, uiLocale)

  // Active Collection filter (issue #105): scope dashboard cards to its
  // accounts. undefined when "All accounts".
  const { activeAccountIds, activeWalletIds } = useCollectionFilter()
  const acctIds = activeAccountIds ?? undefined
  const walletIds = activeWalletIds ?? undefined
  // A wallet-only collection (active, but with zero accounts) has no account
  // data — skip the account-only cards so they render empty instead of
  // silently falling back to "all accounts".
  const noAccounts = activeAccountIds !== null && activeAccountIds.length === 0

  const { data: comparisonMonthOptions, isLoading: comparisonMonthsLoading } = useQuery({
    queryKey: ['dashboard', 'balance-history-months', activeAccountIds],
    queryFn: () => dashboard.balanceHistoryMonths(acctIds),
    enabled: !noAccounts && shows('balance-flow'),
    staleTime: 60_000,
  })
  const availableComparisonMonths = comparisonMonthOptions ?? EMPTY_COMPARISON_MONTHS
  const defaultMonths = useMemo(
    () => defaultComparisonMonths(availableComparisonMonths, selectedMonth),
    [availableComparisonMonths, selectedMonth],
  )
  const requestedComparisonMonths = useMemo(
    () => searchParams.getAll(COMPARISON_MONTH_PARAM),
    [searchParams],
  )
  const validComparisonMonths = useMemo(
    () => normalizeComparisonMonths(
      requestedComparisonMonths,
      availableComparisonMonths,
      selectedMonth,
    ),
    [requestedComparisonMonths, availableComparisonMonths, selectedMonth],
  )
  // With no months in the URL the server picks the same default (the months
  // with data among the previous 12), so the chart is asked for at once
  // instead of after the list of months.
  const defaultComparison = requestedComparisonMonths.length === 0

  useEffect(() => {
    // Only prune once the options have loaded; a failed request must not drop a shared selection.
    if (comparisonMonthsLoading || !comparisonMonthOptions || requestedComparisonMonths.length === 0) return
    // After navigation the URL is ahead of selectedMonth for one render; validate against the month it asks for.
    const urlMonth = parseMonthFromParams(searchParams)
    if (urlMonth && urlMonth !== selectedMonth) return
    if (
      requestedComparisonMonths.length === validComparisonMonths.length &&
      requestedComparisonMonths.every((month, index) => month === validComparisonMonths[index])
    ) return

    const params = new URLSearchParams(searchParams.toString())
    params.delete(COMPARISON_MONTH_PARAM)
    validComparisonMonths.forEach((month) => params.append(COMPARISON_MONTH_PARAM, month))
    setSearchParams(params, { replace: true })
  }, [
    comparisonMonthsLoading,
    comparisonMonthOptions,
    requestedComparisonMonths,
    validComparisonMonths,
    selectedMonth,
    searchParams,
    setSearchParams,
  ])

  const toggleComparisonMonth = (month: string, checked: boolean) => {
    const nextMonths = checked
      ? [...comparisonMonths, month]
      : comparisonMonths.filter((selected) => selected !== month)
    if (nextMonths.length === 0 || nextMonths.length > 24) return

    const params = new URLSearchParams(searchParams.toString())
    params.delete(COMPARISON_MONTH_PARAM)
    const orderedMonths = [...new Set(nextMonths)].sort()
    orderedMonths.forEach((selected) => {
      params.append(COMPARISON_MONTH_PARAM, selected)
    })
    setSearchParams(params)
  }

  // The balance card's detailed view and how it counts card purchases, both
  // remembered on this device. Without a choice, the instance's mode applies.
  const [overviewDetailed, setOverviewDetailed] = useState(() => readStored('securo.dashboard.overviewDetailed') === 'true')
  const [overviewMode, setOverviewMode] = useState<'cash' | 'accrual' | undefined>(() => {
    const stored = readStored('securo.dashboard.overviewMode')
    return stored === 'cash' || stored === 'accrual' ? stored : undefined
  })
  const showDetail = overviewDetailed && !noAccounts && shows('overview')
  const { data: instanceMode } = useQuery({
    queryKey: ['admin', 'accounting-mode'],
    queryFn: () => admin.accountingMode(),
    staleTime: 5 * 60 * 1000,
    enabled: showDetail,
  })
  const { data: monthSheet, isLoading: monthSheetLoading } = useMonthSheet({ month: selectedMonth, activeAccountIds }, showDetail)
  const accountingMode = showDetail ? overviewMode : undefined
  const isAccrual = (accountingMode ?? instanceMode?.mode) === 'accrual'
  const toggleOverviewDetail = () => {
    setOverviewDetailed(!overviewDetailed)
    writeStored('securo.dashboard.overviewDetailed', String(!overviewDetailed))
  }
  const changeOverviewMode = (accrual: boolean) => {
    const next = accrual ? 'accrual' : 'cash'
    setOverviewMode(next)
    writeStored('securo.dashboard.overviewMode', next)
  }

  const { data: summary, isLoading: summaryLoading, isFetching: summaryFetching, isError: summaryError, refetch: refetchSummary } = useQuery({
    queryKey: ['dashboard', 'summary', selectedMonth, activeAccountIds, activeWalletIds, accountingMode],
    queryFn: () => dashboard.summary(monthParam, undefined, acctIds, walletIds, accountingMode),
    // Switching how cards count keeps the figures on screen until the new ones
    // arrive: skeletons would move the switch from under the pointer.
    placeholderData: (previous, query) => {
      const key = query?.queryKey
      return key && JSON.stringify(key.slice(2, 5)) === JSON.stringify([selectedMonth, activeAccountIds, activeWalletIds])
        ? previous
        : undefined
    },
    enabled: shows('overview') || shows('uncategorized'),
  })

  const { data: spending, isLoading: spendingLoading } = useQuery({
    queryKey: ['dashboard', 'spending', selectedMonth, activeAccountIds],
    queryFn: () => dashboard.spendingByCategory(monthParam, acctIds),
    enabled: !noAccounts && shows('spending-by-category'),
  })


  // The balance chart always counts rows linked by reimbursements for the
  // user's share only. The switch to show the gross balance is not offered
  // in the interface; it may come back later as a setting.
  const requestedMonths = validComparisonMonths.length > 0 ? validComparisonMonths : defaultMonths
  const { data: balanceHistory, isLoading: balanceHistoryLoading } = useQuery({
    queryKey: [
      'dashboard', 'balance-history', selectedMonth, activeAccountIds,
      defaultComparison ? 'default' : requestedMonths,
    ],
    queryFn: () => dashboard.balanceHistory(
      monthParam,
      acctIds,
      !defaultComparison && requestedMonths.length > 0
        ? requestedMonths.map((value) => `${value}-01`)
        : undefined,
      true,
    ),
    enabled: !noAccounts && (defaultComparison || !comparisonMonthsLoading) && shows('balance-flow'),
  })
  // What the chart compares to. By default, the months the server used, so
  // the line drawn always matches the data it came with (a list of months
  // read later may already count a newer month); the local default only
  // stands in before the chart answers.
  const comparisonMonths = defaultComparison
    ? balanceHistory?.comparison_months ?? requestedMonths
    : requestedMonths

  const { data: currentMonthTxs, isLoading: currentTxLoading } = useQuery({
    queryKey: ['transactions', 'cumulative', selectedMonth, spanStart, spanEnd, activeAccountIds],
    queryFn: () => transactions.list({
      from: spanStart,
      to: spanEnd,
      limit: 500,
      exclude_transfers: true,
      // A row marked hidden from the dashboard still counts in every total;
      // it only leaves this list (#2056).
      exclude_hidden_from_dashboard: true,
      account_ids: acctIds,
    }),
    enabled: financialMonth.ready && !noAccounts && shows('transactions'),
  })

  // Same month grid the transactions page renders, scoped to the active
  // collection's accounts. Only fetched while the calendar is on screen.
  const calendarAccountIds = acctIds && acctIds.length > 0 ? acctIds : undefined
  const { data: calendarData, isLoading: calendarLoading } = useQuery({
    queryKey: ['transactions', 'calendar', selectedMonth, activeAccountIds, calendarDateBasis],
    enabled: txViewMode === 'calendar' && !noAccounts && shows('transactions'),
    queryFn: () => transactions.calendar({
      month: monthStart,
      account_ids: calendarAccountIds,
      date_basis: calendarDateBasis,
    }),
  })

  // Resolve group_id → name for the badge on split transactions.
  const { data: allGroups } = useQuery({
    queryKey: ['groups', 'all'],
    queryFn: () => groupsApi.list(true),
    staleTime: 60_000,
    enabled: hasModule('split_groups'),
  })
  const groupNameById = useMemo(() => {
    const map = new Map<string, string>()
    for (const g of allGroups ?? []) map.set(g.id, g.name)
    return map
  }, [allGroups])

  const { data: projectedTxs, isLoading: projectedTxLoading } = useQuery({
    queryKey: ['dashboard', 'projected-transactions', selectedMonth],
    queryFn: () => dashboard.projectedTransactions({ month: monthParam }),
    enabled: shows('transactions'),
  })

  const { data: budgetComparison } = useQuery({
    queryKey: ['budgets', 'comparison', selectedMonth],
    queryFn: () => budgets.comparison(monthParam),
    enabled: shows('spending-by-category') && hasModule('budgets'),
  })

  const { data: categoriesList } = useQuery({
    queryKey: ['categories'],
    queryFn: categoriesApi.list,
  })

  const { data: categoryGroupsList } = useQuery({
    queryKey: ['categoryGroups'],
    queryFn: categoryGroupsApi.list,
  })

  const { data: accountsList, isLoading: accountsLoading, isError: accountsError } = useQuery({
    queryKey: ['accounts'],
    queryFn: () => accountsApi.list(),
  })

  const { data: payeesList } = useQuery({
    queryKey: ['payees'],
    queryFn: payeesApi.list,
    enabled: hasModule('payees'),
  })

  const { data: goalsSummary } = useQuery({
    queryKey: ['goals', 'summary'],
    queryFn: () => goalsApi.summary(3),
    enabled: shows('goals') && hasModule('goals'),
  })

  // Not useWorkspace(): the dashboard also renders outside a workspace provider.
  const canWrite = useContext(WorkspaceContext)?.canWrite ?? false

  // Unlike updateMutation, this leaves the panel and dialog open.
  // A quick pick sets one row. The toast offers the same rule the transaction
  // dialog's "Create rule" builds, so the rows like it can follow in one step.
  const quickCategorizeMutation = useMutation({
    mutationFn: ({ tx, categoryId }: { tx: Transaction; categoryId: string }) =>
      transactions.update(tx.id, { category_id: categoryId }),
    onSuccess: (_result, { tx, categoryId }) => {
      invalidateFinancialQueries(queryClient)
      // Without the Rules module there is no rule to offer (the API refuses it).
      if (!hasModule('rules')) return
      toast.success(t('dashboard.quickCategorized'), {
        duration: 8000,
        action: {
          label: t('transactions.createRule'),
          onClick: () => handleCreateRuleFromTransaction({ ...tx, category_id: categoryId }),
        },
      })
    },
    onError: (err: unknown) => toast.error(extractApiError(err, t('common.error'))),
  })

  // The queue only fixes the order. A save can change other rows (a quick pick, or
  // an installment saved for the whole series), so each row is re-read before it
  // opens. Shared rows belong to another workspace and can't be re-read here.
  const refreshTx = (tx: Transaction) => (tx.is_shared ? Promise.resolve(tx) : transactions.get(tx.id))

  const findNextToEdit = async (id: string, request: number) => {
    const start = editQueue.findIndex((tx) => tx.id === id)
    if (start < 0) return null
    for (const queued of editQueue.slice(start + 1)) {
      let fresh: Transaction
      try {
        fresh = await refreshTx(queued)
      } catch (err) {
        // A row deleted since the panel loaded is skipped. Any other failure stops
        // here; the row is still in the panel to open again.
        if ((err as { response?: { status?: number } })?.response?.status === 404) continue
        if (request === openRequest.current) toast.error(extractApiError(err, t('common.error')))
        return null
      }
      // A row categorized or ignored since the panel loaded no longer belongs in
      // "Categorize now" (the panel lists neither).
      if (drillDown?.uncategorized && (fresh.category_id || fresh.is_ignored || isSplitByCategory(fresh))) continue
      return fresh
    }
    return null
  }

  // Only the latest click opens: an older, slower read must not replace it. Closing
  // the dialog also moves it on, so a late "Save & next" can't reopen anything.
  const openRequest = useRef(0)
  const openFromDrillDown = async (tx: Transaction, queue: Transaction[]) => {
    const request = ++openRequest.current
    try {
      const fresh = await refreshTx(tx)
      if (request !== openRequest.current) return
      setEditQueue(queue)
      setEditingTx(fresh)
      setDialogOpen(true)
    } catch (err) {
      if (request === openRequest.current) toast.error(extractApiError(err, t('common.error')))
    }
  }

  // Kept apart from the save, so a lookup the user walked away from can't keep
  // a newly opened dialog busy.
  const [loadingNext, setLoadingNext] = useState(false)

  // A row still being read for a panel the rule closed must not open the editor.
  // An editor already open keeps its request, so its save can still close it.
  const dropPendingOpen = useEffectEvent(() => {
    if (!dialogOpen) openRequest.current++
  })
  // In the commit, so a read cannot land between the panel closing and the drop.
  useLayoutEffect(() => {
    if (rulePanelCloses) dropPendingOpen()
  }, [rulePanelCloses])
  const closeEditDialog = () => {
    openRequest.current++
    setLoadingNext(false)
    setDialogOpen(false)
    setEditingTx(null)
    setEditQueue([])
  }

  const openNextAfterSave = async (id: string, request: number) => {
    setLoadingNext(true)
    const next = await findNextToEdit(id, request)
    if (request !== openRequest.current) return
    setLoadingNext(false)
    if (next) setEditingTx(next)
    else closeEditDialog()
  }

  const updateMutation = useMutation({
    mutationFn: ({ id, ...data }: TransactionSavePayload & { id: string; action?: SaveAction }) => {
      // `action` only steers what happens after the save; it is not a field.
      const payload = { ...data }
      delete payload.action
      return transactions.update(id, payload)
    },
    onMutate: () => openRequest.current,
    onSuccess: (_saved, { id, action }, request) => {
      invalidateFinancialQueries(queryClient)
      // The dialog was closed (and maybe another row opened) during the save.
      if (request !== openRequest.current) return
      if (action === 'saveAndNext') void openNextAfterSave(id, request)
      else closeEditDialog()
    },
  })

  const deleteMutation = useMutation({
    mutationFn: (payload: { id: string; applyTo?: TransactionApplyScope }) =>
      transactions.delete(payload.id, payload.applyTo ?? 'this'),
    onSuccess: () => {
      invalidateFinancialQueries(queryClient)
      closeEditDialog()
    },
  })

  const unlinkTransferMutation = useMutation({
    mutationFn: (pairId: string) => transactions.unlinkTransfer(pairId),
    onSuccess: () => {
      invalidateFinancialQueries(queryClient)
      closeEditDialog()
    },
  })

  const createRuleMutation = useMutation({
    mutationFn: (data: Omit<Rule, 'id' | 'user_id'>) => rulesApi.create(data),
    onSuccess: (result) => {
      queryClient.invalidateQueries({ queryKey: ['rules'] })
      setCreateRuleOpen(false)
      setCreateRuleInitialData(undefined)
      const applied = result.applied_count ?? 0
      if (applied > 0) {
        invalidateFinancialQueries(queryClient)
        queryClient.invalidateQueries({ queryKey: ['payees'] })
        toast.success(t('rules.createdAndApplied', { count: applied }))
      } else {
        toast.success(t('rules.created'))
      }
    },
    onError: (error: unknown) => {
      const err = error as { response?: { status?: number } }
      if (err?.response?.status === 409) {
        toast.error(t('rules.duplicateName'))
      } else {
        toast.error(t('common.error'))
      }
    },
  })

  const handleCreateRuleFromTransaction = (tx: Transaction) => {
    const conditions = [
      { field: 'description', op: 'contains', value: tx.description },
    ]
    if (tx.payee_id) {
      conditions.push({ field: 'payee_id', op: 'equals', value: tx.payee_id })
    }
    const actions = tx.category_id
      ? [{ op: 'set_category', value: tx.category_id }]
      : [{ op: 'set_category', value: '' }]
    const tags = parseHashtags(tx.notes)
    if (tags.length > 0) {
      actions.push({ op: 'append_notes', value: tags.join(' ') })
    }
    setCreateRuleInitialData({ conditions, actions })
    setCreateRuleOpen(true)
  }

  // Calendar rows carry only an id, so the full transaction is fetched before
  // the edit dialog opens (same as the transactions page).
  const handleOpenCalendarTransaction = async (id: string, returnFocusTo?: HTMLButtonElement) => {
    const request = ++openRequest.current
    try {
      const tx = await transactions.get(id)
      if (request !== openRequest.current) return
      editorReturnFocus.current = returnFocusTo ?? null
      setEditingTx(tx)
      setDialogOpen(true)
    } catch {
      if (request !== openRequest.current) return
      if (returnFocusTo?.isConnected) returnFocusTo.focus({ preventScroll: true })
      toast.error(t('common.error'))
    }
  }


  const cumulativeData = useMemo(() => {
    if (!balanceHistory) return []
    const opening = balanceHistory.opening_balance
    const result: {
      day: number
      current: number | null
      comparison: number | null
      median: number | null
      band: [number, number] | null
    }[] = []
    let lastComparison: number | null = null
    for (let day = 1; day <= spanDays; day++) {
      const cur = balanceHistory.current.find(d => d.day === day)
      const comparisonPoint = balanceHistory.comparison?.find(d => d.day === day)
      if (comparisonPoint?.balance != null && balanceHistory.comparison_opening_balance != null) {
        lastComparison = comparisonPoint.balance - balanceHistory.comparison_opening_balance
      } else if (comparisonPoint) {
        // A null balance is a day after today; only carry over days the comparison month lacks.
        lastComparison = null
      }
      const base = balanceHistory.baseline.find(d => d.day === day)
      const hasBand = base?.lower_quartile != null && base?.upper_quartile != null
      result.push({
        day,
        current: cur?.balance != null ? cur.balance - opening : null,
        comparison: lastComparison,
        median: base?.median ?? null,
        band: hasBand ? [base!.lower_quartile!, base!.upper_quartile!] : null,
      })
    }
    return result
  }, [balanceHistory, spanDays])

  const lastCurrentPoint = [...cumulativeData].reverse().find(d => d.current !== null)
  const lastDay = lastCurrentPoint?.day ?? 0
  const monthVariation = lastCurrentPoint?.current ?? 0

  const primaryCurrency = summary?.primary_currency ?? userCurrency
  const totalBalance = summary?.total_balance_primary ?? Object.values(summary?.total_balance ?? {}).reduce((a, b) => a + Number(b), 0)
  const projectedBalance = summary?.projected_balance_primary ?? Object.values(summary?.projected_balance ?? {}).reduce((a, b) => a + Number(b), 0)
  const hasProjectedBalance = Math.abs(projectedBalance - totalBalance) >= 0.01
  const assetsValue = summary?.assets_value_primary ?? Object.values(summary?.assets_value ?? {}).reduce((a, b) => a + b, 0)
  // While the summary is loading or has failed, fall back to the account list
  // so the investment row keeps showing the balance it showed before (#959).
  // The list only holds today's balances, so a past month has nothing to show.
  const investmentAccountsFromList = useMemo(() => (accountsList ?? [])
    .filter((a) => (activeAccountIds ? activeAccountIds.includes(a.id) : true) && a.type === 'investment')
    .reduce((sum, a) => sum + Number(a.balance_primary ?? a.current_balance), 0),
    [accountsList, activeAccountIds])
  // A collection with no accounts gets no account-only figures: the summary
  // request carries no filter and would return workspace-wide totals.
  const investmentAccountsValue = noAccounts
    ? 0
    : summary
      ? (summary.investment_accounts_primary
        ?? Object.values(summary.investment_accounts ?? {}).reduce((a, b) => a + Number(b), 0))
      : (selectedMonth === financialMonth.currentKey ? investmentAccountsFromList : 0)

  // Available balance: checking/savings/wallet — spendable / near-liquid cash.
  // Investment brokerage accounts are excluded (issue #959); they show under
  // net worth as "Investment accounts", not as available cash. Scoped to the
  // active Collection filter, same as the rest of the dashboard.
  const availableBalanceAccounts = useMemo(() => {
    const all = accountsList ?? []
    const scoped = activeAccountIds ? all.filter((a) => activeAccountIds.includes(a.id)) : all
    return scoped.filter((a) => a.type === 'checking' || a.type === 'savings' || a.type === 'wallet')
  }, [accountsList, activeAccountIds])
  const availableBalanceFromAccounts = availableBalanceAccounts.reduce(
    (sum, a) => sum + Number(a.balance_primary ?? a.current_balance), 0,
  )
  // The headline and its captions stay on the account list, so they agree with
  // the account chips beside them. The summary's cash figure is cut off at the
  // selected month's end, so it only fits the net-worth breakdown, next to
  // total_balance, which uses the same cutoff (#959 review).
  const availableBalance = availableBalanceFromAccounts
  const netWorthCashBalance = noAccounts
    ? 0
    : (summary?.cash_balance_primary ?? availableBalanceFromAccounts)
  // A foreign account without a real FX rate is summed at its native amount,
  // so the headline total is an estimate; say so instead of hiding it (#1165).
  const availableBalanceHasFxFallback = hasFxEstimate(availableBalanceAccounts)
  const sortedAvailableBalanceAccounts = useMemo(
    () => sortAccountsByAbsoluteBalance(availableBalanceAccounts, (a) => a.balance_primary ?? a.current_balance),
    [availableBalanceAccounts],
  )
  // While accounts are loading or failed to load, treat their balance
  // components as unavailable rather than silently rendering zero.
  const accountsUnavailable = accountsLoading || accountsError
  const creditCardBalance = sumAccountBalances((accountsList ?? [])
    .filter((a) => (activeAccountIds ? activeAccountIds.includes(a.id) : true) && a.type === 'credit_card'))
  const loanBalance = (accountsList ?? [])
    .filter((a) => (activeAccountIds ? activeAccountIds.includes(a.id) : true) && a.type === 'loan')
    .reduce((sum, a) => sum + Number(a.balance_primary ?? a.current_balance), 0)

  // Savings rate & projection
  const income = Number(summary?.monthly_income_primary ?? summary?.monthly_income ?? 0)
  const expenses = Number(summary?.monthly_expenses_primary ?? summary?.monthly_expenses ?? 0)
  const expensesText = formatOutflow(expenses, primaryCurrency, locale)
  // Money back past the spending reads "+": the card colours it as money in.
  const expensesMoneyBack = expensesText.replace(/^\u2066/, '').startsWith('+')
  // What the month is still expected to close at, once recurring entries that
  // have not posted yet are counted. Rendered only when it differs from the
  // realised figure, so a month with nothing pending stays quiet.
  const projectedIncome = Number(summary?.projected_income_primary ?? summary?.projected_income ?? income)
  const projectedExpenses = Number(summary?.projected_expenses_primary ?? summary?.projected_expenses ?? expenses)
  const savingsRate = income > 0 ? ((income - expenses) / income) * 100 : 0
  const isCurrentMonth = selectedMonth === financialMonth.currentKey
  const daysElapsed = isCurrentMonth ? daysBetween(spanStart, financialMonth.today) + 1 : spanDays
  const daysInMonth = spanDays
  const projectedSpend = expenses > 0 && isCurrentMonth && daysElapsed > 0
    ? (expenses / daysElapsed) * daysInMonth
    : null

  // Uncategorized data
  const uncategorizedCount = summary?.pending_categorization ?? 0
  const uncategorizedAmount = summary?.pending_categorization_amount ?? 0

  const [catSortDesc, setCatSortDesc] = useState(true)

  // Merged category bars data
  const mergedCategories = useMemo(() => {
    if (!spending) return []
    const budgetMap = new Map<string, (typeof budgetComparison extends (infer T)[] | undefined ? T : never)>()
    if (budgetComparison) {
      for (const b of budgetComparison) {
        budgetMap.set(b.category_id, b)
      }
    }
    return spending
      .filter(s => s.category_id !== null)
      .map(s => {
        const budget = s.category_id ? budgetMap.get(s.category_id) : undefined
        // The category widget must show the same spend set as its drill-down:
        // settled transactions plus pending/future rows and recurring
        // projections. The API keeps `total` as settled-only for callers that
        // need the actual/forecast split, while `projected_total` is the
        // user-visible all-in amount.
        const actual = s.projected_total
        const prevAmount = budget ? Number(budget.projected_prev_month_amount) : 0
        let momPct: number | null = null
        if (prevAmount > 0) {
          momPct = ((actual - prevAmount) / prevAmount) * 100
        } else if (actual > 0) {
          momPct = 100
        }
        return {
          category_id: s.category_id!,
          category_name: s.category_name,
          category_icon: s.category_icon,
          category_color: s.category_color,
          actual,
          budget_amount: budget ? Number(budget.budget_amount) : null,
          percentage_used: budget?.percentage_used ?? null,
          momPct,
        }
      })
      .sort((a, b) => catSortDesc ? b.actual - a.actual : a.actual - b.actual)
  }, [spending, budgetComparison, catSortDesc])

  const [txPage, setTxPage] = useState(1)
  const [txSortDesc, setTxSortDesc] = useState(true)
  useEffect(() => setTxPage(1), [selectedMonth])

  type DisplayRow = {
    key: string
    description: string
    date: string
    type: 'debit' | 'credit'
    amount: number
    amountPrimary: number | null
    currency: string
    categoryIcon: string | null
    categoryName: string | null
    categoryColor: string | null
    accountId: string | null
    isProjected: boolean
    attachmentCount: number
    isShared: boolean
    parentTotal: number | null
    // Owner-side: this user's share of a split they own. Null when
    // they're not in the split, or when share == amount (would be a
    // redundant secondary line).
    ownerShare: number | null
    groupId: string | null
    parentOwnerName: string | null
    groupName: string | null
    isIgnored: boolean
    installmentNumber: number | null
    totalInstallments: number | null
    showPendingBadge: boolean
    /** Set when the row is split across categories, to label its parts. */
    splitSource: Transaction | null
    /** Settlements a credit pays back, to mark it as a payback. */
    settled_by: Transaction['settled_by']
    /** Underlying real transaction when this row is not a virtual projection. */
    txRef: Transaction | null
  }

  const [txPerPage, setTxPerPage] = useState<number>(() => {
    try {
      const stored = localStorage.getItem('securo.dashboard.pageSize')
      return stored ? Number(stored) : 10
    } catch {
      return 10
    }
  })
  const allDisplayRows = useMemo(() => {
    const rows: DisplayRow[] = []
    for (const tx of currentMonthTxs?.items ?? []) {
      const isShared = !!tx.is_shared
      const displayAmount =
        isShared && tx.viewer_share != null ? Number(tx.viewer_share) : Number(tx.amount)
      const groupId = tx.group_id ?? null
      // Owner-side share: backend populates viewer_share for owners
      // who participate in their own split. Suppress when it equals
      // the parent amount (sole-member case = no useful info).
      const ownerShareRaw =
        !isShared && tx.viewer_share != null ? Number(tx.viewer_share) : null
      const ownerShare =
        ownerShareRaw != null && Math.abs(ownerShareRaw) !== Math.abs(Number(tx.amount))
          ? ownerShareRaw
          : null
      rows.push({
        key: tx.id,
        description: tx.description,
        // The month holds a card row on its bill's due date in accrual mode.
        date: listDate(tx),
        type: tx.type,
        amount: displayAmount,
        amountPrimary: tx.amount_primary != null ? Number(tx.amount_primary) : null,
        currency: tx.currency,
        categoryIcon: tx.category?.icon ?? null,
        categoryName: tx.category?.name ?? null,
        categoryColor: tx.category?.color ?? null,
        accountId: tx.account_id ?? null,
        isProjected: false,
        attachmentCount: tx.attachment_count ?? 0,
        isShared,
        parentTotal: isShared ? Number(tx.amount) : null,
        ownerShare,
        groupId,
        parentOwnerName: isShared ? tx.parent_owner_name ?? null : null,
        groupName: groupId ? groupNameById.get(groupId) ?? null : null,
        isIgnored: tx.is_ignored,
        installmentNumber: tx.installment_number,
        totalInstallments: tx.total_installments,
        showPendingBadge: shouldShowPendingBadge(tx),
        splitSource: isSplitByCategory(tx) ? tx : null,
        settled_by: tx.settled_by,
        txRef: tx,
      })
    }
    for (const pt of projectedTxs ?? []) {
      // A split template's occurrence shows its parts like a split row.
      const projectedSplit = projectedSplitSource(pt) as Transaction | null
      rows.push({
        key: `proj-${pt.recurring_id}-${pt.date}`,
        description: pt.description,
        date: pt.reporting_date ?? pt.date,
        type: pt.type,
        amount: pt.amount,
        amountPrimary: pt.amount_primary ?? null,
        currency: pt.currency,
        categoryIcon: pt.category_icon,
        categoryName: pt.category_name,
        categoryColor: pt.category_color ?? null,
        accountId: pt.account_id,
        isProjected: true,
        attachmentCount: 0,
        isShared: false,
        parentTotal: null,
        ownerShare: null,
        groupId: null,
        parentOwnerName: null,
        groupName: null,
        isIgnored: false,
        installmentNumber: null,
        totalInstallments: null,
        showPendingBadge: false,
        splitSource: projectedSplit,
        settled_by: undefined,
        txRef: null,
      })
    }
    rows.sort((a, b) => txSortDesc ? b.date.localeCompare(a.date) : a.date.localeCompare(b.date))
    return rows
  }, [currentMonthTxs, projectedTxs, txSortDesc, groupNameById])

  const txTotalPages = Math.ceil(allDisplayRows.length / txPerPage)
  // Rows can leave the month while it is open (deleted or hidden
  // from the dashboard), so the page is clamped to the ones left (#2056).
  const shownTxPage = Math.min(txPage, Math.max(txTotalPages, 1))
  const pagedRows = allDisplayRows.slice((shownTxPage - 1) * txPerPage, shownTxPage * txPerPage)
  const txListLoading = currentTxLoading || projectedTxLoading
  // Keep the clamped page once the list has settled, so a row that comes
  // back later does not move the list to another page by itself.
  useEffect(() => {
    if (!txListLoading && txPage > Math.max(txTotalPages, 1)) setTxPage(Math.max(txTotalPages, 1))
  }, [txListLoading, txTotalPages, txPage])

  // Savings rate display
  const savingsRateColor = income === 0 && expenses > 0
    ? 'text-rose-500'
    : savingsRate > 0
      ? 'text-emerald-600'
      : savingsRate < 0
        ? 'text-rose-500'
        : 'text-muted-foreground'

  const savingsRateDisplay = income === 0 && expenses > 0
    ? '---'
    : mask(formatPercent(savingsRate, locale, { digits: 0 }))

  // The balance card's indicators. The summary view lines them up, with a rule
  // between them; the detailed view opens each one into what it is made of.
  const divider = showDetail ? '' : "before:content-[''] before:hidden @xl:before:block before:absolute before:-start-2.5 before:top-1.5 before:bottom-1.5 before:w-px before:bg-border"
  const incomeIndicator = (
    <button
      type="button"
      className="min-w-0 text-start cursor-pointer hover:opacity-70 transition-opacity"
      onClick={() => setDrillDown({
        title: t('dashboard.drillDownIncome', { month: monthLabelStr }),
        type: 'income',
        from: spanStart,
        to: spanEnd,
        month: selectedMonth,
        accountingMode,
        // The card counts only the user's share of a split; the
        // drill-down drops that while a collection scopes the view.
        ownShare: true,
        ownShareCredits: true,
      })}
    >
      <p className="text-xs font-medium text-muted-foreground mb-1 min-h-[16px] flex items-center">{t('dashboard.monthlyIncome')}</p>
      {summaryLoading ? (
        <Skeleton className="h-6 w-20" />
      ) : (
        <>
          <p className="text-xl font-bold tabular-nums text-emerald-600">
            {mask(ltrAmount(`+${formatCurrency(income, primaryCurrency, locale)}`))}
          </p>
          {Math.abs(projectedIncome - income) >= 0.01 && (
            <p className="text-xs text-muted-foreground tabular-nums mt-1">
              {t('dashboard.projectedIncome')} {mask(formatCurrency(projectedIncome, primaryCurrency, locale))}
            </p>
          )}
        </>
      )}
    </button>
  )
  const expensesIndicator = (
    <button
      type="button"
      className={`relative min-w-0 text-start cursor-pointer hover:opacity-70 transition-opacity ${divider}`}
      onClick={() => setDrillDown({
        title: t('dashboard.drillDownExpenses', { month: monthLabelStr }),
        // Money back lists here too and comes off the total, as on the card.
        type: 'expense',
        from: spanStart,
        to: spanEnd,
        month: selectedMonth,
        accountingMode,
        ownShare: true,
        ownShareCredits: true,
        outflowTotal: !showDetail,
      })}
    >
      <p className="text-xs font-medium text-muted-foreground mb-1 min-h-[16px] flex items-center">{showDetail ? t('widgets.monthSheet.spent') : t('dashboard.monthlyExpenses')}</p>
      {summaryLoading ? (
        <Skeleton className="h-6 w-20" />
      ) : (
        <>
          <p className={showDetail ? 'text-xl font-semibold tabular-nums text-foreground' : `text-xl font-bold tabular-nums ${expensesMoneyBack ? 'text-emerald-600' : 'text-rose-500'}`}>
            {/* "Spent" already says the direction; "expenses" beside income does not. */}
            {mask(showDetail ? ltrAmount(formatCurrency(expenses, primaryCurrency, locale)) : expensesText)}
          </p>
          {Math.abs(projectedExpenses - expenses) >= 0.01 && (
            <p className="text-xs text-muted-foreground tabular-nums mt-1">
              {t('dashboard.projectedExpenses')} {mask((showDetail ? formatCurrency : formatOutflow)(projectedExpenses, primaryCurrency, locale))}
            </p>
          )}
        </>
      )}
    </button>
  )
  const netWorthIndicator = (
    <div className={`relative min-w-0 ${divider}`}>
      <p className="text-xs font-medium text-muted-foreground mb-1 min-h-[16px] flex items-center gap-1">
        {t('dashboard.netWorth')}
        {/* Hover and focus show the breakdown; a click or a tap pins it, since a
            tooltip never opens on touch. */}
        <InfoTip
          className="w-56"
          label={<>
            <p>{t('dashboard.netWorthTooltip')}</p>
            <div className="mt-1.5 pt-1.5 border-t border-border space-y-0.5">
              <div className="flex justify-between gap-3">
                <span>{t('dashboard.cashBalance')}</span>
                <span className="whitespace-nowrap">{mask(formatCurrency(netWorthCashBalance, primaryCurrency, locale))}</span>
              </div>
              {Math.abs(investmentAccountsValue) >= 0.01 && (
                <div className="flex justify-between gap-3">
                  <span>{t('dashboard.investmentAccounts')}</span>
                  <span className="whitespace-nowrap">{mask(formatCurrency(investmentAccountsValue, primaryCurrency, locale))}</span>
                </div>
              )}
              {assetsValue > 0 && (
                <div className="flex justify-between gap-3">
                  <span>{t('dashboard.assetsValue')}</span>
                  <span className="whitespace-nowrap">{mask(formatCurrency(assetsValue, primaryCurrency, locale))}</span>
                </div>
              )}
              {creditCardBalance !== 0 && (
                <div className="flex justify-between gap-3">
                  <span>{t('dashboard.creditCardBalance')}</span>
                  <span className="whitespace-nowrap">{mask(formatCurrency(creditCardBalance, primaryCurrency, locale))}</span>
                </div>
              )}
              {loanBalance !== 0 && (
                <div className="flex justify-between gap-3">
                  <span>{t('dashboard.loanBalance')}</span>
                  <span className="whitespace-nowrap">{mask(formatCurrency(loanBalance, primaryCurrency, locale))}</span>
                </div>
              )}
              {hasProjectedBalance && (
                <div className="flex justify-between gap-3">
                  <span>{t('dashboard.projectedBalance')}</span>
                  <span className="whitespace-nowrap">{mask(formatCurrency(projectedBalance, primaryCurrency, locale))}</span>
                </div>
              )}
            </div>
          </>}
        >
          <button
            type="button"
            className={`${INFO_TIP_TAP_AREA} inline-flex items-center justify-center w-3.5 h-3.5 rounded-full bg-muted text-muted-foreground hover:bg-primary hover:text-primary-foreground transition-colors text-[9px] font-bold leading-none`}
          >
            i
          </button>
        </InfoTip>
      </p>
      {/* Net worth stays neutral so the secondary row does not out-shout
          the headline above it. It is the larger number here; colouring
          it too pulled the eye away from available balance. */}
      {summaryLoading || accountsUnavailable ? (
        <Skeleton className="h-6 w-24" />
      ) : (
        <>
          <p className={`text-lg sm:text-xl font-bold tabular-nums ${totalBalance < 0 ? 'text-rose-500' : 'text-foreground'}`}>
            {mask(formatCurrency(totalBalance, primaryCurrency, locale))}
          </p>
          {/* Visible text, not a hover title, so touch users can read it. */}
          {summary?.fx_fallback === true && (
            <p className="mt-1 flex items-start gap-1.5 text-xs text-amber-700 dark:text-amber-400">
              <AlertCircle size={14} className="mt-0.5 shrink-0" />
              <span>{t('transactions.fxFallbackBanner')}</span>
            </p>
          )}
        </>
      )}
    </div>
  )
  const savingsIndicator = (
    <div className={`relative min-w-0 ${divider}`}>
      <p className="text-xs font-medium text-muted-foreground mb-1 min-h-[16px] flex items-center">{t('dashboard.savingsRate')}</p>
      {summaryLoading ? (
        <Skeleton className="h-6 w-16" />
      ) : (
        <>
          <p className={`text-xl font-bold tabular-nums ${savingsRateColor}`}>
            {savingsRateDisplay}
          </p>
          <p className="text-[10px] text-muted-foreground mt-0.5">{t('dashboard.savingsRateCaption')}</p>
        </>
      )}
    </div>
  )
  const spendingProjection = projectedSpend !== null && !summaryLoading && (
    <p className="text-xs text-muted-foreground mt-3">
      {t('dashboard.spendingProjection', { amount: mask(formatCurrency(projectedSpend, primaryCurrency, locale)) })}
    </p>
  )

  // Widgets that load their own data see the same month and collection.
  const widgetScope: DashboardScope = {
    month: selectedMonth,
    activeAccountIds,
    activeWalletIds,
    noAccounts,
    currency: userCurrency,
  }

  // The detailed view leads with what the month should leave; what the accounts
  // hold today moves down to the month's own figures. A month too far ahead has
  // no estimate, and keeps today's balance on top.
  const estimate = showDetail ? (monthSheet?.expected_balance ?? monthSheet?.balance ?? null) : null
  const estimateLeads = estimate !== null
  const headline = estimateLeads ? Number(estimate) : availableBalance
  // Beside the estimate there is only room for the accounts that hold something.
  const balanceChips = estimateLeads
    ? sortedAvailableBalanceAccounts.filter((acc) => Math.abs(Number(acc.balance_primary ?? acc.current_balance)) >= 0.005)
    : sortedAvailableBalanceAccounts
  const balanceDetails = (
    <>
    {/* Visible text, not a hover title, so touch users can read it. */}
    {availableBalanceHasFxFallback && (
      <p className="flex items-start gap-1.5 mt-1 text-xs text-amber-700 dark:text-amber-400">
        <AlertCircle size={14} className="mt-0.5 shrink-0" />
        <span>{t('transactions.fxFallbackBanner')}</span>
      </p>
    )}
    {balanceChips.length > 0 && (
      <div className={`flex flex-wrap gap-1.5 mt-3 ${estimateLeads ? '@2xl:justify-end' : ''}`}>
        {balanceChips.map((acc) => {
          const bal = Number(acc.balance_primary ?? acc.current_balance)
          const balCurrency = acc.balance_primary != null ? primaryCurrency : acc.currency
          // A link, not a click handler: the chip is a navigation
          // target, so it gets keyboard focus and cmd-click into a
          // new tab for free. Scale on hover only, which the
          // compositor handles without touching layout.
          return (
            <Link
              key={acc.id}
              to={`/accounts/${acc.id}`}
              className="group inline-flex items-center gap-1 text-[11px] ps-1 pe-2 py-0.5 rounded-full border border-border bg-background transition-transform duration-150 ease-out hover:scale-105 hover:border-foreground/25 focus:outline-none focus-visible:ring-ring/30 focus-visible:ring-[2px]"
            >
              {/* The bank mark is what the eye actually sorts on in a
                  row of chips; the name is the confirmation. Falls
                  back to the account-type icon, so manual accounts
                  and providers without a logo still line up. */}
              <AccountIcon account={acc} size="xs" className="w-4 h-4 rounded-md" />
              {/* getAccountLabel, not getAccountName: two accounts can
                  share a name, and the mask suffix is what tells them
                  apart in a row of chips. */}
              <span className="text-muted-foreground group-hover:text-foreground transition-colors">{getAccountLabel(acc)}</span>
              <span className={`font-semibold tabular-nums ${bal < 0 ? 'text-rose-500' : 'text-foreground'}`}>
                {mask(formatCurrency(bal, balCurrency, locale))}
              </span>
            </Link>
          )
        })}
      </div>
    )}
    {/* Net of pending group shares — show only when meaningfully
        nonzero so users without groups see the same UI as before. */}
    {summary && Math.abs(summary.pending_shares_net) >= 0.01 && (
      <Tooltip>
        <TooltipTrigger asChild>
          <p className="text-xs tabular-nums mt-2.5 inline-block cursor-help text-muted-foreground underline decoration-dotted underline-offset-2">
            {summary.pending_shares_net < 0
              ? t('dashboard.pendingSharesOwe', {
                net: mask(formatCurrency(availableBalance + summary.pending_shares_net, primaryCurrency, locale)),
                owed: mask(formatCurrency(Math.abs(summary.pending_shares_net), primaryCurrency, locale)),
              })
              : t('dashboard.pendingSharesOwed', {
                net: mask(formatCurrency(availableBalance + summary.pending_shares_net, primaryCurrency, locale)),
                owed: mask(formatCurrency(summary.pending_shares_net, primaryCurrency, locale)),
              })}
          </p>
        </TooltipTrigger>
        <TooltipContent>{t('dashboard.pendingSharesTooltip')}</TooltipContent>
      </Tooltip>
    )}
    </>
  )

  // What each widget shows; the grid places them as this person arranged them.
  const widgetContent: Record<string, ReactNode> = {
    'spending-pace': <SpendingPaceWidget scope={widgetScope} />,
    'spending-distribution': <SpendingDistributionWidget scope={widgetScope} />,
    'month-result': <MonthResultWidget scope={widgetScope} />,
    upcoming: <UpcomingWidget scope={widgetScope} />,
    flagged: <FlaggedWidget scope={widgetScope} onOpen={(tx) => { setEditingTx(tx); setDialogOpen(true) }} />,
    'credit-cards': <CreditCardsWidget scope={widgetScope} />,
    assistant: <AssistantWidget />,
    receivables: <InvoiceTotalsWidget direction="receivable" scope={widgetScope} />,
    payables: <InvoiceTotalsWidget direction="payable" scope={widgetScope} />,
    'receivables-aging': <AgingWidget scope={widgetScope} />,
    'invoices-due': <InvoicesDueWidget />,
    ...Object.fromEntries(
      (pluginWidgets ?? []).map((entry) => [entry.id, <PluginWidget key={entry.id} entry={entry} scope={widgetScope} />]),
    ),
    'recurring-revenue': <RecurringRevenueWidget scope={widgetScope} />,
    'card-subscriptions': <CardSubscriptionsWidget />,
    'overview': (
      // A container, so the indicators below lay out by the widget's width, not the screen's.
      <div className="@container bg-card rounded-xl border border-border shadow-sm px-5 pt-5 pb-4">
        {/* Available balance in checking/savings/wallet accounts */}
        <div className={showDetail ? 'mb-5' : 'pb-4 mb-4 border-b border-border'}>
          <div className="flex items-start justify-between gap-3">
            <p className="text-xs font-semibold text-muted-foreground mb-1">
              {estimateLeads
                ? t(monthSheet?.expected_balance != null ? 'widgets.monthSheet.leftExpected' : 'widgets.monthSheet.leftEnd')
                : t('dashboard.availableBalance')}
            </p>
            {!noAccounts && (
              <button
                type="button"
                aria-expanded={overviewDetailed}
                onClick={toggleOverviewDetail}
                className="inline-flex shrink-0 items-center gap-1 text-xs font-medium text-primary hover:underline"
              >
                {t(overviewDetailed ? 'dashboard.summaryView' : 'dashboard.detailedView')}
                <ChevronDown size={14} aria-hidden="true" className={`transition-transform ${overviewDetailed ? 'rotate-180' : ''}`} />
              </button>
            )}
          </div>
          {summaryLoading || accountsUnavailable || (showDetail && monthSheetLoading) ? (
            <Skeleton className="h-9 w-40" />
          ) : (
            <>
              {/* Neutral while positive. Size and weight carry the headline;
                  colour is left to mean direction (income, expenses) and
                  exception (a negative balance), so it still says something
                  when it does appear. */}
              <div className="flex flex-col gap-x-12 gap-y-5 @2xl:flex-row @2xl:items-start @2xl:justify-between">
                <div className="min-w-0">
                  <p className={`${showDetail ? 'text-4xl tracking-tight' : 'text-3xl'} font-bold tabular-nums leading-tight ${headline < 0 ? 'text-rose-500' : 'text-foreground'}`}>
                    {mask(formatCurrency(headline, primaryCurrency, locale))}
                  </p>
                  {estimateLeads && monthSheet ? <MonthSheetStory sheet={monthSheet} /> : balanceDetails}
                </div>
                {estimateLeads && (
                  <div className="min-w-0 @2xl:max-w-sm @2xl:pt-1 @2xl:text-end">
                    <p className="text-xs font-medium text-muted-foreground">{t('widgets.monthSheet.inAccounts')}</p>
                    <p dir="ltr" className={`mt-0.5 text-xl font-semibold tabular-nums ${availableBalance < 0 ? 'text-rose-500' : 'text-foreground'} @2xl:text-right`}>
                      {mask(formatCurrency(availableBalance, primaryCurrency, locale))}
                    </p>
                    {balanceDetails}
                  </div>
                )}
              </div>
            </>
          )}
        </div>

        {summaryError && !summary && (
          <div role="alert" className="mb-3 flex items-center gap-2 text-sm text-destructive">
            <AlertCircle size={14} className="shrink-0" />
            <span>{t('common.error')}</span>
            <Button variant="outline" size="sm" onClick={() => refetchSummary()}>{t('common.retry')}</Button>
          </div>
        )}
        {showDetail ? (
          <MonthSheetDetail
            scope={widgetScope}
            spending={<>{expensesIndicator}{spendingProjection}</>}
            savings={savingsIndicator}
            netWorth={netWorthIndicator}
            accrual={isAccrual}
            onAccrualChange={changeOverviewMode}
          />
        ) : (<>
        {/* Secondary indicators */}
        <div className="grid grid-cols-2 @xl:grid-cols-4 gap-x-5 gap-y-4">
          {incomeIndicator}
          {expensesIndicator}
          {netWorthIndicator}
          {savingsIndicator}
        </div>
        {spendingProjection}
        </>)}
      </div>
    ),
    'uncategorized': (
      !summaryLoading && (
        uncategorizedCount > 0 ? (
          <button
            type="button"
            className="flex w-full flex-col items-start gap-1.5 rounded-lg border border-amber-200 bg-amber-50 px-4 py-2.5 text-start transition-colors hover:bg-amber-100 sm:flex-row sm:items-center sm:justify-between sm:gap-3 dark:border-amber-500/30 dark:bg-amber-500/10 dark:hover:bg-amber-500/20"
            onClick={() => setDrillDown({
              title: t('dashboard.drillDownUncategorized'),
              uncategorized: true,
              // The counter above is this workspace's rows: a share of an
              // expense from another workspace cannot be categorized from
              // here, so it would sit in the queue forever (#469).
              workspaceOnly: true,
              // Nor does it count rows of closed accounts (#2172).
              openAccountsOnly: true,
            })}
          >
            <div className="flex min-w-0 items-start gap-2.5 sm:items-center">
              {/* An icon, not the count: the sentence beside it already states
                  the number, and a fixed 24px circle clipped it from four
                  digits on. Severity still reads through the tint. */}
              <AlertCircle
                size={16}
                className={`mt-0.5 shrink-0 sm:mt-0 ${uncategorizedCount >= 20 ? 'text-amber-600 dark:text-amber-400' : 'text-amber-500 dark:text-amber-500'}`}
              />
              <span className="min-w-0 text-sm text-amber-900 dark:text-amber-200">
                {t('dashboard.uncategorizedCta', { count: uncategorizedCount })}
                {uncategorizedAmount > 0 && (
                  <span className="block text-amber-800 sm:inline dark:text-amber-300"><span className="hidden sm:inline"> · </span>{mask(formatCurrency(uncategorizedAmount, userCurrency, locale))}</span>
                )}
              </span>
            </div>
            <span className="ms-[26px] text-sm font-semibold text-amber-800 hover:underline sm:ms-0 dark:text-amber-400">
              {t('dashboard.categorizeNow')} <span aria-hidden="true" className="rtl-mirror">&rarr;</span>
            </span>
          </button>
        ) : (summary?.accounts_count ?? 0) > 0 ? (
          // With no account yet there is nothing to be caught up on: the
          // banner would congratulate an empty workspace.
          <div className="flex items-center gap-2 bg-emerald-50 dark:bg-emerald-500/10 border border-emerald-200 dark:border-emerald-500/30 rounded-lg px-4 py-2.5">
            <CheckCircle2 className="w-4 h-4 text-emerald-500 shrink-0" />
            <span className="text-sm text-emerald-900 dark:text-emerald-200">{t('dashboard.allCategorized')}</span>
          </div>
        ) : null
      )
    ),
    'spending-by-category': (
        <div className="bg-card rounded-xl border border-border shadow-sm flex flex-col max-h-[420px]">
          <div className="px-5 py-4 border-b border-border shrink-0 flex items-center justify-between">
            <p className="text-sm font-semibold text-foreground">{t('dashboard.spendingByCategory')}</p>
            <button
              onClick={() => setCatSortDesc(v => !v)}
              className="flex items-center gap-1 text-xs text-muted-foreground hover:text-foreground transition-colors cursor-pointer"
            >
              <ArrowUpDown size={13} />
              {catSortDesc ? t('dashboard.sortHighest') : t('dashboard.sortLowest')}
            </button>
          </div>
          <div className="p-3 overflow-y-auto flex-1">
            {spendingLoading ? (
              <div className="space-y-3 p-2">
                {Array.from({ length: 4 }).map((_, i) => (
                  <Skeleton key={i} className="h-12 w-full" />
                ))}
              </div>
            ) : mergedCategories.length > 0 ? (
              <div className="space-y-1.5">
                {mergedCategories.map((item) => {
                  const hasBudget = item.budget_amount != null && item.budget_amount > 0
                  const pct = item.percentage_used

                  return (
                    <div
                      key={item.category_id}
                      className="rounded-lg px-3 py-2.5 hover:bg-muted/50 transition-colors cursor-pointer"
                      onClick={() => setDrillDown({
                        title: t('dashboard.drillDownCategory', { category: item.category_name, month: monthLabelStr }),
                        category_id: item.category_id,
                        // The category's spending less what came back to it.
                        type: 'expense',
                        from: spanStart,
                        to: spanEnd,
                        month: selectedMonth,
                        // The category total counts only the user's share of
                        // a split, as the Expenses card does.
                        ownShare: true,
                        ownShareCredits: true,
                      })}
                    >
                      <div className="flex items-center gap-3">
                        <CategoryIcon icon={item.category_icon} color={item.category_color} size="lg" />
                        <div className="flex-1 min-w-0">
                          <div className="flex items-center justify-between gap-2 mb-1">
                            <span className="text-sm font-semibold text-foreground truncate">{item.category_name}</span>
                            <div className="flex items-center gap-2 shrink-0">
                              <span className="text-sm font-bold tabular-nums text-foreground">{mask(formatCurrency(item.actual, userCurrency, locale))}</span>
                              {item.momPct !== null && (
                                <span className={`inline-flex items-center px-1.5 py-0.5 rounded-full text-[10px] font-bold tabular-nums ${item.momPct > 0 ? 'bg-rose-100 text-rose-600 dark:bg-rose-500/20 dark:text-rose-400' : item.momPct < 0 ? 'bg-emerald-100 text-emerald-600 dark:bg-emerald-500/20 dark:text-emerald-400' : 'bg-muted text-muted-foreground'
                                  }`}>
                                  {mask(`${item.momPct > 0 ? '\u2191' : item.momPct < 0 ? '\u2193' : '='}${formatPercent(Math.abs(item.momPct), locale, { digits: 0 })}`)}
                                </span>
                              )}
                            </div>
                          </div>
                          {hasBudget && (
                            <BudgetSpendingProgress categoryName={item.category_name} percentage={pct!} budgetAmount={item.budget_amount!} currency={userCurrency} />
                          )}
                        </div>
                      </div>
                    </div>
                  )
                })}
              </div>
            ) : (
              <p className="text-muted-foreground text-sm text-center py-12">{t('dashboard.noData')}</p>
            )}
          </div>
        </div>
    ),
    'balance-flow': (
        <div className="bg-card rounded-xl border border-border shadow-sm max-h-[420px] flex flex-col">
          <div className="px-5 pt-5 pb-3 shrink-0">
            <div className="flex items-start justify-between mb-0.5">
              <div>
                <div className="flex flex-wrap items-center gap-2">
                  <p className="text-base font-bold text-foreground">{t('dashboard.balanceFlow')}</p>
                  <Popover open={comparisonPickerOpen} onOpenChange={setComparisonPickerOpen}>
                    <PopoverTrigger asChild>
                      <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        disabled={availableComparisonMonths.filter((month) => month < selectedMonth).length === 0}
                        aria-label={comparisonMonths.length === 1
                          ? financialMonth.label(comparisonMonths[0], uiLocale)
                          : `${t('dashboard.compareMonths')} (${comparisonMonths.length})`}
                        className="h-7 gap-1.5 px-2 text-[11px] font-medium"
                      >
                        <CalendarIcon className="size-3.5" />
                        {comparisonMonths.length === 1
                          ? financialMonth.label(comparisonMonths[0], uiLocale)
                          : `${t('dashboard.compareMonths')} (${comparisonMonths.length})`}
                        <ChevronDown className="size-3" />
                      </Button>
                    </PopoverTrigger>
                    <PopoverContent align="start" className="w-64 p-2">
                      <p className="px-2 pb-2 text-xs font-semibold text-foreground">
                        {t('dashboard.selectComparisonMonths')}
                      </p>
                      <div className="max-h-64 overflow-y-auto">
                        {availableComparisonMonths
                          .filter((month) => month < selectedMonth)
                          .slice()
                          .reverse()
                          .map((month) => {
                            const checked = comparisonMonths.includes(month)
                            return (
                              <label
                                key={month}
                                className="flex cursor-pointer items-center gap-2 rounded-sm px-2 py-1.5 text-xs hover:bg-muted"
                              >
                                <input
                                  type="checkbox"
                                  checked={checked}
                                  disabled={
                                    (checked && comparisonMonths.length === 1) ||
                                    (!checked && comparisonMonths.length >= 24)
                                  }
                                  onChange={(event) => toggleComparisonMonth(month, event.target.checked)}
                                />
                                <span>{financialMonth.label(month, uiLocale)}</span>
                              </label>
                            )
                          })}
                      </div>
                      {availableComparisonMonths.filter((month) => month < selectedMonth).length === 0 && (
                        <p className="px-2 py-2 text-xs text-muted-foreground">{t('dashboard.noData')}</p>
                      )}
                    </PopoverContent>
                  </Popover>
                </div>
                <p className="text-xs text-muted-foreground mt-0.5">
                  {new Date(`${spanStart}T00:00:00`).toLocaleDateString(dateLocale)} → {new Date(`${dateOfDay(lastCurrentPoint?.day ?? spanDays)}T00:00:00`).toLocaleDateString(dateLocale)}
                </p>
              </div>
              {!balanceHistoryLoading && lastCurrentPoint && (
                <div className="text-end">
                  <p className="text-[10px] font-medium text-muted-foreground uppercase tracking-wide">{t('dashboard.balancePeriodVariation')}</p>
                  <span className={`text-lg font-bold tabular-nums ${monthVariation >= 0 ? 'text-emerald-600' : 'text-rose-500'}`}>
                    {mask(ltrAmount(`${monthVariation > 0 ? '+' : ''}${formatCurrency(monthVariation, userCurrency, locale)}`))}
                  </span>
                </div>
              )}
            </div>
            <div className="flex items-center gap-3 mt-2">
              <span className="flex items-center gap-1.5 text-[11px] text-muted-foreground">
                <span className="inline-block w-3 h-0.5 rounded-full bg-chart-income" />
                {t('dashboard.balanceCurrentMonthLegend')}
              </span>
              {comparisonMonths.length === 1 ? (
                <span className="flex items-center gap-1.5 text-[11px] text-muted-foreground">
                  <span className="inline-block w-3 border-t-2 border-dashed border-chart-muted" />
                  {financialMonth.label(comparisonMonths[0], uiLocale)}
                </span>
              ) : (
                <>
                  <span className="flex items-center gap-1.5 text-[11px] text-muted-foreground">
                    <span className="inline-block w-3 h-0.5 rounded-full bg-chart-muted" />
                    {t('dashboard.balanceMedianLegend')}
                  </span>
                  {cumulativeData.some((point) => point.band !== null) && (
                    <span className="flex items-center gap-1.5 text-[11px] text-muted-foreground">
                      <span className="inline-block w-3 h-2 rounded-sm bg-chart-muted/25" />
                      {t('dashboard.balanceRangeLegend')}
                    </span>
                  )}
                </>
              )}
            </div>
          </div>
          <div className="px-1 pb-4 flex-1 min-h-0">
            {balanceHistoryLoading ? (
              <Skeleton className="h-full w-full" />
            ) : cumulativeData.length > 0 ? (
              <ResponsiveContainer width="100%" height="100%">
                <ComposedChart
                  data={cumulativeData}
                  margin={{ top: 4, right: 8, left: 0, bottom: 0 }}
                  className="cursor-pointer"
                  onMouseMove={(state) => {
                    const idx = state?.activeTooltipIndex
                    const index = idx == null ? NaN : Number(idx)
                    const point = Number.isInteger(index) ? cumulativeData[index] : undefined
                    setHoveredDay(point?.day ?? null)
                  }}
                  onMouseLeave={() => setHoveredDay(null)}
                  onClick={(_state) => {
                    // Access activePayload from the underlying native event target chart state
                    const chartState = _state as unknown as { activePayload?: Array<{ payload: { day: number } }> }
                    const payload = chartState?.activePayload ?? []
                    if (payload[0]) {
                      const dateStr = dateOfDay(payload[0].payload.day)
                      setDrillDown({
                        title: t('dashboard.drillDownDay', { date: new Date(dateStr + 'T00:00:00').toLocaleDateString(dateLocale) }),
                        from: dateStr,
                        to: dateStr,
                        month: selectedMonth,
                      })
                    }
                  }}
                >
                  <defs>
                    <linearGradient id="cumGrad" x1="0" y1="0" x2="0" y2="1">
                      <stop offset="5%" stopColor="var(--chart-income)" stopOpacity={0.18} />
                      <stop offset="95%" stopColor="var(--chart-income)" stopOpacity={0.02} />
                    </linearGradient>
                  </defs>
                  <XAxis
                    dataKey="day"
                    tickFormatter={(day: number) => String(Number(dateOfDay(day).slice(8)))}
                    tick={{ fontSize: 10, fill: 'var(--muted-foreground)' }}
                    axisLine={false}
                    tickLine={false}
                    interval={3}
                  />
                  <YAxis
                    tickFormatter={(v) => {
                      if (privacyMode) return ''
                      if (v === 0) return '0'
                      return formatCompactCurrency(v, userCurrency, locale)
                    }}
                    tick={{ fontSize: 10, fill: 'var(--muted-foreground)' }}
                    axisLine={false}
                    tickLine={false}
                    width={64}
                    tickCount={5}
                    domain={[
                      (dataMin: number) => Math.min(0, Math.floor(dataMin / 100) * 100),
                      (dataMax: number) => Math.max(0, Math.ceil(dataMax / 100) * 100),
                    ]}
                  />
                  <RechartsTooltip
                    content={({ payload, ...props }) => (
                      <DefaultTooltipContent
                        {...props}
                        payload={payload.map((entry) => entry.dataKey === 'current' && typeof entry.value === 'number'
                          ? {
                            ...entry,
                            color: entry.value === 0
                              ? 'var(--muted-foreground)'
                              : entry.value > 0 ? 'var(--chart-income)' : 'var(--chart-expense)',
                          }
                          : entry)}
                      />
                    )}
                    formatter={(value, name) => {
                      const fmt = (v: number) => (privacyMode ? MASK : formatCurrency(v, userCurrency, locale))
                      if (name === 'band') {
                        const range = value as [number, number] | null
                        return [range ? `${fmt(range[0])} – ${fmt(range[1])}` : '\u2014', t('dashboard.balanceRangeLegend')]
                      }
                      if (name === 'comparison') {
                        return [
                          value !== null ? fmt(Number(value)) : '\u2014',
                          financialMonth.label(comparisonMonths[0], uiLocale),
                        ]
                      }
                      return [
                        value !== null ? fmt(Number(value)) : '\u2014',
                        name === 'current'
                          ? (financialMonth.isDefault ? monthLabelStr.split(' ')[0] : monthLabelStr)
                          : t('dashboard.balanceMedianLegend'),
                      ]
                    }}
                    labelFormatter={(day) => financialMonth.isDefault
                      ? t('dashboard.day', { day })
                      : new Date(`${dateOfDay(Number(day))}T00:00:00`).toLocaleDateString(dateLocale)}
                    contentStyle={{
                      background: 'var(--card)',
                      color: 'var(--foreground)',
                      border: '1px solid var(--border)',
                      borderRadius: '0.75rem',
                      boxShadow: '0 4px 12px rgba(0,0,0,0.08)',
                      fontSize: '12px',
                    }}
                  />
                  <Area
                    type="monotone"
                    dataKey="band"
                    stroke="none"
                    fill="var(--chart-muted)"
                    fillOpacity={0.22}
                    dot={false}
                    activeDot={false}
                    connectNulls={false}
                  />
                  <Area
                    type="monotone"
                    dataKey="current"
                    stroke="var(--chart-income)"
                    strokeWidth={2}
                    fill="url(#cumGrad)"
                    dot={false}
                    activeDot={{ r: 3, fill: 'var(--chart-income)' }}
                    connectNulls={false}
                  />
                  <Line
                    type="monotone"
                    dataKey={comparisonMonths.length === 1 ? 'comparison' : 'median'}
                    stroke="var(--chart-muted)"
                    strokeWidth={2}
                    strokeDasharray={comparisonMonths.length === 1 ? '5 3' : undefined}
                    dot={false}
                    activeDot={{ r: 3, fill: 'var(--chart-muted)' }}
                    connectNulls={false}
                  />
                </ComposedChart>
              </ResponsiveContainer>
            ) : (
              <p className="text-muted-foreground text-sm text-center py-12">{t('dashboard.noData')}</p>
            )}
          </div>
          {!balanceHistoryLoading && lastCurrentPoint && (() => {
            const footerDay = hoveredDay ?? lastDay
            const point = cumulativeData.find(d => d.day === footerDay)
            const comparisonValue = comparisonMonths.length === 1 ? point?.comparison : point?.median
            const rawDelta = point?.current != null && comparisonValue != null
              ? point.current - comparisonValue
              : null
            const formattedDelta = rawDelta == null ? '' : formatCurrency(Math.abs(rawDelta), userCurrency, locale)
            const footerDelta = formattedDelta === formatCurrency(0, userCurrency, locale) ? 0 : rawDelta
            // The axis shows dates once the month is not the calendar's, so "Day 10" needs one too.
            const dated = !financialMonth.isDefault
            const direction = footerDelta != null && footerDelta > 0 ? 'above' : footerDelta != null && footerDelta < 0 ? 'below' : 'equal'
            return (
              <div className="h-20 overflow-y-auto px-5 pb-4 pt-0 shrink-0">
                {point && footerDelta != null && (
                  <p className="text-xs text-muted-foreground">
                    {t(comparisonMonths.length === 1 ? 'dashboard.balanceFlowVsMonth' : 'dashboard.balanceFlowVsMedian', {
                      context: dated ? `${direction}Dated` : direction,
                      day: point.day,
                      date: new Date(`${dateOfDay(point.day)}T00:00:00`).toLocaleDateString(dateLocale, { day: 'numeric', month: 'short' }),
                      month: financialMonth.label(comparisonMonths[0], uiLocale),
                      median: mask(formatCurrency(comparisonValue, userCurrency, locale)),
                      delta: mask(formattedDelta),
                    })}
                    {footerDelta !== 0 && (
                      <>
                        {' '}
                        <span className={footerDelta > 0 ? 'text-emerald-600' : 'text-rose-500'} aria-hidden="true">
                          {footerDelta > 0 ? '\u25B2' : '\u25BC'}
                        </span>
                      </>
                    )}
                  </p>
                )}
              </div>
            )
          })()}
        </div>
    ),
    'goals': (
      goalsSummary && goalsSummary.length > 0 && (
        <div className="bg-card rounded-xl border border-border shadow-sm">
          <div className="px-5 py-4 border-b border-border flex items-center justify-between">
            <p className="text-sm font-semibold text-foreground">{t('goals.dashboardTitle')}</p>
            <Link to="/goals" className="text-xs font-medium text-primary hover:underline">
              {t('goals.viewAll')} <span aria-hidden="true" className="rtl-mirror">&rarr;</span>
            </Link>
          </div>
          <div className="divide-y divide-border">
            {goalsSummary.map((goal) => {
              const isDebtPayoff = isDebtPayoffGoal(goal)
              const remaining = goalRemainingAmount(goal)
              const progressColor = goal.percentage >= 100
                ? 'bg-emerald-500'
                : goal.percentage >= 60
                  ? 'bg-blue-500'
                  : goal.percentage >= 30
                    ? 'bg-amber-400'
                    : 'bg-muted-foreground/30'
              const onTrackConfig: Record<string, { cls: string; key: string }> = {
                ahead: { cls: 'text-emerald-600', key: 'goals.onTrackAhead' },
                on_track: { cls: 'text-blue-600', key: 'goals.onTrackOnTrack' },
                behind: { cls: 'text-amber-600', key: 'goals.onTrackBehind' },
                overdue: { cls: 'text-rose-600', key: 'goals.onTrackOverdue' },
                achieved: { cls: 'text-emerald-600', key: 'goals.onTrackAchieved' },
              }
              const otc = goal.on_track ? onTrackConfig[goal.on_track] : null
              return (
                <div key={goal.id} className="px-5 py-3 flex items-center gap-4">
                  <CategoryIcon icon={goal.icon} color={goal.color} size="md" />
                  <div className="flex-1 min-w-0">
                    <div className="flex items-center justify-between gap-2 mb-1">
                      <span className="text-sm font-medium text-foreground truncate">{goal.name}</span>
                      <span className="text-xs font-bold tabular-nums text-foreground shrink-0">
                        {isDebtPayoff
                          ? remaining > 0
                            ? t(Number(goal.target_amount) < 0 ? 'goals.remainingToTarget' : 'goals.remainingDebt', {
                                amount: mask(formatCurrency(remaining, goal.currency, locale)),
                              })
                            : isDebtCleared(goal)
                              ? t('goals.debtPaidOff')
                              : t('goals.debtTargetReached')
                          : `${mask(formatCurrency(goal.current_amount, goal.currency, locale))} / ${mask(formatCurrency(goal.target_amount, goal.currency, locale))}`}
                      </span>
                    </div>
                    <div className="flex items-center gap-2">
                      <div className="flex-1 h-1.5 bg-muted/60 rounded-full overflow-hidden">
                        <div
                          className={`h-full rounded-full transition-all ${progressColor}`}
                          style={{ width: `${Math.min(Math.max(goal.percentage, 0), 100)}%` }}
                        />
                      </div>
                      <span className="text-[11px] font-bold tabular-nums text-muted-foreground shrink-0">
                        {mask(formatPercent(goal.percentage, locale, { digits: 0 }))}
                      </span>
                    </div>
                    <div className="flex items-center gap-3 mt-1 text-[11px] text-muted-foreground">
                      {goal.monthly_contribution != null && goal.monthly_contribution > 0 && (
                        <span className="tabular-nums">
                          {mask(formatCurrency(goal.monthly_contribution, goal.currency, locale))}{t('goals.perMonth')}
                        </span>
                      )}
                      {otc && (
                        <span className={`font-medium ${otc.cls}`}>{t(otc.key)}</span>
                      )}
                    </div>
                  </div>
                </div>
              )
            })}
          </div>
        </div>
      )
    ),
    'transactions': (
      <div>
        {/* One control bar for both views, so the switch never moves between them. */}
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <p className="text-sm font-semibold text-foreground">{t('dashboard.periodTransactions')}</p>
          <div className="flex items-center gap-3">
            <TransactionsViewSwitcher
              value={txViewMode}
              onChange={setTxViewMode}
              listLabel={t('transactions.listView')}
              calendarLabel={t('transactions.calendarView')}
            />
            {txViewMode === 'list' && (
              <button
                onClick={() => { setTxSortDesc(v => !v); setTxPage(1) }}
                className="flex items-center gap-1 text-xs text-muted-foreground hover:text-foreground transition-colors cursor-pointer"
              >
                <ArrowUpDown size={13} />
                {txSortDesc ? t('dashboard.sortNewest') : t('dashboard.sortOldest')}
              </button>
            )}
          </div>
        </div>

        {txViewMode === 'calendar' && (
          <TransactionCalendarView
            calendar={calendarData}
            isLoading={calendarLoading}
            locale={locale}
            dateLocale={dateLocale}
            mask={mask}
            selectedDate={calendarSelectedDate}
            onSelectedDateChange={setCalendarSelectedDate}
            onOpenTransaction={handleOpenCalendarTransaction}
            accounts={accountsList}
            userCurrency={userCurrency}
            dateBasis={calendarDateBasis}
            onDateBasisChange={setCalendarDateBasis}
          />
        )}

        {txViewMode === 'list' && (
          <div className="bg-card rounded-xl border border-border shadow-sm overflow-hidden">
            {txListLoading ? (
              <div className="p-5 space-y-3">
                {Array.from({ length: 5 }).map((_, i) => (
                  <Skeleton key={i} className="h-10 w-full" />
                ))}
              </div>
            ) : pagedRows.length > 0 ? (
              <>
                {isMobile ? (
                  <div>
                    {pagedRows.map((row) => (
                      <div
                        key={row.key}
                        className={`flex items-center gap-3 ps-3 pe-3 py-3 border-b border-border last:border-0 bg-card ${row.isProjected ? '' : 'cursor-pointer active:bg-muted/60'
                          }`}
                        onClick={() => {
                          if (row.isProjected) return
                          if (row.isShared) {
                            if (row.groupId) navigate(`/groups/${row.groupId}`)
                            return
                          }
                          const tx = currentMonthTxs?.items.find((t) => t.id === row.key)
                          if (tx) { setEditingTx(tx); setDialogOpen(true) }
                        }}
                      >
                        {/* Category Icon */}
                        <div className="shrink-0">
                          {row.splitSource
                            ? <TransactionCategoryIcon tx={row.splitSource} size="md" />
                            : <CategoryIcon icon={row.categoryIcon} color={row.categoryColor} size="md" />}
                        </div>

                        {/* Content */}
                        <div className="min-w-0 flex-1">
                          <div className="flex flex-wrap items-center gap-x-1.5 gap-y-0.5">
                            <p className="line-clamp-2 min-w-0 basis-full break-words text-sm font-semibold leading-tight text-foreground">{row.description}</p>
                            {row.splitSource && <CategorySplitBadge tx={row.splitSource} compact className="shrink-0 text-[9px] px-1" />}
                            {row.groupId && (
                              <span className="max-w-full break-words rounded-md border border-violet-200 bg-violet-50 px-1 py-0.5 text-[9px] font-semibold uppercase tracking-wide text-violet-700 dark:border-violet-900 dark:bg-violet-950/40 dark:text-violet-300">
                                {row.isShared && row.parentOwnerName
                                  ? t('splitGroups.sharedShortBadgeAuthor', { author: row.parentOwnerName })
                                  : row.groupName ?? t('splitGroups.sharedShortBadge')}
                              </span>
                            )}
                            <PaybackBadge tx={row} />
                            {row.isProjected && (
                              <ProjectedTransactionBadge />
                            )}
                            {row.installmentNumber != null && row.totalInstallments != null && (
                              <span className="inline-flex items-center text-[9px] font-bold tabular-nums text-amber-700 dark:text-amber-400 bg-amber-100 dark:bg-amber-500/20 border border-amber-200 dark:border-amber-500/30 px-1 py-0.5 rounded-full shrink-0">
                                {row.installmentNumber}/{row.totalInstallments}
                              </span>
                            )}
                            {row.showPendingBadge && (
                              <span
                                title={t('transactions.pending')}
                                className="shrink-0 inline-flex items-center justify-center rounded-full border border-amber-200 bg-amber-50 p-0.5 dark:border-amber-500/30 dark:bg-amber-500/10"
                              >
                                <Clock size={12} className="text-amber-500" role="img" aria-label={t('transactions.pending')} />
                              </span>
                            )}
                            {row.isIgnored && (
                              <EyeClosed className="h-3 w-3 text-gray-500 shrink-0" />
                            )}
                            {row.attachmentCount > 0 && (
                              <Paperclip size={11} className="text-muted-foreground shrink-0" />
                            )}
                          </div>
                          {row.accountId && (() => {
                            const acc = accountsList?.find((a) => a.id === row.accountId)
                            if (!acc) return null
                            return (
                              <div className="flex items-center gap-1.5 mt-0.5">
                                <AccountIcon account={acc} size="xs" />
                                <span className="text-xs text-muted-foreground truncate">{getAccountName(acc)}</span>
                              </div>
                            )
                          })()}
                          {!row.accountId && (
                            <p className="text-xs text-muted-foreground mt-0.5">{formatDate(row.date, dateLocale)}</p>
                          )}
                          {row.txRef && <ReportingDateBadge tx={row.txRef} locale={dateLocale} />}
                        </div>

                        {/* Amount */}
                        <div className="shrink-0 text-end">
                          <span className={`text-sm font-bold tabular-nums ${row.isIgnored ? 'text-gray-500' : row.type === 'credit' ? 'text-emerald-600' : 'text-rose-500'}`}>
                            {mask(ltrAmount(`${row.isIgnored ? ' ' : row.type === 'credit' ? '+' : '\u2212'}${formatCurrency(Math.abs(row.amount), row.currency, locale)}`))}
                          </span>
                          {row.isShared && row.parentTotal != null && (
                            <div className="text-[10px] text-muted-foreground tabular-nums mt-0.5">
                              {t('splitGroups.sharedRowParent', {
                                total: formatCurrency(Math.abs(row.parentTotal), row.currency, locale),
                              })}
                            </div>
                          )}
                          {!row.isShared && row.ownerShare != null && (
                            <div className="text-[10px] text-muted-foreground tabular-nums mt-0.5">
                              {t('splitGroups.ownerRowYourShare', {
                                share: formatCurrency(Math.abs(row.ownerShare), row.currency, locale),
                              })}
                            </div>
                          )}
                          {!row.isShared && row.currency !== userCurrency && row.amountPrimary != null && (
                            <div className="text-[10px] text-muted-foreground tabular-nums mt-0.5">
                              {mask(formatCurrency(Math.abs(row.amountPrimary), userCurrency, locale))}
                            </div>
                          )}
                        </div>
                      </div>
                    ))}
                  </div>
                ) : (
                  <Table>
                    <TableHeader>
                      <TableRow className="border-b border-border hover:bg-transparent">
                        <TableHead className="ps-5 text-xs font-medium text-muted-foreground hidden sm:table-cell">{t('transactions.date')}</TableHead>
                        <TableHead className="text-xs font-medium text-muted-foreground">{t('transactions.description')}</TableHead>
                        <TableHead className="text-xs font-medium text-muted-foreground hidden sm:table-cell">{t('transactions.account')}</TableHead>
                        <TableHead className="pe-5 text-end text-xs font-medium text-muted-foreground">{t('transactions.amount')}</TableHead>
                      </TableRow>
                    </TableHeader>
                    <TableBody>
                      {pagedRows.map((row) => (
                        <TableRow
                          key={row.key}
                          className={`border-b border-border last:border-0 ${row.isProjected
                            ? ''
                            : row.isShared
                              ? 'cursor-pointer hover:bg-muted'
                              : 'cursor-pointer hover:bg-muted'
                            }`}
                          onClick={() => {
                            if (row.isProjected) return
                            if (row.isShared) {
                              // Shared rows belong to another user — open the
                              // group instead of the (locked) edit dialog.
                              if (row.groupId) navigate(`/groups/${row.groupId}`)
                              return
                            }
                            const tx = currentMonthTxs?.items.find((t) => t.id === row.key)
                            if (tx) { setEditingTx(tx); setDialogOpen(true) }
                          }}
                        >
                          <TableCell className="py-2.5 ps-5 text-sm text-muted-foreground tabular-nums whitespace-nowrap hidden sm:table-cell">
                            {formatDate(row.date, dateLocale)}
                          </TableCell>
                          {/* w-full max-w-0: the cell takes the free width and lets the description truncate in it */}
                          <TableCell className="py-2.5 ps-5 sm:ps-0 w-full max-w-0">
                            <div className="flex items-center gap-3">
                              {row.splitSource
                                ? <TransactionCategoryIcon tx={row.splitSource} size="lg" />
                                : <CategoryIcon icon={row.categoryIcon} color={row.categoryColor} size="lg" />}
                              <div className="min-w-0">
                                <div className="flex items-center gap-2">
                                  <p className="min-w-0 text-sm font-semibold text-foreground truncate">{row.description}</p>
                                  {row.splitSource && <CategorySplitBadge tx={row.splitSource} className="shrink-0" />}
                                  {row.groupId && (
                                    <span className="inline-flex items-center px-1.5 py-0.5 rounded text-[10px] font-semibold bg-violet-100 text-violet-700 dark:bg-violet-950/40 dark:text-violet-300 shrink-0 uppercase tracking-wide">
                                      {row.isShared && row.parentOwnerName
                                        ? t('splitGroups.sharedShortBadgeAuthor', { author: row.parentOwnerName })
                                        : row.groupName ?? t('splitGroups.sharedShortBadge')}
                                    </span>
                                  )}
                                  <PaybackBadge tx={row} />
                                  {row.isProjected && (
                                    <ProjectedTransactionBadge />
                                  )}
                                  {row.installmentNumber != null && row.totalInstallments != null && (
                                    <span className="inline-flex items-center text-[10px] font-bold tabular-nums text-amber-700 dark:text-amber-400 bg-amber-100 dark:bg-amber-500/20 border border-amber-200 dark:border-amber-500/30 px-1.5 py-0.5 rounded-full shrink-0">
                                      {row.installmentNumber}/{row.totalInstallments}
                                    </span>
                                  )}
                                  {row.showPendingBadge && (
                                    <span
                                      title={t('transactions.pending')}
                                      className="shrink-0 inline-flex items-center justify-center rounded-full border border-amber-200 bg-amber-50 p-0.5 dark:border-amber-500/30 dark:bg-amber-500/10"
                                    >
                                      <Clock size={12} className="text-amber-500" role="img" aria-label={t('transactions.pending')} />
                                    </span>
                                  )}
                                  {row.isIgnored && (
                                    <span className="ms-2 inline-flex items-center gap-1 text-xs text-gray-600 font-normal bg-gray-100 border border-gray-200 rounded px-1.5 py-0.5">
                                      <EyeClosed className="h-3 w-3" />
                                      {t('transactions.ignored')}
                                      <span title={t('transactions.ignoreTransferHint')}><HelpCircle className="h-3 w-3 text-blue-400" /></span>
                                    </span>
                                  )}
                                  {row.attachmentCount > 0 && (
                                    <Paperclip size={12} className="text-muted-foreground shrink-0" />
                                  )}
                                </div>
                                {row.txRef && <ReportingDateBadge tx={row.txRef} locale={dateLocale} />}
                                <p className="text-xs text-muted-foreground sm:hidden">{formatDate(row.date, dateLocale)}</p>
                              </div>
                            </div>
                          </TableCell>
                          <TableCell className="py-2.5 text-sm text-muted-foreground hidden sm:table-cell">
                            {(() => {
                              const acc = row.accountId
                                ? accountsList?.find((a) => a.id === row.accountId)
                                : undefined
                              if (!acc) return <span className="text-muted-foreground">—</span>
                              return (
                                <span className="flex items-center gap-2 min-w-0">
                                  <AccountIcon account={acc} size="sm" />
                                  <span className="truncate">{getAccountName(acc)}</span>
                                </span>
                              )
                            })()}
                          </TableCell>
                          <TableCell className="py-2.5 pe-5 text-end">
                            <span className={`text-sm font-semibold tabular-nums ${row.isIgnored ? 'text-gray-500' : row.type === 'credit' ? 'text-emerald-600' : 'text-rose-500'}`}>
                              {mask(ltrAmount(`${row.isIgnored ? ' ' : row.type === 'credit' ? '+' : '-'}${formatCurrency(Math.abs(row.amount), row.currency, locale)}`))}
                            </span>
                            {row.isShared && row.parentTotal != null && (
                              <span className="block text-[10px] text-muted-foreground tabular-nums">
                                {t('splitGroups.sharedRowParent', {
                                  total: formatCurrency(Math.abs(row.parentTotal), row.currency, locale),
                                })}
                              </span>
                            )}
                            {!row.isShared && row.ownerShare != null && (
                              <span className="block text-[10px] text-muted-foreground tabular-nums">
                                {t('splitGroups.ownerRowYourShare', {
                                  share: formatCurrency(Math.abs(row.ownerShare), row.currency, locale),
                                })}
                              </span>
                            )}
                            {!row.isShared && row.currency !== userCurrency && row.amountPrimary != null && (
                              <span className="block text-[10px] text-muted-foreground tabular-nums">
                                {mask(formatCurrency(Math.abs(row.amountPrimary), userCurrency, locale))}
                              </span>
                            )}
                          </TableCell>
                        </TableRow>
                      ))}
                    </TableBody>
                  </Table>
                )}
                {allDisplayRows.length > 10 && (
                  <div className="flex flex-col sm:flex-row items-center justify-between gap-4 px-5 py-4 border-t border-border">
                    <div className="hidden sm:block w-32" />
                    {txTotalPages > 1 ? (
                      <div className="flex items-center justify-center gap-2">
                        <Button
                          variant="outline"
                          size="sm"
                          disabled={shownTxPage <= 1}
                          onClick={() => setTxPage(shownTxPage - 1)}
                        >
                          {t('dashboard.previous')}
                        </Button>
                        <span className="text-sm text-muted-foreground">
                          {shownTxPage} / {txTotalPages}
                        </span>
                        <Button
                          variant="outline"
                          size="sm"
                          disabled={shownTxPage >= txTotalPages}
                          onClick={() => setTxPage(shownTxPage + 1)}
                        >
                          {t('dashboard.next')}
                        </Button>
                      </div>
                    ) : (
                      <div className="hidden sm:block" />
                    )}

                    <div className="flex items-center gap-2">
                      <span className="text-xs text-muted-foreground">{t('common.rowsPerPage', 'Rows per page')}</span>
                      <Select
                        value={String(txPerPage)}
                        onValueChange={(val) => {
                          const nextLimit = Number(val)
                          setTxPerPage(nextLimit)
                          setTxPage(1)
                          try {
                            localStorage.setItem('securo.dashboard.pageSize', String(nextLimit))
                          } catch {
                            // ignored
                          }
                        }}
                      >
                        <SelectTrigger className="w-[70px] h-8 text-xs">
                          <SelectValue placeholder={txPerPage} />
                        </SelectTrigger>
                        <SelectContent>
                          <SelectItem value="10">10</SelectItem>
                          <SelectItem value="20">20</SelectItem>
                          <SelectItem value="50">50</SelectItem>
                          <SelectItem value="100">100</SelectItem>
                        </SelectContent>
                      </Select>
                    </div>
                  </div>
                )}
              </>
            ) : (
              <p className="text-muted-foreground text-sm text-center py-8">{t('dashboard.noTransactions')}</p>
            )}
          </div>
        )}
      </div>
    ),
  }

  return (
    <div>
      {/* Header */}
      <PageHeader
        section={greeting}
        title={financialMonth.label(selectedMonth, uiLocale).replace(/^\w/, c => c.toUpperCase())}
        action={
          <div className="flex flex-wrap items-center gap-1">
            <div className={cn('flex-1 sm:flex-none', financialMonth.isDefault ? 'min-w-max' : 'min-w-0 basis-56 sm:min-w-max sm:basis-auto')}>
              <MonthStepper
                value={selectedMonth}
                onChange={setSelectedMonth}
                locale={uiLocale}
                formatLabel={financialMonth.isDefault ? undefined : financialMonth.label}
                prevLabel={t('transactions.monthPrevious')}
                nextLabel={t('transactions.monthNext')}
              />
            </div>
            <PageRefreshButton
              onRefresh={() => queryClient.refetchQueries({ type: 'active' })}
              refreshing={summaryFetching}
            />
            <Tooltip>
              <TooltipTrigger asChild>
                <Button
                  variant={editing ? 'secondary' : 'outline'}
                  size="icon"
                  className="!size-9"
                  aria-label={t('library.customizeDashboard')}
                  aria-pressed={editing}
                  onClick={() => setEditing((on) => !on)}
                >
                  <LayoutDashboard size={16} />
                </Button>
              </TooltipTrigger>
              <TooltipContent>{t('library.customizeDashboard')}</TooltipContent>
            </Tooltip>
          </div>
        }
      />

      {!editing && <GettingStartedCard />}

      {editing && (
        <div className="mb-6 flex flex-wrap items-center justify-between gap-3 rounded-xl border bg-card px-4 py-3 shadow-sm">
          <p className="text-sm text-muted-foreground">{t('library.editingDashboard')}</p>
          <div className="flex flex-wrap items-center gap-2">
            {dashboardLayout.isCustom && (
              <Button variant="ghost" size="sm" onClick={dashboardLayout.reset}>
                <RotateCcw size={14} className="me-1" />
                {t('library.restoreDefault')}
              </Button>
            )}
            <Button variant="outline" size="sm" onClick={() => openLibrary('widgets')}>
              <Plus size={14} className="me-1" />
              {t('library.addWidget')}
            </Button>
            <Button size="sm" onClick={() => setEditing(false)}>
              <Check size={14} className="me-1" />
              {t('library.done')}
            </Button>
          </div>
        </div>
      )}

      {!dashboardLayout.ready ? (
        <div className="grid grid-cols-1 gap-5 lg:grid-cols-2" aria-hidden>
          <Skeleton className="h-56 rounded-xl lg:col-span-2" />
          <Skeleton className="h-[380px] rounded-xl" />
          <Skeleton className="h-[380px] rounded-xl" />
        </div>
      ) : (
      <WidgetGrid
        items={gridItems}
        entries={availableWidgets}
        content={widgetContent}
        editing={editing}
        onChange={(next) => dashboardLayout.save([...next, ...keptItems])}
        onAdd={() => openLibrary('widgets')}
      />
      )}


      <TransactionDrillDown
        filter={
          drillDown
            ? {
              ...drillDown,
              // Keep drill-downs consistent with the collection-scoped cards
              // they open from (e.g. "Categorize now").
              account_ids:
                drillDown.account_ids ?? acctIds,
              // Scoped cards count full amounts, so the share flags follow
              // the scope in effect now, even if the collection changed
              // while the panel was open.
              ownShare: drillDown.ownShare && !(drillDown.account_ids ?? acctIds),
              ownShareCredits: drillDown.ownShareCredits && !(drillDown.account_ids ?? acctIds),
            }
            : null
        }
        onClose={() => { openRequest.current++; setDrillDown(null) }}
        onTransactionClick={openFromDrillDown}
        quickCategorize={canWrite ? {
          categories: categoriesList ?? [],
          groups: categoryGroupsList ?? [],
          onCategorize: (tx, categoryId) =>
            quickCategorizeMutation.mutateAsync({ tx, categoryId }),
        } : undefined}
        accounts={accountsList}
      />

      <TransactionDialog
        open={dialogOpen}
        onClose={closeEditDialog}
        returnFocusRef={editorReturnFocus}
        transaction={editingTx}
        hasNext={!!editingTx && !!nextInQueue(editingTx.id)}
        categories={categoriesList ?? []}
        categoryGroups={categoryGroupsList ?? []}
        accounts={accountsList ?? []}
        onSave={(data, _recurring, _installment, _files, action) => {
          if (editingTx) updateMutation.mutate({ id: editingTx.id, ...data, action })
        }}
        onDelete={editingTx ? (applyTo) => deleteMutation.mutate({ id: editingTx.id, applyTo }) : undefined}
        onUnlinkTransfer={(pairId) => unlinkTransferMutation.mutate(pairId)}
        onCreateRule={(tx) => {
          closeEditDialog()
          handleCreateRuleFromTransaction(tx)
        }}
        loading={updateMutation.isPending || loadingNext || deleteMutation.isPending || unlinkTransferMutation.isPending}
        error={updateMutation.error ? extractApiError(updateMutation.error) : deleteMutation.error ? extractApiError(deleteMutation.error) : null}
        isSynced={editingTx?.source === 'sync'}
      />

      <RuleDialog
        key={createRuleOpen ? 'rule-open' : 'rule-closed'}
        open={createRuleOpen}
        onClose={() => { setCreateRuleOpen(false); setCreateRuleInitialData(undefined) }}
        rule={null}
        categories={categoriesList ?? []}
        categoryGroups={categoryGroupsList ?? []}
        accounts={(accountsList ?? []).map((a: { id: string; name: string; display_name?: string | null }) => ({ id: a.id, name: getAccountName(a) }))}
        payees={payeesList ?? []}
        onSave={(data) => createRuleMutation.mutate(data as Omit<Rule, 'id' | 'user_id'>)}
        loading={createRuleMutation.isPending}
        initialData={createRuleInitialData}
      />
    </div>
  )
}
