import { BarChart3, ChevronDown, ChevronRight, TrendingUp } from 'lucide-react'
import { BudgetCategoryTrend } from '@/components/budgets/budget-category-trend'
import { BudgetHeaderCharts } from '@/components/budgets/budget-header-charts'
import { headerAnalytics, categoryTrend, type TrendCategory } from '@/lib/budget-analytics'
import type { TrendPeriodMonths } from '@/types'
import { Hint } from '@/components/ui/tooltip'
import { Fragment, useEffect, useId, useMemo, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { useSearchParams } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'
import { AlertCircle, CalendarIcon, Copy as CopyIcon, Repeat, Sparkles } from 'lucide-react'
import { format } from 'date-fns'
import { useDisplayLocale, useDisplayLocaleSettled } from '@/hooks/use-display-locale'
import { readAmountField, type AmountFieldError, type AmountFieldReading } from '@/lib/amount-field'
import { monthLabel, monthRange, shiftMonth } from '@/lib/month-utils'
import { categories as categoriesApi, categoryGroups as groupsApi, budgets as budgetsApi, dashboard } from '@/lib/api'
import { extractApiError } from '@/lib/api-errors'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog'
import { Popover, PopoverTrigger, PopoverContent } from '@/components/ui/popover'
import { MonthPicker } from '@/components/ui/monthpicker'
import { Skeleton } from '@/components/ui/skeleton'
import { PageHeader } from '@/components/page-header'
import { BudgetSpendingProgress } from '@/components/budget-spending-progress'
import { BudgetCopyDialog } from '@/components/budget-copy-dialog'
import { TransactionDrillDown } from '@/components/transaction-drill-down'
import { CategoryIcon } from '@/components/category-icon'
import { usePrivacyMode } from '@/hooks/use-privacy-mode'
import { useAuth } from '@/contexts/auth-context'
import { useCollectionFilter } from '@/contexts/collection-filter-context'
import { useWorkspace } from '@/contexts/workspace-context'
import { useSidebarState } from '@/contexts/sidebar-state-context'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { cn } from '@/lib/utils'
import { useEffectiveTimezone } from '@/hooks/use-timezone'
import { resolveDateFnsLocale } from '@/lib/date-fns-locale'
import { budgetDisplayAmount, parseBudgetDraft, planBudgetChange } from '@/lib/budget-settings-utils'
import { todayInTimezone } from '@/lib/date-utils'
import { formatAmountInput, formatCurrency } from '@/lib/format'
import type { BudgetSuggestion, Category } from '@/types'

/** Months of history shown per category; suggestion amounts come from the backend average. */
const HISTORY_MONTHS = 6

const STEP_BUTTON = 'h-8 w-8 flex items-center justify-center rounded-lg border border-border bg-card text-muted-foreground hover:border-border hover:text-foreground transition-all text-base'

function SectionCard({ children }: { children: React.ReactNode }) {
  return (
    <div className="bg-card rounded-xl border border-border shadow-sm overflow-hidden">
      {children}
    </div>
  )
}

function SectionHeader({ title, description, action }: { title: string; description?: string; action?: React.ReactNode }) {
  return (
    <div className="px-4 sm:px-5 py-4 border-b border-border flex flex-wrap items-center justify-between gap-2">
      <div className="min-w-0">
        <p className="text-sm font-semibold text-foreground">{title}</p>
        {description && <p className="text-xs text-muted-foreground mt-0.5">{description}</p>}
      </div>
      {action}
    </div>
  )
}

/** Six small bars, oldest first, so a category's usual spend is visible at a glance. */
function SpendHistory({ values, labels }: { values: number[]; labels: string[] }) {
  const max = Math.max(...values, 1)
  return (
    <div className="hidden md:flex md:col-start-2 md:row-start-1 h-6 items-end gap-0.5" aria-hidden>
      {values.map((value, index) => (
        <Hint key={index} label={labels[index]}>
        <span
          className={`w-1.5 rounded-sm ${index === values.length - 1 ? 'bg-muted-foreground/60' : 'bg-muted-foreground/25'}`}
          style={{ height: `${Math.max(8, (value / max) * 100)}%` }}
        />
        </Hint>
      ))}
    </div>
  )
}


export default function BudgetsPage() {
  const { current } = useWorkspace()
  const { user } = useAuth()
  const preferences = 'securo:budget-view:' + user?.id + ':' + current?.id
  return <BudgetEditor key={preferences} preferences={preferences} />
}

function BudgetEditor({ preferences }: { preferences: string }) {
  const { t, i18n } = useTranslation()
  const id = useId()
  const { mask, privacyMode } = usePrivacyMode()
  const { user } = useAuth()
  const { canWrite } = useWorkspace()
  const { activeAccountIds } = useCollectionFilter()
  const noAccounts = activeAccountIds !== null && activeAccountIds.length === 0
  const timeZone = useEffectiveTimezone()
  const today = todayInTimezone(timeZone)
  const [searchParams, setSearchParams] = useSearchParams()
  const requestedMonth = searchParams.get('month')
  const validRequestedMonth = requestedMonth && /^\d{4}-(0[1-9]|1[0-2])$/.test(requestedMonth)
    ? requestedMonth
    : null
  const userCurrency = user?.preferences?.currency_display ?? 'USD'
  const locale = useDisplayLocale()
  const localeSettled = useDisplayLocaleSettled()
  const queryClient = useQueryClient()
  const [monthOverride, setMonthOverride] = useState<string | null>(() => validRequestedMonth)
  const selectedMonth = monthOverride ?? today.slice(0, 7)
  const [monthCalOpen, setMonthCalOpen] = useState(false)
  const [drillDown, setDrillDown] = useState<{ id: string; name: string; realizedOnly: boolean; month?: string } | null>(null)
  const [focusedCategoryId, setFocusedCategoryId] = useState<string | null>(null)
  const [suggestOpen, setSuggestOpen] = useState(false)
  const [copyOpen, setCopyOpen] = useState(false)
  const { collapsed: sidebarCollapsed } = useSidebarState()
  const [search, setSearch] = useState('')
  const [filter, setFilter] = useState<'all' | 'planned' | 'unplanned' | 'over' | 'inactive'>('all')
  const [suggestMonths, setSuggestMonths] = useState(3)
  const [suggestRecurring, setSuggestRecurring] = useState(false)
  const [suggestEdits, setSuggestEdits] = useState<Record<string, { checked?: boolean; amount?: string }>>({})
  const uiLocale = i18n.resolvedLanguage ?? i18n.language
  const dateFnsLocale = resolveDateFnsLocale(uiLocale)
  const monthParam = `${selectedMonth}-01`
  const monthTitle = monthLabel(selectedMonth, uiLocale).replace(/^\p{L}/u, (letter) => letter.toLocaleUpperCase(uiLocale))
  const selectMonth = (nextMonth: string) => {
    setMonthOverride(nextMonth)
    const next = new URLSearchParams(searchParams)
    next.set('month', nextMonth)
    setSearchParams(next)
  }
  // Drafts are per month: switching month starts from what is saved there.
  type DraftState = { month: string; drafts: Record<string, string>; recurring: Record<string, boolean> }
  const emptyDrafts = (): DraftState => ({ month: selectedMonth, drafts: {}, recurring: {} })
  const [draftState, setDraftState] = useState<DraftState>(emptyDrafts)
  const current = draftState.month === selectedMonth ? draftState : emptyDrafts()
  const drafts = current.drafts

  const fmt = (amount: number) => mask(formatCurrency(amount, userCurrency, locale))
  const fmtPercent = (percentage: number) => mask((percentage / 100).toLocaleString(locale, {
    style: 'percent', minimumFractionDigits: 1, maximumFractionDigits: 1,
  }))

  const { data: budgetsList, isLoading: budgetsLoading, isFetching: budgetsFetching, isError: budgetsError, error: budgetsLoadError, refetch: refetchBudgets } = useQuery({
    queryKey: ['budgets', selectedMonth],
    queryFn: () => budgetsApi.list(monthParam),
  })
  const { data: spending, isPending: spendingPending, isError: spendingError, refetch: refetchSpending } = useQuery({
    queryKey: ['dashboard', 'spending', selectedMonth, activeAccountIds],
    queryFn: () => dashboard.spendingByCategory(monthParam, activeAccountIds ?? undefined),
    enabled: !noAccounts,
  })
  const spendingAvailable = noAccounts || (!spendingPending && !spendingError)
  const spendingByCategory = new Map(
    (noAccounts ? [] : spending ?? []).map((item) => [item.category_id, item.projected_total]),
  )
  const { data: budgetSeries } = useQuery({
    queryKey: ['budgets', 'series'],
    queryFn: () => budgetsApi.list(),
  })
  const { data: categoriesList, isLoading: categoriesLoading, isError: categoriesError, error: categoriesLoadError, refetch: refetchCategories } = useQuery({
    queryKey: ['categories', 'management'],
    queryFn: categoriesApi.listIncludingHidden,
  })
  const { data: groupsList, isLoading: groupsLoading, isError: groupsError, error: groupsLoadError, refetch: refetchGroups } = useQuery({
    queryKey: ['category-groups', 'management'],
    queryFn: groupsApi.listIncludingHidden,
  })
  const { data: suggestionData, isPending: suggestionsPending, isError: suggestionsError } = useQuery({
    queryKey: ['budgets', 'suggestions', monthParam, suggestMonths],
    queryFn: () => budgetsApi.suggestions(monthParam, suggestMonths),
  })
  const [initialView] = useState(() => {
    try {
      const view = JSON.parse(localStorage.getItem(preferences) ?? '{}')
      return {
        charts: view.charts !== false,
        collapsed: Array.isArray(view.collapsed) ? view.collapsed.filter((v: unknown) => typeof v === 'string') : [],
      }
    } catch { return { charts: true, collapsed: [] } }
  })
  const [charts, setCharts] = useState(initialView.charts)
  const [sort, setSort] = useState('default')
  const [period, setSelectedPeriod] = useState<TrendPeriodMonths>(() => {
    try {
      const saved = Number(localStorage.getItem('securo:budget-timeframe-months'))
      return saved === 3 || saved === 12 ? saved : 6
    } catch {
      return 6
    }
  })
  const setPeriod = (months: TrendPeriodMonths) => {
    setSelectedPeriod(months)
    try {
      localStorage.setItem('securo:budget-timeframe-months', String(months))
    } catch {
      // The selection still works when browser storage is disabled.
    }
  }
  const [expanded, setExpanded] = useState<string[]>([])
  const [savedGroups, setSavedGroups] = useState<string[]>(initialView.collapsed)
  const [filteredGroups, setFilteredGroups] = useState<string[]>([])
  const filtering = filter !== 'all' || !!search
  const collapsed = filtering ? filteredGroups : savedGroups
  const setCollapsed = filtering ? setFilteredGroups : setSavedGroups
  useEffect(() => {
    try { localStorage.setItem(preferences, JSON.stringify({ charts, collapsed: savedGroups })) } catch { /* Storage disabled */ }
  }, [charts, savedGroups, preferences])
  const historyMonthKeys = useMemo(
    () => Array.from({ length: HISTORY_MONTHS }, (_, index) => shiftMonth(selectedMonth, -(index + 1))),
    [selectedMonth],
  )
  // Same query as the budget overview's history, so the two pages share the cache.
  const { data: older, isError: olderError, refetch: retryOlder } = useQuery({
    queryKey: ['budgets', 'older', selectedMonth],
    enabled: period === 12,
    queryFn: () => Promise.all(Array.from({ length: 5 }, (_, i) =>
      budgetsApi.comparison(shiftMonth(selectedMonth, -7 - i) + '-01'))),
  })
  const { data: history, isError: historyError, refetch: retryHistory } = useQuery({
    queryKey: ['budgets', 'history', selectedMonth],
    queryFn: async () => Promise.all(historyMonthKeys.map((key) => budgetsApi.comparison(`${key}-01`))),
  })
  const {
    data: comparisonList,
    isPending: comparisonPending,
    isError: comparisonError,
    refetch: refetchComparison,
  } = useQuery({
    queryKey: ['budgets', 'comparison', selectedMonth],
    queryFn: () => budgetsApi.comparison(monthParam),
  })
  const budgetByCategory = useMemo(
    () => new Map((budgetsList ?? []).map((budget) => [budget.category_id, budget])),
    [budgetsList],
  )
  const savedAmount = (categoryId: string) => {
    const budget = budgetByCategory.get(categoryId)
    return budget ? budgetDisplayAmount(budget) : 0
  }
  const draftFor = (categoryId: string) => drafts[categoryId] ?? (savedAmount(categoryId) > 0 ? formatAmountInput(savedAmount(categoryId), locale) : '')
  // New budgets repeat every month unless switched off, like the old add dialog's default.
  const recurringFor = (categoryId: string) => current.recurring[categoryId] ?? budgetByCategory.get(categoryId)?.is_recurring ?? true
  const parsedDraftFor = (categoryId: string) => parseBudgetDraft(draftFor(categoryId), locale)
  const planFor = (categoryId: string) => {
    const amount = parsedDraftFor(categoryId)
    if (amount === null) return []
    return planBudgetChange({
      categoryId,
      amount,
      recurring: recurringFor(categoryId),
      current: budgetByCategory.get(categoryId),
      series: (budgetSeries ?? []).filter((budget) => budget.category_id === categoryId),
      month: monthParam,
    })
  }
  // Include hidden categories/groups because existing budgets still count in reports.
  // Transfers and ignored categories never get a budget.
  const sections = useMemo(() => {
    const budgetable = (category: Category) => !category.treat_as_transfer && !category.is_ignored
    const grouped = (groupsList ?? [])
      .map((group) => ({ id: group.id, name: group.name, categories: group.categories.filter(budgetable) }))
      .filter((group) => group.categories.length > 0)
    const groupedCategoryIds = new Set(grouped.flatMap((group) => group.categories.map((category) => category.id)))
    const ungrouped = (categoriesList ?? []).filter((category) => !groupedCategoryIds.has(category.id) && budgetable(category))
    return ungrouped.length ? [...grouped, { id: 'ungrouped', name: t('budgets.otherCategories'), categories: ungrouped }] : grouped
  }, [groupsList, categoriesList, t])
  const allCategories = useMemo(() => sections.flatMap(section => section.categories), [sections])

  const byCategory = new Map(comparisonList?.map(row => [row.category_id, row]))
  // Filter by saved limits so typing never removes the row under the cursor.
  const query = search.trim().toLocaleLowerCase(uiLocale)
  const visibleSections = sections.map(section => ({
    ...section,
    categories: section.categories.filter(category => {
      if (![category.name, section.name].some(name => name.toLocaleLowerCase(uiLocale).includes(query))) return false
      const actual = Number(byCategory.get(category.id)?.actual_amount ?? 0)
      const limit = savedAmount(category.id)
      switch (filter) {
        case 'planned': return limit > 0
        case 'unplanned': return !limit && actual > 0
        case 'over': return limit > 0 && actual > limit
        case 'inactive': return actual === 0
        default: return true
      }
    }).sort((a, b) => sort === 'actual'
      ? Number(byCategory.get(b.id)?.actual_amount ?? 0) - Number(byCategory.get(a.id)?.actual_amount ?? 0)
      : 0),
  })).filter(section => section.categories.length > 0)
  const visibleIds = visibleSections.flatMap(section => section.categories.map(category => category.id))
  const visibleGroups = visibleSections.map(section => section.id)
  const preview = useMemo(() => {
    if (!comparisonList || !Object.keys(drafts).length) return comparisonList
    const rows = new Map(comparisonList.map(row => [row.category_id, row]))
    for (const category of allCategories) {
      const draft = drafts[category.id]
      if (draft === undefined) continue
      const limit = parseBudgetDraft(draft, locale)
      if (limit === null) continue
      const row = rows.get(category.id)
      rows.set(category.id, {
        category_id: category.id, category_name: category.name, category_icon: category.icon,
        category_color: category.color, group_id: category.group_id, group_name: null,
        actual_amount: 0, projected_amount: 0, prev_month_amount: 0, projected_prev_month_amount: 0,
        is_recurring: false, ...row, budget_amount: limit,
        percentage_used: limit ? Number(row?.projected_amount ?? 0) * 100 / limit : null,
      })
    }
    return [...rows.values()]
  }, [comparisonList, drafts, locale, allCategories])
  const comparison = useMemo(() => {
    if (!preview) return null

    const budgeted = preview.filter((row) => (row.budget_amount ?? 0) > 0)
    const unbudgeted = preview.filter(
      (row) => Number(row.budget_amount ?? 0) <= 0 && Number(row.actual_amount) > 0,
    )
    const totalPlanned = budgeted.reduce((sum, row) => sum + Number(row.budget_amount ?? 0), 0)
    // Includes budgeted and unbudgeted actual spending, as defined by the budget context.
    const totalRealized = preview.reduce((sum, row) => sum + Number(row.actual_amount ?? 0), 0)
    const totalUnbudgeted = unbudgeted.reduce((sum, row) => sum + Number(row.actual_amount ?? 0), 0)
    const statuses = budgeted.reduce(
      (counts, row) => {
        // The API's percentage uses projected spending, as on the dashboard.
        const usage = row.percentage_used ?? 0
        if (usage > 100) counts.exceeded += 1
        else if (usage >= 80) counts.alert += 1
        else counts.within += 1
        return counts
      },
      { within: 0, alert: 0, exceeded: 0 },
    )

    return {
      unbudgeted,
      totalPlanned,
      totalRealized,
      totalUnbudgeted,
      available: totalPlanned - totalRealized,
      executionRate: totalPlanned > 0 ? (totalRealized / totalPlanned) * 100 : 0,
      statuses,
    }
  }, [preview])

  // Only plan categories the user edited in this month. Merely opening a
  // month must never turn stored zero tombstones into delete operations.
  const dirtyCategoryIds = new Set([...Object.keys(drafts), ...Object.keys(current.recurring)])
  const edited = allCategories.filter(c => dirtyCategoryIds.has(c.id))
  const changes = edited.filter(c => planFor(c.id).length > 0)
  const operations = changes.flatMap(c => planFor(c.id))
  const changedCategories = new Set(changes.map(c => c.id))
  const invalidCategories = new Set(allCategories.filter((category) => parsedDraftFor(category.id) === null).map((category) => category.id))
  const totalBudget = allCategories.reduce((sum, category) => sum + (parsedDraftFor(category.id) ?? savedAmount(category.id)), 0)
  // An amount the user never typed stays undefined, so it is written in the
  // display format as it stands now, also after a checkbox was toggled while
  // the number format was still loading.
  const rowFor = (suggestion: BudgetSuggestion) => {
    const edit = suggestEdits[suggestion.category_id]
    return {
      checked: edit?.checked ?? !suggestion.existing_budget,
      amount: edit?.amount ?? formatAmountInput(Number(suggestion.suggested_amount), locale),
    }
  }
  // A checked row left blank is refused too, instead of being dropped from
  // the batch without a word.
  const suggestionReading = (suggestion: BudgetSuggestion): AmountFieldReading => {
    const reading = readAmountField(rowFor(suggestion).amount, locale, { allowNegative: false })
    return reading.value === null && reading.error === null ? { value: null, error: 'invalid' } : reading
  }
  const suggestionByCategory = new Map((suggestionData?.suggestions ?? []).map((suggestion) => [suggestion.category_id, suggestion]))
  const suggestable = (suggestionData?.suggestions ?? []).filter((suggestion) => !suggestion.existing_budget)
  const batchItems = suggestable.filter((suggestion) => {
    const value = suggestionReading(suggestion).value
    return rowFor(suggestion).checked && value !== null && value > 0
  })
  // A checked row whose text does not read as an amount keeps Create off,
  // instead of being left out of the batch without a word.
  const suggestionsInvalid = suggestable.some((suggestion) => rowFor(suggestion).checked && suggestionReading(suggestion).error !== null)
  const amountErrorText = (error: AmountFieldError | null) =>
    error === 'tooLarge' ? t('budgets.amountTooLarge') : t('budgets.invalidAmount')

  const updateDrafts = (change: (state: DraftState) => Partial<DraftState>) =>
    setDraftState((state) => {
      const base = state.month === selectedMonth ? state : emptyDrafts()
      return { ...base, ...change(base) }
    })
  const setDraft = (categoryId: string, value: string) =>
    updateDrafts((state) => ({ drafts: { ...state.drafts, [categoryId]: value } }))
  const toggleRecurring = (categoryId: string) =>
    updateDrafts((state) => ({ recurring: { ...state.recurring, [categoryId]: !recurringFor(categoryId) } }))

  const saveMutation = useMutation({
    mutationFn: async () => {
      // Apply each category's operations in the order planned by planBudgetChange.
      for (const operation of operations) {
        if (operation.type === 'create') await budgetsApi.create(operation.data)
        else if (operation.type === 'update') await budgetsApi.update(operation.id, operation.data)
        else await budgetsApi.delete(operation.id)
      }
    },
    onSuccess: () => {
      setDraftState(emptyDrafts())
      toast.success(t('budgets.saved'))
    },
    onError: (error: unknown) => toast.error(extractApiError(error, t('common.error'))),
    // Even a partly failed save changed some budgets; show what is stored now.
    onSettled: () => queryClient.invalidateQueries({ queryKey: ['budgets'] }),
  })

  const batchMutation = useMutation({
    mutationFn: () => budgetsApi.createBatch({
      month: monthParam,
      is_recurring: suggestRecurring,
      items: batchItems.map((suggestion) => ({
        category_id: suggestion.category_id,
        amount: suggestionReading(suggestion).value ?? 0,
      })),
    }),
    onSuccess: (created) => {
      queryClient.invalidateQueries({ queryKey: ['budgets'] })
      setSuggestOpen(false)
      toast.success(t('budgets.suggestCreated', { count: created.length }))
    },
    onError: (error: unknown) => toast.error(extractApiError(error, t('common.error'))),
  })

  const historyLabels = [...historyMonthKeys].reverse().map((key) => monthLabel(key, uiLocale))
  const { from, to } = monthRange(drillDown?.month ?? selectedMonth)
  const series = useMemo(() => {
    if (!preview || !history || (period === 12 && !older)) return undefined
    return [preview, ...history, ...(older ?? [])].slice(0, period)
      .map((rows, i) => ({ rows, month: shiftMonth(selectedMonth, -i) })).reverse()
  }, [preview, history, older, period, selectedMonth])
  const analytics = useMemo(() => series && headerAnalytics(series, today), [series, today])
  const chartError = historyError || (period === 12 && olderError)
  const toggle = (ids: string[], key: string) => ids.includes(key) ? ids.filter(id => id !== key) : [...ids, key]
  const trendToggle = (row: TrendCategory) => {
    const open = expanded.includes(row.category_id)
    const action = t(open ? 'budgets.collapseCategory' : 'budgets.expandCategory', { name: row.category_name })
    const label = [action, t('budgets.trend.title')].join(' · ')
    return (
      <Hint label={label}>
        <Button type="button" variant="ghost" size="icon" className={cn('relative z-10 size-8 shrink-0', open ? 'bg-primary/10 text-primary' : 'text-muted-foreground')} aria-label={label}
          aria-expanded={open} onClick={() => setExpanded(toggle(expanded, row.category_id))}>
          {open ? <ChevronDown /> : <TrendingUp />}
        </Button>
      </Hint>
    )
  }
  const trend = (row: TrendCategory) => (
    <BudgetCategoryTrend categoryId={row.category_id} categoryName={row.category_name}
      categoryColor={row.category_color} selectedMonths={period} onSelectMonths={setPeriod}
      canWrite={canWrite && allCategories.some(category => category.id === row.category_id)}
      onSetBudgetFromAverage={(categoryId, average) => {
        setDraft(categoryId, formatAmountInput(average, locale))
        document.getElementById(id + '-limit-' + categoryId)?.focus()
      }}
      isLoading={!series && !chartError && !comparisonError}
      trendData={series?.some(({ rows }) => rows.some(item => item.category_id === row.category_id))
        ? categoryTrend(series, row, today) : undefined}
      onMonthClick={month => setDrillDown({ id: row.category_id, name: row.category_name, realizedOnly: true, month })} />
  )
  const groupToggle = (keys: string[]) => {
    const anyClosed = keys.some(key => collapsed.includes(key))
    return <Button variant="ghost" size="sm" onClick={() => setCollapsed(anyClosed
      ? collapsed.filter(key => !keys.includes(key)) : [...collapsed, ...keys])}>
      {t(anyClosed ? 'budgets.expandAllGroups' : 'budgets.collapseAllGroups')}
    </Button>
  }
  const expandAll = (ids: string[], groupKeys: string[]) => {
    const open = ids.every(id => expanded.includes(id)) && !groupKeys.some(key => collapsed.includes(key))
    return <Button size="sm" variant="ghost" onClick={() => {
      if (!open) setCollapsed(collapsed.filter(key => !groupKeys.includes(key)))
      setExpanded(open ? expanded.filter(id => !ids.includes(id)) : [...new Set([...expanded, ...ids])])
    }}><TrendingUp />{t(open ? 'budgets.collapseAllTrends' : 'budgets.expandAllTrends')}</Button>
  }
  const pendingCount = changedCategories.size + invalidCategories.size
  const pending = pendingCount > 0
  const nextLimit = (event: React.KeyboardEvent<HTMLInputElement>) => {
    if (event.key !== 'Tab' || event.shiftKey || event.altKey || event.ctrlKey || event.metaKey) return
    const inputs = Array.from(event.currentTarget.closest('table')?.querySelectorAll<HTMLInputElement>('input[inputmode="decimal"]:enabled') ?? [])
    const next = inputs[inputs.indexOf(event.currentTarget) + 1]
    if (next) {
      event.preventDefault()
      next.focus()
      next.select()
    }
  }
  const usageBar = (name: string, limit: number, percentage: number) => (
    <div className="flex items-center gap-2 text-xs tabular-nums">
      <div className="min-w-10 flex-1">
        <BudgetSpendingProgress categoryName={name} percentage={percentage} budgetAmount={limit}
          currency={userCurrency} showBudgetLabel={false} />
      </div>
      <span className={cn('min-w-10 text-end', percentage > 100 && 'text-rose-700 dark:text-rose-400')}>
        {fmtPercent(percentage)}
      </span>
    </div>
  )
  const showFilter = (value: typeof filter) => {
    setFilter(value)
    setFilteredGroups([])
  }
  return (
    <div className={pending ? 'pb-28' : undefined}>
      <PageHeader
        section={t('budgets.title')}
        title={monthTitle}
        action={
          <div className="flex flex-wrap items-center gap-2">
            {canWrite && (
              <Button
                variant="outline"
                size="sm"
                className="gap-1.5 h-8"
                // Without the month's budgets the dialog cannot tell which
                // categories are missing, so it would overstate the copy —
                // and a refetch still in flight is just as stale.
                disabled={groupsLoading || groupsError || categoriesLoading || categoriesError || budgetsLoading || budgetsFetching || budgetsError || !budgetsList}
                onClick={() => setCopyOpen(true)}
              >
                <CopyIcon size={13} /> {t('budgets.copyAction')}
              </Button>
            )}
            <div className="flex flex-wrap items-center gap-1">
              <button type="button" className={STEP_BUTTON} aria-label={t('budgets.previousMonth')} onClick={() => selectMonth(shiftMonth(selectedMonth, -1))}>‹</button>
              <Popover open={monthCalOpen} onOpenChange={setMonthCalOpen}>
                <PopoverTrigger asChild>
                  <button
                    type="button"
                    className="inline-flex items-center justify-center gap-2 border border-border rounded-lg px-3 py-1.5 text-sm bg-card text-foreground hover:bg-muted/50 transition-all cursor-pointer min-w-[180px]"
                  >
                    <CalendarIcon className="size-3.5 text-muted-foreground" />
                    {monthTitle}
                  </button>
                </PopoverTrigger>
                <PopoverContent align="center" className="w-auto p-0">
                  <MonthPicker
                    locale={dateFnsLocale}
                    selectedMonth={new Date(`${selectedMonth}-01T00:00:00`)}
                    onMonthSelect={(date) => {
                      if (!date) return
                      selectMonth(format(date, 'yyyy-MM'))
                      setMonthCalOpen(false)
                    }}
                  />
                </PopoverContent>
              </Popover>
              <button type="button" className={STEP_BUTTON} aria-label={t('budgets.nextMonth')} onClick={() => selectMonth(shiftMonth(selectedMonth, 1))}>›</button>
            </div>
          </div>
        }
      />

      <SectionCard>
        <SectionHeader
          title={t('budgets.monthBudgets', { month: monthTitle })}
          description={activeAccountIds === null ? undefined : t('collections.allAccounts')}
        />
        {comparisonError ? (
          <div role="alert" className="flex items-center justify-between gap-3 px-4 sm:px-5 py-4 text-sm text-destructive">
            <span>{t('common.error')}</span>
            <Button variant="outline" size="sm" onClick={() => { void refetchComparison() }}>{t('common.retry')}</Button>
          </div>
        ) : comparisonPending || !comparison ? (
          <div className="p-4 sm:p-5 space-y-3">
            <Skeleton className="h-20 w-full" />
            <Skeleton className="h-36 w-full" />
          </div>
        ) : (
          <>
            <div className="grid grid-cols-2 gap-3 p-4 sm:grid-cols-4 sm:px-5">
              {[
                [t('budgets.totalPlanned'), comparison.totalPlanned > 0 ? fmt(comparison.totalPlanned) : '—'],
                [t('budgets.totalRealized'), fmt(comparison.totalRealized)],
                [t('budgets.available'), comparison.totalPlanned > 0 ? fmt(comparison.available) : '—'],
                [t('budgets.executionRate'), comparison.totalPlanned > 0 ? fmtPercent(comparison.executionRate) : '—'],
              ].map(([label, value]) => (
                <div key={label} className="min-w-0 py-2">
                  <p className="text-xs text-muted-foreground">{label}</p>
                  <div className="mt-1 flex flex-wrap items-center gap-3">
                    <p className={cn('break-words text-xl font-semibold tabular-nums', label === t('budgets.available') && comparison.totalPlanned > 0 && comparison.available < 0 && 'text-rose-700 dark:text-rose-400')}>{value}</p>
                    {label === t('budgets.executionRate') && comparison.totalPlanned > 0 && !privacyMode && (
                      <span className="h-2 w-24 overflow-hidden rounded-full bg-muted">
                        <span className={cn('block h-full rounded-full', comparison.executionRate > 100 ? 'bg-rose-600' : 'bg-emerald-600')} style={{ width: Math.min(100, comparison.executionRate) + '%' }} />
                      </span>
                    )}
                  </div>
                </div>
              ))}
            </div>
            <div className="flex flex-wrap items-center gap-x-4 gap-y-1 px-4 pb-3 text-xs sm:px-5">
              <span className="font-medium text-foreground">{t('reports.forecast')}</span>
              <span className="text-muted-foreground">{t('budgets.statusWithin')}: <strong className="text-foreground">{comparison.statuses.within}</strong></span>
              <span className="text-muted-foreground">{t('budgets.statusAlert')}: <strong className="text-foreground">{comparison.statuses.alert}</strong></span>
              <span className="text-muted-foreground">{t('budgets.statusExceeded')}: <strong className="text-foreground">{comparison.statuses.exceeded}</strong></span>
              {comparison.unbudgeted.length > 0 && (
                <Button variant="link" size="sm" className="h-auto whitespace-normal p-0 text-xs text-rose-700 dark:text-rose-400"
                  onClick={() => {
                    setSearch('')
                    showFilter('unplanned')
                    document.getElementById(id + '-categories')?.focus()
                  }}>
                  {comparison.unbudgeted.length} {t('budgets.statusUnbudgeted')} ({fmt(comparison.totalUnbudgeted)})
                </Button>
              )}
              <Button variant="outline" size="sm" className="ms-auto"  aria-expanded={charts} onClick={() => setCharts(!charts)}>
                <BarChart3 />{t(charts ? 'budgets.hideCharts' : 'budgets.viewCharts')}
              </Button>
            </div>
            {chartError && <Button variant="outline" onClick={() => {
              if (historyError) void retryHistory()
              if (period === 12 && olderError) void retryOlder()
            }}>{t('common.retry')}</Button>}
            {charts && <div className="min-w-0 px-4 pb-5 sm:px-5">
              <BudgetHeaderCharts data={analytics} isLoading={!series && !chartError}
                selectedMonths={period} onSelectMonths={setPeriod} onMonthSelect={selectMonth}
                onCategorySelect={key => {
                  if (!key) {
                    setSearch('')
                    showFilter('unplanned')
                    document.getElementById(id + '-categories')?.focus()
                    return
                  }
                  const group = sections.find(section => section.categories.some(category => category.id === key))
                  setSearch('')
                  setFilter('all')
                  setSavedGroups(ids => ids.filter(id => id !== group?.id))
                  setExpanded(ids => [...new Set([...ids, key])])
                  requestAnimationFrame(() => document.getElementById('trend-' + key)?.scrollIntoView({ block: 'center' }))
                }} />
            </div>}
          </>
        )}
      </SectionCard>

      {canWrite && !budgetsFetching && budgetsList?.length === 0 && allCategories.length > 0 && (
          <div className="flex flex-wrap items-center justify-between gap-3 border-b border-border bg-muted/20 px-4 py-3 sm:px-5">
            <div className="min-w-0">
              <p className="text-sm font-medium text-foreground">{t('budgets.empty')}</p>
              <p className="text-xs text-muted-foreground">{t('budgets.copyEmptyHint')}</p>
            </div>
            <Button variant="outline" size="sm" className="gap-1.5 h-8" disabled={groupsLoading || groupsError || categoriesLoading || categoriesError} onClick={() => setCopyOpen(true)}>
              <CopyIcon size={13} /> {t('budgets.copyAction')}
            </Button>
          </div>
        )}
      <section id={id + '-categories'} tabIndex={-1} className="mt-5 scroll-mt-20 outline-none">
        <SectionCard>
              <SectionHeader
                title={t('budgets.categoryBreakdown')}
                description={t('budgets.spendingDescription')}
                action={
                  <div className="flex flex-wrap gap-2">
                    {visibleIds.length > 0 && <>
                      {groupToggle(visibleGroups)}
                      {expandAll(visibleIds, visibleGroups)}
                    </>}
                    {canWrite && (
                      <Button variant="outline" size="sm" className="gap-1.5 h-8" onClick={() => { setSuggestEdits({}); setSuggestOpen(true) }}>
                        <Sparkles size={13} /> {t('budgets.suggest')}
                      </Button>
                    )}
                  </div>
                }
              />

              <div className="flex flex-wrap items-center gap-1 border-b px-3 py-3 sm:px-5">
                <Input type="search" className="sm:max-w-56" aria-label={t('transactions.searchCategory')}
                  placeholder={t('transactions.searchCategory')} value={search}
                  onChange={event => { setSearch(event.target.value); setFilteredGroups([]) }} />
                <Select value={sort} onValueChange={setSort}>
                  <SelectTrigger className="w-auto" aria-label={t('budgets.categoryOrder')}><SelectValue /></SelectTrigger>
                  <SelectContent>
                    <SelectItem value="default">{t('budgets.categoryOrder')}</SelectItem>
                    <SelectItem value="actual">{t('budgets.highestFirst')}</SelectItem>
                  </SelectContent>
                </Select>
                <Select value={filter} onValueChange={value => showFilter(value as typeof filter)}>
                  <SelectTrigger className="w-full sm:w-52" aria-label={t('transactions.filtersBar.filters')}>
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {(['all', 'planned', 'unplanned', 'over', 'inactive'] as const).map(value => (
                      <SelectItem key={value} value={value}>{t('budgets.filters.' + value)}</SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              </div>
              {spendingError && !noAccounts && (
                <div role="alert" className="flex items-center justify-between gap-3 px-4 sm:px-5 py-3 text-sm text-destructive">
                  <span>{t('budgets.spendingError')}</span>
                  <Button variant="outline" size="sm" onClick={() => { void refetchSpending() }}>{t('common.retry')}</Button>
                </div>
              )}
              {budgetsError || categoriesError || groupsError ? (
                <div role="alert" className="flex items-center justify-between gap-3 px-4 sm:px-5 py-4 text-sm text-rose-700 dark:text-rose-300">
                  <span className="flex items-center gap-2"><AlertCircle size={16} />{extractApiError(budgetsLoadError ?? categoriesLoadError ?? groupsLoadError, t('common.error'))}</span>
                  <Button variant="outline" size="sm" onClick={() => { void Promise.all([refetchBudgets(), refetchCategories(), refetchGroups()]) }}>{t('common.retry')}</Button>
                </div>
              ) : budgetsLoading || categoriesLoading || groupsLoading || !budgetsList || !categoriesList || !groupsList ? (
                <div className="p-5 space-y-3">{Array.from({ length: 5 }).map((_, index) => <Skeleton key={index} className="h-10 w-full" />)}</div>
              ) : allCategories.length === 0 ? (
                <p className="text-sm text-muted-foreground text-center py-10">{t('budgets.noCategories')}</p>
              ) : !visibleSections.length ? (
                <p className="py-10 text-center text-sm text-muted-foreground">{t('common.noResults')}</p>
              ) : (
                <table className="w-full text-sm max-lg:block" aria-label={t('budgets.categoryBreakdown')}>
                  <thead className="max-lg:sr-only">
                    <tr className="border-b text-end text-xs text-muted-foreground">
                      <th className="ps-5 py-3 text-start">{t('budgets.category')}</th>
                      <th className="text-center">{t('budgets.headerCharts.historicalTrend')}</th>
                      <th>{t('budgets.realized')}</th>
                      <th className="ps-4">{t('budgets.available')}</th>
                      <th className="w-28 px-2 text-center">{t('budgets.usage')}</th>
                      <th className="text-center">{t('budgets.recurringLabel')}</th>
                      <th className="pe-5">{t('budgets.planned')}</th>
                    </tr>
                  </thead>
                  {visibleSections.map(section => {
                    const group = groupsList.find(item => item.id === section.id)
                    const closed = collapsed.includes(section.id)
                    const planned = section.categories.reduce((sum, cat) => sum + (parsedDraftFor(cat.id) ?? savedAmount(cat.id)), 0)
                    const actual = section.categories.reduce((sum, cat) => sum + Number(byCategory.get(cat.id)?.actual_amount ?? 0), 0)
                    return (
                      <tbody key={section.id} className="divide-y divide-border max-lg:block">
                        <tr className="bg-muted/40 text-end text-xs font-semibold tabular-nums max-lg:flex max-lg:flex-wrap max-lg:items-center max-lg:justify-between">
                          <th colSpan={2} scope="rowgroup" className="text-start max-lg:w-full">
                            <button type="button" aria-expanded={!closed} onClick={() => setCollapsed(toggle(collapsed, section.id))}
                              className="flex w-full items-center gap-2 px-4 py-3 text-start text-sm hover:bg-muted">
                              {closed ? <ChevronRight size={15} /> : <ChevronDown size={15} />}
                              {group && <CategoryIcon icon={group.icon} color={group.color} size="md" />}
                              <span style={group ? { color: `color-mix(in srgb, ${group.color} 60%, var(--foreground))` } : undefined}>{section.name}</span>
                              <span className="font-normal text-muted-foreground">({section.categories.length})</span>
                            </button>
                          </th>
                          <td className="max-lg:hidden">{comparison ? fmt(actual) : '—'}</td>
                          <td className="max-lg:hidden lg:ps-4">{comparison && planned > 0 ? fmt(planned - actual) : '—'}</td>
                          <td className="w-28 px-2 text-center max-lg:pb-2">
                            {comparison && spendingAvailable && planned > 0
                              ? usageBar(section.name, planned, Math.round(actual / planned * 1000) / 10)
                              : '—'}
                          </td>
                          <td colSpan={2} className="pe-5">
                            {planned > 0 ? fmt(planned) : '—'}
                          </td>
                        </tr>
                      {!closed && section.categories.map((category) => {
                        const identity = {
                          category_id: category.id, category_name: category.name,
                          category_icon: category.icon, category_color: category.color,
                        }
                        const draft = draftFor(category.id)
                        const suggestion = suggestionByCategory.get(category.id)
                        const values = history ? [...history].reverse().map((rows) => rows.find((row) => row.category_id === category.id)?.actual_amount ?? 0) : []
                        const changed = changedCategories.has(category.id)
                        const recurring = recurringFor(category.id)
                        const spent = spendingByCategory.get(category.id) ?? 0
                        // Preview the valid draft limit, just like the live total below.
                        // No edit is persisted until the user presses Save.
                        const limit = parsedDraftFor(category.id)
                        const percentage = limit !== null && limit > 0 ? Math.round(spent / limit * 1000) / 10 : 0
                        const actual = Number(byCategory.get(category.id)?.actual_amount ?? 0)
                        const effectiveLimit = limit ?? savedAmount(category.id)
                        const available = effectiveLimit > 0 ? effectiveLimit - actual : null
                        return (
                          <Fragment key={category.id}>
                          <tr id={'trend-' + category.id} className="text-end tabular-nums max-lg:grid max-lg:grid-cols-[minmax(0,1fr)_2rem_6rem] max-lg:[overflow-wrap:anywhere] max-lg:items-center max-lg:gap-2 max-lg:p-3">
                            <td className="min-w-0 text-start max-lg:col-span-2 lg:ps-10 lg:py-3">
                              <div className="flex items-center gap-2">
                              <CategoryIcon icon={category.icon} color={category.color} size="md" />
                              <div className="min-w-0 flex-1">
                                <button
                                  type="button"
                                  onClick={(event) => {
                                    event.currentTarget.focus()
                                    setDrillDown({ id: category.id, name: category.name, realizedOnly: false })
                                  }}
                                  aria-label={t('dashboard.drillDownCategory', { category: category.name, month: monthLabel(selectedMonth, uiLocale) })}
                                  className="max-w-full break-words text-start text-sm font-medium text-foreground hover:text-primary rounded-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary"
                                >
                                  {category.name}
                                </button>
                                {category.is_hidden && <span className="block text-[11px] text-muted-foreground">{t('budgets.hiddenCategory')}</span>}
                                {suggestion && <p className="text-[11px] text-muted-foreground tabular-nums">{t('budgets.average', { amount: fmt(Number(suggestion.suggested_amount)) })}</p>}
                                {invalidCategories.has(category.id) && <p id={`budget-error-${category.id}`} role="alert" className="text-[11px] text-destructive">{amountErrorText(readAmountField(draftFor(category.id), locale, { allowNegative: false }).error)}</p>}
                              </div>
                              </div>
                            </td>
                            <td className="max-lg:col-start-3 max-lg:row-start-1">
                              <div className="flex items-center justify-end gap-1 lg:justify-center">
                              {trendToggle(identity)}
                              {values.length > 0 && <SpendHistory values={values} labels={values.map((value, index) => `${historyLabels[index]}: ${fmt(value)}`)} />}
                              </div>
                            </td>
                            <td className="text-xs max-lg:row-start-2 max-lg:col-start-1 max-lg:text-start lg:ps-2">
                              <span className="block text-muted-foreground lg:hidden">{t('budgets.realized')}</span>
                              {canWrite && comparison && actual > 0 && !savedAmount(category.id) && (
                                <Hint label={t('budgets.useActual')}>
                                  <button type="button" className="me-1 rounded p-1 text-primary hover:bg-muted disabled:opacity-50"
                                    aria-label={t('budgets.useActual') + ' · ' + category.name} disabled={saveMutation.isPending}
                                    onClick={() => {
                                      if (drafts[category.id] === undefined) setDraft(category.id, formatAmountInput(actual, locale))
                                      document.getElementById(id + '-limit-' + category.id)?.focus()
                                    }}><CopyIcon size={13} /></button>
                                </Hint>
                              )}
                              <button type="button" className="hover:text-primary hover:underline" disabled={!comparison}
                                aria-label={t('budgets.realized') + ' · ' + category.name}
                                onClick={() => setDrillDown({ id: category.id, name: category.name, realizedOnly: true })}>
                                {comparison ? fmt(actual) : '—'}
                              </button>
                            </td>
                            <td className={cn('text-xs max-lg:row-start-2 max-lg:col-span-2 lg:ps-4', available !== null && available < 0 && 'text-rose-700 dark:text-rose-400')}>
                              <span className="block text-muted-foreground lg:hidden">{t('budgets.available')}</span>
                              {comparison && available !== null ? fmt(available) : '—'}
                            </td>
                            <td className="w-28 px-2 text-center max-lg:col-start-1 max-lg:row-start-3">
                              {spendingAvailable && limit !== null && limit > 0 ? (
                                <Hint label={t('budgets.spending') + ' ' + fmt(spent)}>
                                  <div>{usageBar(category.name, limit, percentage)}</div>
                                </Hint>
                              ) : (
                                <span className="text-xs text-muted-foreground">—</span>
                              )}
                              {spendingAvailable && limit !== null && limit > 0 && <p className="sr-only">
                                {t('budgets.spending')}{' '}
                                <span className="text-sm font-normal tabular-nums text-foreground break-words">{fmt(spent)}</span>
                              </p>}
                            </td>
                            <td className="text-center max-lg:col-start-2 max-lg:row-start-3">
                            <Hint label={t('budgets.repeatEveryMonth')}>
                            <button
                              type="button"
                              aria-pressed={recurring}
                              aria-label={t('budgets.repeatEveryMonthFor', { category: category.name })}
                              disabled={!canWrite || !localeSettled || saveMutation.isPending}
                              onClick={() => toggleRecurring(category.id)}
                              className={` p-1.5 rounded-md transition-colors disabled:opacity-60 ${recurring ? 'text-primary bg-primary/10 hover:bg-primary/15' : 'text-muted-foreground/60 hover:text-foreground hover:bg-muted'}`}
                            >
                              <Repeat size={13} />
                            </button>
                            </Hint>
                            </td>
                            <td className="max-lg:col-start-3 max-lg:row-start-3 lg:w-36 lg:pe-5">
                            <div className={`ms-auto flex w-24 md:w-32 min-w-0 items-center rounded-lg border bg-card px-2.5 focus-within:ring-2 focus-within:ring-primary ${invalidCategories.has(category.id) ? 'border-destructive' : changed ? 'border-primary/60' : 'border-border'}`}>
                              <span className="shrink-0 whitespace-nowrap text-xs text-muted-foreground">{formatCurrency(0, userCurrency, locale).replace(/[\d.,\s]/g, '')}</span>
                              <input
                                id={`${id}-limit-${category.id}`}
                                type="text"
                                inputMode="decimal"
                                onKeyDown={nextLimit}
                                aria-label={t('budgets.budgetFor', { category: category.name })}
                                aria-invalid={invalidCategories.has(category.id)}
                                aria-describedby={invalidCategories.has(category.id) ? `budget-error-${category.id}` : undefined}
                                placeholder="0"
                                value={privacyMode && focusedCategoryId !== category.id && draft ? mask(draft) : draft}
                                disabled={!canWrite || !localeSettled || saveMutation.isPending}
                                onFocus={() => setFocusedCategoryId(category.id)}
                                onBlur={() => setFocusedCategoryId(null)}
                                onChange={(event) => setDraft(category.id, event.target.value)}
                                className="h-8 w-full min-w-0 scroll-mb-32 bg-transparent text-end text-sm font-semibold tabular-nums text-foreground outline-none placeholder:text-muted-foreground/50 disabled:opacity-60"
                              />
                            </div>
                            </td>
                          </tr>
                          {expanded.includes(category.id) && (
                            <tr className="max-lg:block">
                              <td colSpan={7} className="max-lg:block">{trend(identity)}</td>
                            </tr>
                          )}
                          </Fragment>
                        )
                      })}
                      </tbody>
                    )
                  })}
                </table>
              )}
        </SectionCard>
      </section>
      {pending && canWrite && allCategories.length > 0 && !budgetsLoading && !categoriesLoading && !groupsLoading && !budgetsError && !categoriesError && !groupsError && budgetsList && budgetSeries && categoriesList && groupsList && (
        <div className={cn('fixed bottom-0 inset-x-0 z-30 flex flex-wrap items-center justify-between gap-2 border-t bg-card px-4 py-3 shadow-lg', sidebarCollapsed ? 'lg:start-16' : 'lg:start-60')}>
              <div className="text-sm tabular-nums">
                <span className="font-semibold text-foreground">{t('budgets.total', { amount: fmt(totalBudget) })}</span>
                <span className="ms-3 text-xs text-muted-foreground">{t('budgets.pendingChanges', { count: pendingCount })}</span>
              </div>
              <div className="flex flex-wrap items-center gap-3">
                <Button variant="outline" size="sm" disabled={saveMutation.isPending} onClick={() => setDraftState(emptyDrafts())}>
                  {t('common.cancel')}
                </Button>
                <Button size="sm" disabled={!pending || invalidCategories.size > 0 || saveMutation.isPending} onClick={() => saveMutation.mutate()}>
                  {t('common.save')}
                </Button>
              </div>
              </div>
            )}


      <Dialog open={suggestOpen} onOpenChange={(open) => { setSuggestOpen(open); if (!open) setSuggestEdits({}) }}>
        <DialogContent>
          <DialogHeader><DialogTitle>{t('budgets.suggestTitle')}</DialogTitle></DialogHeader>
          {/* DialogContent is a grid: min-w-0 stops this wrapper growing to its widest row. */}
          <div className="space-y-4 min-w-0">
            <div className="flex items-center gap-4">
              <div className="space-y-1">
                <Label htmlFor={`${id}-suggest-period`}>{t('budgets.suggestPeriod')}</Label>
                <Select value={String(suggestMonths)} onValueChange={value => { setSuggestMonths(Number(value)); setSuggestEdits({}) }}>
                  <SelectTrigger id={`${id}-suggest-period`}><SelectValue /></SelectTrigger>
                  <SelectContent>
                    {[3, 6, 12].map(months => <SelectItem key={months} value={String(months)}>{months} {t('budgets.suggestMonths')}</SelectItem>)}
                  </SelectContent>
                </Select>
              </div>
              <label htmlFor={`${id}-suggest-recurring`} className="flex items-center gap-2 cursor-pointer mt-5">
                <input id={`${id}-suggest-recurring`} type="checkbox" checked={suggestRecurring} onChange={(event) => setSuggestRecurring(event.target.checked)} className="rounded border-border" />
                <span className="text-sm text-foreground">{t('budgets.repeatEveryMonth')}</span>
              </label>
            </div>
            <p className="text-sm text-muted-foreground">{t('budgets.suggestDescription', { months: suggestMonths })}</p>
            {suggestionsPending ? (
              <p className="text-sm text-muted-foreground text-center py-8">{t('common.loading')}</p>
            ) : suggestionsError ? (
              <p role="alert" className="text-sm text-destructive text-center py-8">{t('budgets.suggestError')}</p>
            ) : suggestable.length === 0 ? (
              <p className="text-sm text-muted-foreground text-center py-8">{t('budgets.suggestEmpty')}</p>
            ) : (
              <div className="max-h-72 overflow-y-auto rounded-lg border border-border">
                {suggestable.map((suggestion) => {
                  const row = rowFor(suggestion)
                  const amountError = row.checked ? suggestionReading(suggestion).error : null
                  const errorId = `${id}-suggest-error-${suggestion.category_id}`
                  return (
                    // On a phone the name gets its own line and spent + amount sit under it;
                    // from sm up it is one line again. The amount input never shrinks.
                    <div key={suggestion.category_id} className="flex items-start sm:items-center gap-3 border-b border-border last:border-0 px-3 py-2">
                      <input
                        type="checkbox"
                        checked={row.checked}
                        onChange={(event) => setSuggestEdits((previous) => ({ ...previous, [suggestion.category_id]: { ...previous[suggestion.category_id], checked: event.target.checked } }))}
                        className="mt-1.5 sm:mt-0 shrink-0 rounded border-border"
                        aria-label={suggestion.category_name}
                      />
                      <div className="flex min-w-0 flex-1 flex-col gap-1 sm:flex-row sm:flex-wrap sm:items-center sm:gap-x-3">
                        <span className="min-w-0 break-words text-sm font-medium text-foreground sm:flex-1 sm:truncate">{suggestion.category_name}</span>
                        <div className="flex items-center justify-between gap-3 sm:justify-end">
                          <span className="min-w-0 text-xs text-muted-foreground tabular-nums">{t('budgets.suggestSpent', { amount: fmt(Number(suggestion.total_spent)) })}</span>
                          <Input
                            type="text"
                            inputMode="decimal"
                            disabled={!localeSettled}
                            placeholder={formatAmountInput(0, locale, 2, 2)}
                            value={row.amount}
                            onChange={(event) => setSuggestEdits((previous) => ({ ...previous, [suggestion.category_id]: { ...previous[suggestion.category_id], amount: event.target.value } }))}
                            className="w-28 h-8 shrink-0 text-end tabular-nums"
                            aria-label={`${suggestion.category_name} ${t('budgets.amount')}`}
                            aria-invalid={amountError !== null}
                            aria-describedby={amountError !== null ? errorId : undefined}
                          />
                        </div>
                        {amountError !== null && (
                          <p id={errorId} role="alert" className="text-xs text-destructive sm:basis-full sm:text-end">{amountErrorText(amountError)}</p>
                        )}
                      </div>
                    </div>
                  )
                })}
              </div>
            )}
          </div>
          <DialogFooter>
            <Button type="button" variant="outline" onClick={() => setSuggestOpen(false)}>{t('common.cancel')}</Button>
            <Button type="button" disabled={!localeSettled || suggestionsInvalid || batchMutation.isPending || batchItems.length === 0} onClick={() => batchMutation.mutate()}>{t('budgets.suggestCreate')}</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <BudgetCopyDialog
        // A fresh mount per opening resets the source month and the strategy.
        key={copyOpen ? selectedMonth : 'closed'}
        open={copyOpen}
        onOpenChange={setCopyOpen}
        targetMonth={selectedMonth}
        targetBudgets={budgetsList ?? []}
        targetRefreshing={budgetsFetching}
      />

      {drillDown && (
        <TransactionDrillDown
          useViewerShare={!drillDown.realizedOnly && activeAccountIds === null}
          filter={{
            title: t('dashboard.drillDownCategory', {
              category: drillDown.name,
              month: monthLabel(drillDown?.month ?? selectedMonth, uiLocale),
            }),
            category_id: drillDown.id,
            from,
            type: 'expense',
            // The comparison covers all accounts. The editor follows the selection.
            ownShareCredits: drillDown.realizedOnly || activeAccountIds === null,
            ...(drillDown.realizedOnly ? {
              to: to < today ? to : today,
              realizedOnly: true,
              ownShare: true,
            } : {
              to,
              account_ids: activeAccountIds ?? undefined,
            }),
          }}
          onClose={() => setDrillDown(null)}
        />
      )}
    </div>
  )
}
