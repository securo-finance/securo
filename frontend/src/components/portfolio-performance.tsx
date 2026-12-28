import {
  useCallback,
  useEffect,
  useId,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent,
  type ReactNode,
} from 'react'
import { useTranslation } from 'react-i18next'
import { keepPreviousData, useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'
import {
  Activity,
  Bookmark,
  ChartNoAxesCombined,
  Check,
  ChevronDown,
  HelpCircle,
  Info,
  Loader2,
  Pencil,
  Plus,
  Search,
  Trash2,
  TriangleAlert,
  Wallet,
  X,
} from 'lucide-react'
import {
  Area,
  CartesianGrid,
  ComposedChart,
  Line,
  ReferenceArea,
  ReferenceLine,
  ResponsiveContainer,
  Tooltip as RechartsTooltip,
  XAxis,
  YAxis,
  useActiveTooltipLabel,
  useXAxisInverseDataSnapScale,
} from 'recharts'
import { assets, auth as authApi, connections } from '@/lib/api'
import { getAssetDisplayName } from '@/lib/asset-label'
import { useAuth } from '@/contexts/auth-context'
import { useFeatureFlags } from '@/hooks/use-feature-flags'
import { invalidateSyncedRecords } from '@/lib/invalidate-queries'
import { isSyncGatewayTimeout } from '@/lib/sync-failure'
import {
  MAX_PERFORMANCE_BENCHMARKS,
  type PerformanceView,
  dateToTimestamp,
  formatBenchmarkComposition,
  isSameSelection,
  isShortSpan,
  moneyWeightedReturn,
  newViewId,
  percentAxisFractionDigits,
  periodReturn,
  performanceWindowLimited,
  readBenchmarkSelections,
  readLastSelection,
  readSavedViews,
  requestedPeriodStart,
  timeAxisTicks,
  timestampToDate,
  withSavedViews,
  writeBenchmarkSelections,
  writeLastSelection,
} from '@/lib/portfolio-performance-utils'
import { getAssetProfit, getReturnOnCostByCurrency } from '@/lib/asset-profit'
import { percentFormat } from '@/lib/format'
import { normalizeText } from '@/lib/utils'
import { CustomBenchmarkDialog } from '@/components/custom-benchmark-dialog'
import { PerformancePriceHistoryNotice } from '@/components/price-history-fill'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Skeleton } from '@/components/ui/skeleton'
import { Hint } from '@/components/ui/tooltip'
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover'
import type {
  Asset,
  AssetGroup,
  BenchmarkMatch,
  CustomBenchmark,
  MoneyFlow,
  PerformanceMethod,
  PortfolioPerformancePeriod,
} from '@/types'

const PERIODS: PortfolioPerformancePeriod[] = ['3m', '6m', 'ytd', '1y', '3y', '5y', 'max']
const PERIOD_LABEL_KEYS: Record<PortfolioPerformancePeriod, string> = {
  '3m': 'reports.range3m',
  '6m': 'reports.range6m',
  ytd: 'reports.rangeYtd',
  '1y': 'reports.range1y',
  '3y': 'reports.range3y',
  '5y': 'reports.range5y',
  max: 'assets.rangeAll',
}
const METHODS: PerformanceMethod[] = ['twr', 'mwr']
const BENCHMARK_COLORS = ['#6366F1', '#F59E0B', '#06B6D4', '#8B5CF6', '#F43F5E']
const BENCHMARK_DASHES = ['6 3', '2 3', '8 3 2 3', '10 4', '4 4']

/**
 * Every wallet and holding id in the workspace, ignoring the active
 * collection and including archived holdings. null until it has loaded.
 */
export interface PerformanceInventory {
  walletIds: string[]
  assetIds: string[]
}

/** The `YYYY-MM-DD` date of a chart label, which is the point's timestamp. */
function labelDate(label: unknown): string | null {
  const timestamp = label == null ? NaN : Number(label)
  return Number.isFinite(timestamp) ? timestampToDate(timestamp) : null
}

/** Reports the date under the chart's tooltip (mouse or arrow keys). */
function ActiveDateTracker({ onChange }: { onChange: (date: string | null) => void }) {
  const label = useActiveTooltipLabel()
  useEffect(() => {
    onChange(labelDate(label))
  }, [label, onChange])
  return null
}

/** Hands over the x axis's pixel-to-date lookup, snapped to the nearest point. */
function DateAtPixelTracker({
  onChange,
}: {
  onChange: (dateAt: ((x: number) => string | null) | null) => void
}) {
  const invert = useXAxisInverseDataSnapScale()
  useEffect(() => {
    onChange(invert ? (x: number) => labelDate(invert(x)) : null)
  }, [invert, onChange])
  return null
}

function benchmarkKey(benchmark: Pick<BenchmarkMatch, 'provider' | 'symbol'>): string {
  return `${benchmark.provider}:${benchmark.symbol}`
}

function apiErrorDetail(error: unknown): string | null {
  const detail = (error as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail
  return typeof detail === 'string' && detail.trim() ? detail : null
}

/**
 * A column header with a "?" that says what the figure means. The hint covers
 * hover and focus; the same text opens in a popover on click or tap, because
 * hints never show on touch.
 */
function RiskColumnHeader({
  label,
  help,
  className,
}: {
  label: string
  help: string
  className: string
}) {
  return (
    <th className={className}>
      <span className="inline-flex items-center gap-1">
        {label}
        <HelpPopover help={help} />
      </span>
    </th>
  )
}

/**
 * A "?" that says what a figure means: a hint on hover and focus, and the
 * same text in a popover on click or tap, because hints never show on touch.
 */
function HelpPopover({ help }: { help: string }) {
  return (
    <Popover>
      <Hint label={help}>
        <PopoverTrigger asChild>
          <button
            type="button"
            aria-label={help}
            className="inline-flex rounded-sm opacity-60 transition hover:opacity-100 hover:text-foreground focus-visible:opacity-100 focus-visible:text-foreground"
          >
            <HelpCircle className="h-3.5 w-3.5" />
          </button>
        </PopoverTrigger>
      </Hint>
      <PopoverContent className="max-w-xs p-3 text-xs font-normal normal-case leading-snug tracking-normal text-foreground">
        {help}
      </PopoverContent>
    </Popover>
  )
}

function returnColor(value: number | null | undefined): string {
  if (value == null || value === 0) return 'text-foreground'
  return value > 0 ? 'text-emerald-700 dark:text-emerald-400' : 'text-rose-600 dark:text-rose-400'
}

export function PortfolioPerformance({
  workspaceId,
  assetGroupIds,
  holdings,
  wallets,
  inventory,
  inventoryError = false,
  onRetryInventory,
  locale,
  dateLocale,
  mask,
  canWrite = false,
  canManage = false,
  period: controlledPeriod,
  onPeriodChange,
  requestedStartDate,
  requestedEndDate,
}: {
  workspaceId: string
  assetGroupIds: string[] | null
  /** Holdings and wallets to offer in the picker (the active collection's). */
  holdings: Asset[]
  wallets: AssetGroup[]
  /**
   * The whole workspace, used to tell a deleted id from one the collection
   * only hides. A saved or restored selection keeps hidden ids.
   */
  inventory: PerformanceInventory | null
  /** The inventory failed to load; a custom selection can't be sent without it. */
  inventoryError?: boolean
  onRetryInventory?: () => void
  locale: string
  dateLocale: string
  mask: (value: string) => string
  /** Write rights: editors and owners can create, edit, and delete custom benchmarks. */
  canWrite?: boolean
  /** Owner rights: only an owner can turn on trade import for the connections. */
  canManage?: boolean
  /** Page-level period. Omit to keep the component's own remembered period. */
  period?: PortfolioPerformancePeriod
  onPeriodChange?: (period: PortfolioPerformancePeriod) => void
  requestedStartDate?: string
  requestedEndDate?: string
}) {
  const { t } = useTranslation()
  const queryClient = useQueryClient()
  const chartId = useId().replace(/:/g, '')
  const [benchmarkOpen, setBenchmarkOpen] = useState(false)
  const [customDialogOpen, setCustomDialogOpen] = useState(false)
  const [editingCustomBenchmark, setEditingCustomBenchmark] = useState<CustomBenchmark | null>(null)
  const [query, setQuery] = useState('')
  const [debouncedQuery, setDebouncedQuery] = useState('')
  const { benchmarksEnabled, isLoading: flagsLoading } = useFeatureFlags()
  const [storedBenchmarks, setSelected] = useState<BenchmarkMatch[]>(() =>
    readBenchmarkSelections(workspaceId),
  )
  // With benchmarks disabled on the server, nothing is compared or fetched.
  const selected = useMemo(
    () => (benchmarksEnabled ? storedBenchmarks : []),
    [benchmarksEnabled, storedBenchmarks],
  )
  // The notes that talk about comparing show only while something is compared.
  const benchmarkActive = selected.length > 0
  const customBenchmarks = useQuery({
    queryKey: ['custom-benchmarks', workspaceId],
    queryFn: () => assets.listCustomBenchmarks(workspaceId),
    enabled: !flagsLoading && benchmarksEnabled,
    staleTime: 5 * 60 * 1000,
  })
  const customBenchmarksList = useMemo(
    () => customBenchmarks.data ?? [],
    [customBenchmarks.data],
  )
  const customBenchmarksById = useMemo(
    () => new Map(customBenchmarksList.map((item) => [item.id, item])),
    [customBenchmarksList],
  )

  useEffect(() => {
    if (
      !benchmarksEnabled ||
      !customBenchmarks.data ||
      !customBenchmarks.isFetchedAfterMount ||
      customBenchmarks.isFetching ||
      customBenchmarks.error
    ) {
      return
    }
    let changed = false
    const next: BenchmarkMatch[] = []
    for (const item of storedBenchmarks) {
      if (item.provider !== 'custom') {
        next.push(item)
        continue
      }
      const found = customBenchmarksById.get(item.symbol)
      if (!found) {
        changed = true
        continue
      }
      if (found.name !== item.name || item.exchange !== null) {
        changed = true
        next.push({ ...item, name: found.name, exchange: null })
      } else {
        next.push(item)
      }
    }
    if (changed) {
      setSelected(next)
      writeBenchmarkSelections(workspaceId, next)
    }
  }, [
    benchmarksEnabled,
    customBenchmarks.data,
    customBenchmarks.isFetchedAfterMount,
    customBenchmarks.isFetching,
    customBenchmarks.error,
    customBenchmarksById,
    storedBenchmarks,
    workspaceId,
  ])
  // Reopen on whatever was selected last time in this workspace.
  const [lastSelection] = useState(() => readLastSelection(workspaceId))
  const [internalPeriod, setInternalPeriod] = useState<PortfolioPerformancePeriod>(
    lastSelection?.period ?? '1y',
  )
  const period = controlledPeriod ?? internalPeriod
  const setPeriod = (next: PortfolioPerformancePeriod) => {
    if (controlledPeriod == null) setInternalPeriod(next)
    onPeriodChange?.(next)
  }
  const [method, setMethod] = useState<PerformanceMethod>(lastSelection?.method ?? 'twr')
  const [scope, setScope] = useState<'all' | 'custom'>(lastSelection?.scope ?? 'all')
  const [scopeOpen, setScopeVisible] = useState(false)
  const scopeSearchRef = useRef<HTMLInputElement>(null)
  const [scopeQuery, setScopeQuery] = useState('')
  const [collapsedWallets, setCollapsedWallets] = useState<Set<string>>(new Set())
  function setScopeOpen(open: boolean) {
    setScopeVisible(open)
    if (!open) setScopeQuery('')
  }

  function toggleCollapsed(id: string) {
    setCollapsedWallets((previous) => {
      const next = new Set(previous)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  }
  const [storedWalletIds, setSelectedWalletIds] = useState<string[]>(
    lastSelection?.walletIds ?? [],
  )
  const [storedAssetIds, setSelectedAssetIds] = useState<string[]>(lastSelection?.assetIds ?? [])
  // Ids deleted since they were picked are dropped once the inventory has
  // loaded: from the count, the request and what is remembered. Ids the
  // active collection hides still exist, so they stay.
  const knownWalletIds = useMemo(
    () => (inventory ? new Set(inventory.walletIds) : null),
    [inventory],
  )
  const knownAssetIds = useMemo(
    () => (inventory ? new Set(inventory.assetIds) : null),
    [inventory],
  )
  const selectedWalletIds = useMemo(
    () =>
      knownWalletIds ? storedWalletIds.filter((id) => knownWalletIds.has(id)) : storedWalletIds,
    [knownWalletIds, storedWalletIds],
  )
  const selectedAssetIds = useMemo(
    () => (knownAssetIds ? storedAssetIds.filter((id) => knownAssetIds.has(id)) : storedAssetIds),
    [knownAssetIds, storedAssetIds],
  )
  /** A saved view without the members deleted since it was saved. */
  const existingMembers = (view: Pick<PerformanceView, 'walletIds' | 'assetIds'>) => ({
    walletIds: knownWalletIds
      ? view.walletIds.filter((id) => knownWalletIds.has(id))
      : view.walletIds,
    assetIds: knownAssetIds ? view.assetIds.filter((id) => knownAssetIds.has(id)) : view.assetIds,
  })
  const { user, updateUser } = useAuth()
  const savedViews = useMemo(
    () => readSavedViews(user?.preferences, workspaceId),
    [user?.preferences, workspaceId],
  )
  // The saved view last applied, so edits to it can be saved back.
  const [editingViewId, setEditingViewId] = useState<string | null>(null)
  const [viewName, setViewName] = useState('')
  const [savingView, setSavingView] = useState(false)

  useEffect(() => {
    writeLastSelection(workspaceId, {
      scope,
      walletIds: selectedWalletIds,
      assetIds: selectedAssetIds,
      period,
      method,
    })
  }, [workspaceId, scope, selectedWalletIds, selectedAssetIds, period, method])

  useEffect(() => {
    const timer = window.setTimeout(() => setDebouncedQuery(query.trim()), 400)
    return () => window.clearTimeout(timer)
  }, [query])

  const selectedKeys = useMemo(() => new Set(selected.map(benchmarkKey)), [selected])
  const searchEnabled =
    benchmarkOpen && debouncedQuery.length >= 2 && selected.length < MAX_PERFORMANCE_BENCHMARKS
  const search = useQuery({
    queryKey: ['benchmark-search', debouncedQuery],
    queryFn: () => assets.benchmarkSearch(debouncedQuery),
    enabled: searchEnabled,
    staleTime: 15 * 60 * 1000,
    gcTime: 60 * 60 * 1000,
    retry: 1,
  })
  const searchMatches = useMemo(
    () => (search.data ?? []).filter((match) => !selectedKeys.has(benchmarkKey(match))),
    [search.data, selectedKeys],
  )

  const sortedGroupIds = useMemo(
    () => (assetGroupIds ? [...assetGroupIds].sort() : null),
    [assetGroupIds],
  )
  const requestWalletIds = useMemo(
    () => (scope === 'custom' ? [...selectedWalletIds].sort() : undefined),
    [scope, selectedWalletIds],
  )
  const requestAssetIds = useMemo(
    () => (scope === 'custom' ? [...selectedAssetIds].sort() : undefined),
    [scope, selectedAssetIds],
  )
  const emptyCollection = sortedGroupIds !== null && sortedGroupIds.length === 0
  const emptyCustomScope =
    scope === 'custom' && !requestWalletIds?.length && !requestAssetIds?.length
  // Wait for /info, so benchmarks the server has disabled are never asked
  // for, and for the inventory before sending a custom selection, so ids
  // deleted since it was saved are left out.
  const waitingForInputs = flagsLoading || (scope === 'custom' && !inventory)
  const inventoryFailed = scope === 'custom' && !inventory && inventoryError
  const performance = useQuery({
    queryKey: [
      'asset-performance',
      workspaceId,
      selected.map(benchmarkKey),
      period,
      method,
      requestedStartDate,
      requestedEndDate,
      sortedGroupIds,
      requestWalletIds,
      requestAssetIds,
    ],
    // The workspace is named on the request: another tab switching workspace
    // changes the shared default, and this cache key belongs to this one.
    queryFn: () =>
      requestedStartDate || requestedEndDate
        ? assets.performance(
            selected,
            period,
            sortedGroupIds,
            requestWalletIds,
            requestAssetIds,
            workspaceId,
            method,
            false,
            requestedStartDate,
            requestedEndDate,
          )
        : assets.performance(
            selected,
            period,
            sortedGroupIds,
            requestWalletIds,
            requestAssetIds,
            workspaceId,
            method,
          ),
    enabled: !emptyCollection && !emptyCustomScope && !waitingForInputs,
    // A toggle keeps the last figures on screen until the new ones arrive.
    // The panel is keyed by workspace, so these are never another one's.
    placeholderData: keepPreviousData,
    // A failed benchmark source is transient: retry it on the next visit
    // instead of serving the cached error for the usual five minutes.
    staleTime: (query) =>
      query.state.data?.benchmarks.some((metric) => metric.source_error) ? 0 : 5 * 60 * 1000,
    retry: 1,
  })

  const tradeImport = useQuery({
    queryKey: ['holding-trade-import', workspaceId],
    queryFn: () => assets.tradeImport(workspaceId),
    enabled: canManage,
    staleTime: 5 * 60 * 1000,
  })
  // The workspace clicked in travels with the mutation: a request paused
  // offline and resumed after a switch still goes to, and is cached for, it.
  const enableTradeImport = useMutation({
    mutationFn: (targetWorkspaceId: string) => assets.enableTradeImport(targetWorkspaceId),
    onSuccess: (status, targetWorkspaceId) => {
      queryClient.setQueryData(['holding-trade-import', targetWorkspaceId], status)
      toast.success(t('assets.performanceTradeImportEnabled'))
    },
    onError: () => toast.error(t('assets.performanceTradeImportError')),
  })
  const tradeImportIssues = tradeImport.data?.issues ?? []
  // Sync each affected connection, asking for the unresolved histories again.
  // One at a time, so a provider's rate limit isn't hit by our own burst.
  // The workspace and connections are captured on click, so a switch while
  // the batch runs can't send this workspace's ids to another one.
  const retryTradeImport = useMutation({
    mutationFn: async ({
      targetWorkspaceId,
      connectionIds,
    }: {
      targetWorkspaceId: string
      connectionIds: string[]
    }) => {
      let rateLimited = false
      let partial = false
      let timedOut = false
      let failed = false
      for (const connectionId of connectionIds) {
        try {
          const result = await connections.sync(connectionId, {
            retryTradeImport: true,
            workspaceId: targetWorkspaceId,
          })
          rateLimited ||= result.sync_outcome === 'rate_limited'
          partial ||= result.sync_outcome === 'partial'
        } catch (err) {
          if (isSyncGatewayTimeout(err)) timedOut = true
          else failed = true
        }
      }
      return { rateLimited, partial, timedOut, failed }
    },
    onSuccess: ({ rateLimited, partial, timedOut, failed }) => {
      if (failed) toast.error(t('accounts.syncError'))
      else if (timedOut) toast.warning(t('accounts.syncTimedOut'))
      else if (rateLimited) toast.warning(t('accounts.syncRateLimited'))
      else if (partial) toast.warning(t('accounts.syncPartial'))
      else toast.success(t('accounts.syncDone'))
    },
    onSettled: () => invalidateSyncedRecords(queryClient),
  })

  const holdingsByGroup = useMemo(() => {
    const grouped = new Map<string | null, Asset[]>()
    for (const holding of holdings) {
      const groupId = holding.group_id ?? null
      const groupHoldings = grouped.get(groupId) ?? []
      groupHoldings.push(holding)
      grouped.set(groupId, groupHoldings)
    }
    return grouped
  }, [holdings])
  const scopeFilter = normalizeText(scopeQuery.trim())
  const matchesScope = (value?: string | null) => normalizeText(value ?? '').includes(scopeFilter)
  function visibleHoldings(id: string | null, name: string) {
    const items = holdingsByGroup.get(id) ?? []
    if (!scopeFilter || matchesScope(name)) return items
    return items.filter((asset) =>
      [getAssetDisplayName(asset), asset.name, asset.ticker].some(matchesScope),
    )
  }
  const visibleWallets = wallets
    .map((wallet) => ({ wallet, items: visibleHoldings(wallet.id, wallet.name) }))
    .filter(({ wallet, items }) => items.length || matchesScope(wallet.name))
  const ungroupedHoldings = visibleHoldings(null, t('assets.ungrouped'))

  // The holdings the chart is drawn from: the selection's within the active
  // collection (a saved selection may name holdings it hides), or the collection's.
  const holdingIdsInView = useMemo(() => {
    const inCollection = holdings.map((h) => h.id)
    if (scope !== 'custom') return inCollection
    const visible = new Set(inCollection)
    return [
      ...selectedAssetIds,
      ...selectedWalletIds.flatMap((walletId) => (holdingsByGroup.get(walletId) ?? []).map((h) => h.id)),
    ].filter((id) => visible.has(id))
  }, [scope, selectedAssetIds, selectedWalletIds, holdingsByGroup, holdings])
  // Return on cost, as the holdings list shows it: profit over what was paid,
  // whatever the period. It answers what a broker's per-holding column does.
  const returnOnCostHoldings = useMemo(() => {
    const inView = new Set(holdingIdsInView)
    return holdings.filter((holding) => inView.has(holding.id))
  }, [holdings, holdingIdsInView])
  const returnOnCostTotals = useMemo(
    () => getReturnOnCostByCurrency(returnOnCostHoldings),
    [returnOnCostHoldings],
  )
  // In privacy mode the colour would give away the sign of a masked figure.
  const valuesHidden = mask('0') !== '0'
  const costReturnColor = (value: number) => (valuesHidden ? 'text-foreground' : returnColor(value))
  const returnOnCostRows = useMemo(
    () =>
      returnOnCostHoldings.flatMap((holding) => {
        const percentage = getAssetProfit(holding)?.percentage
        return percentage == null ? [] : [{ holding, percentage }]
      }),
    [returnOnCostHoldings],
  )
  const holdingLabel = (holding: Asset) => (
    <span className="truncate">
      {getAssetDisplayName(holding)}
      {holding.ticker ? ` · ${holding.ticker}` : ''}
      {holding.is_sold ? ` · ${t('assets.sold')}` : ''}
    </span>
  )

  const percentFormatter = useMemo(() => percentFormat(locale, { signed: true }), [locale])
  const pointsFormatter = useMemo(
    () =>
      new Intl.NumberFormat(locale, {
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
        signDisplay: 'exceptZero',
      }),
    [locale],
  )
  // Volatility is never negative, so it carries no sign.
  const volatilityFormatter = useMemo(() => percentFormat(locale), [locale])
  const ratioFormatter = useMemo(
    () =>
      new Intl.NumberFormat(locale, {
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
      }),
    [locale],
  )
  const formatExcess = (value: number | null | undefined) =>
    value == null
      ? '—'
      : mask(t('assets.performancePercentagePoints', { value: pointsFormatter.format(value) }))
  const formatDate = (value: string) =>
    new Date(`${value}T00:00:00`).toLocaleDateString(dateLocale, {
      day: 'numeric',
      month: 'short',
      year: 'numeric',
    })
  const formatReturn = (value: number | null | undefined) =>
    value == null ? '—' : mask(percentFormatter.format(value / 100))
  const formatRiskPercent = (value: number | null | undefined) =>
    value == null ? '—' : mask(percentFormatter.format(value))
  const formatVolatility = (value: number | null | undefined) =>
    value == null ? '—' : mask(volatilityFormatter.format(value))
  const formatRiskRatio = (value: number | null | undefined) =>
    value == null ? '—' : ratioFormatter.format(value)

  const chooseBenchmark = (benchmark: BenchmarkMatch) => {
    if (selectedKeys.has(benchmarkKey(benchmark))) return
    const next = [...selected, benchmark].slice(0, MAX_PERFORMANCE_BENCHMARKS)
    setSelected(next)
    writeBenchmarkSelections(workspaceId, next)
    setQuery('')
    setDebouncedQuery('')
  }

  const removeBenchmark = (key: string) => {
    const next = selected.filter((benchmark) => benchmarkKey(benchmark) !== key)
    setSelected(next)
    writeBenchmarkSelections(workspaceId, next)
  }

  const deleteCustomBenchmarkMutation = useMutation({
    mutationFn: (benchmark: CustomBenchmark) =>
      assets.deleteCustomBenchmark(benchmark.id, workspaceId),
    onSuccess: (_, benchmark) => {
      queryClient.invalidateQueries({ queryKey: ['custom-benchmarks', workspaceId] })
      queryClient.invalidateQueries({ queryKey: ['asset-performance', workspaceId] })
      removeBenchmark(`custom:${benchmark.id}`)
      toast.success(t('assets.customBenchmarkDeleted', { name: benchmark.name }))
    },
    onError: (error) => {
      toast.error(apiErrorDetail(error) ?? t('assets.customBenchmarkDeleteError'))
    },
  })

  const toggleWallet = (walletId: string) => {
    const isSelected = selectedWalletIds.includes(walletId)
    setSelectedWalletIds(
      isSelected
        ? selectedWalletIds.filter((id) => id !== walletId)
        : [...selectedWalletIds, walletId],
    )
    if (!isSelected) {
      const childIds = new Set((holdingsByGroup.get(walletId) ?? []).map((item) => item.id))
      setSelectedAssetIds(selectedAssetIds.filter((id) => !childIds.has(id)))
    }
  }

  const matchesSelection = (view: PerformanceView) => {
    const members = existingMembers(view)
    return isSameSelection(members, selectedWalletIds, selectedAssetIds)
  }
  const activeView = scope === 'custom' ? savedViews.find(matchesSelection) : undefined
  const editingView = savedViews.find((view) => view.id === editingViewId)
  const editingViewChanged = !!editingView && !matchesSelection(editingView)

  const applyView = (view: PerformanceView) => {
    // Members deleted since the view was saved are skipped; members the
    // active collection only hides are kept.
    const members = existingMembers(view)
    setScope('custom')
    setSelectedWalletIds(members.walletIds)
    setSelectedAssetIds(members.assetIds)
    setEditingViewId(view.id)
    setScopeOpen(false)
  }

  /**
   * Save this workspace's views, computed by `change` from the latest ones.
   * Preferences are read fresh right before the write, so a view or setting
   * saved from another tab since this one loaded is kept. This narrows the
   * race but doesn't close it: the server replaces the whole preferences
   * object, so a write from another tab between our read and our write is
   * still lost. A `change` that returns null writes nothing; the fresh
   * preferences are still shown, so this tab catches up with the other.
   */
  const storeViews = async (
    change: (views: PerformanceView[]) => PerformanceView[] | null,
  ) => {
    setSavingView(true)
    try {
      const fresh = await authApi.me()
      const views = change(readSavedViews(fresh.preferences, workspaceId))
      if (!views) {
        updateUser(fresh)
        return false
      }
      const updated = await authApi.updateMe({
        preferences: withSavedViews(fresh.preferences, workspaceId, views),
      })
      updateUser(updated)
      return true
    } catch {
      toast.error(t('assets.performanceViewSaveError'))
      return false
    } finally {
      setSavingView(false)
    }
  }

  const saveNewView = async () => {
    const name = viewName.trim()
    if (!name) return
    const view: PerformanceView = {
      id: newViewId(),
      name,
      walletIds: [...selectedWalletIds],
      assetIds: [...selectedAssetIds],
    }
    if (await storeViews((views) => [...views, view])) {
      setEditingViewId(view.id)
      setViewName('')
      toast.success(t('assets.performanceViewSaved', { name }))
    }
  }

  const updateEditingView = async () => {
    if (!editingView) return
    // Another tab may have deleted the view since. Then nothing is written,
    // and the selection stays, so it can be saved as a new view.
    let deleted = false
    const update = (views: PerformanceView[]) => {
      if (!views.some((view) => view.id === editingView.id)) {
        deleted = true
        return null
      }
      return views.map((view) =>
        view.id === editingView.id
          ? { ...view, walletIds: [...selectedWalletIds], assetIds: [...selectedAssetIds] }
          : view,
      )
    }
    if (await storeViews(update)) {
      toast.success(t('assets.performanceViewSaved', { name: editingView.name }))
    } else if (deleted) {
      setEditingViewId(null)
      toast.error(t('assets.performanceViewGone', { name: editingView.name }))
    }
  }

  const deleteView = async (view: PerformanceView) => {
    if (await storeViews((views) => views.filter((item) => item.id !== view.id))) {
      if (editingViewId === view.id) setEditingViewId(null)
      toast.success(t('assets.performanceViewDeleted', { name: view.name }))
    }
  }

  const toggleAsset = (assetId: string) => {
    setSelectedAssetIds(
      selectedAssetIds.includes(assetId)
        ? selectedAssetIds.filter((id) => id !== assetId)
        : [...selectedAssetIds, assetId],
    )
  }

  const data = performance.data
  const hasData = !!data && data.points.length >= 2 && data.portfolio_return != null
  const availableBenchmarks = useMemo(
    () =>
      selected
        .map((benchmark, index) => ({ benchmark, index }))
        .filter(({ benchmark }) =>
          data?.benchmarks.some(
            (metric) =>
              metric.key === benchmarkKey(benchmark) &&
              !metric.source_error &&
              metric.benchmark_return != null,
          ),
        ),
    [selected, data],
  )
  const sourceErrorMessages = {
    unavailable: t('assets.performanceSourceError'),
    rate_limited: t('assets.performanceSourceRateLimited'),
    no_data: t('assets.performanceSourceNoData'),
    no_fx_rate: t('assets.performanceSourceNoFxRate'),
  }
  const riskRows = [
    ...(data?.risk
      ? [{ key: 'portfolio', name: t('assets.performanceRiskPortfolio'), risk: data.risk }]
      : []),
    ...(data?.benchmarks ?? []).flatMap((item) =>
      item.risk
        ? [
            {
              key: item.key,
              name:
                item.provider === 'custom'
                  ? (customBenchmarksById.get(item.symbol)?.name ??
                    selected.find((benchmark) => benchmarkKey(benchmark) === item.key)?.name ??
                    item.symbol)
                  : item.symbol,
              risk: item.risk,
            },
          ]
        : [],
    ),
  ]
  const riskWindow = riskRows[0]?.risk
  // The window is cut short when the first valuation comes after the start
  // of the period that was asked for. "All" starts at the first trade, so it
  // is never cut short.
  const riskWindowLimited =
    !!data &&
    !!riskWindow &&
    performanceWindowLimited(
      data.period,
      riskWindow.start_date,
      data.period === 'max'
        ? riskWindow.start_date
        : requestedPeriodStart(data.period, data.end_date),
    )
  const hasCurrentPerformanceSelection =
    !emptyCollection && !emptyCustomScope && !inventoryFailed && !waitingForInputs
  const chartData = useMemo(
    () =>
      (data?.points ?? []).map((point) => {
        const row: Record<string, string | number | null> = {
          date: point.date,
          // The x position: dates sit on a time scale, spaced by real time.
          time: dateToTimestamp(point.date),
          portfolio: point.portfolio,
        }
        selected.forEach((benchmark, index) => {
          row[`benchmark_${index}`] = point.benchmarks?.[benchmarkKey(benchmark)] ?? null
        })
        return row
      }),
    [data?.points, selected],
  )
  // Axis ticks keep only the decimals they need, as many as the chart's span
  // asks for, so a chart that moves 0.004% still gets distinct labels (#689).
  const axisFormatter = useMemo(() => {
    const plotted = chartData.flatMap((row) =>
      Object.entries(row)
        .filter(([key]) => key === 'portfolio' || key.startsWith('benchmark_'))
        .map(([, value]) => (typeof value === 'number' ? value : null)),
    )
    return new Intl.NumberFormat(locale, {
      style: 'percent',
      maximumFractionDigits: percentAxisFractionDigits(plotted),
    })
  }, [locale, chartData])
  // Drag across the chart to measure the return between two dates. The
  // selection belongs to the data it was made on, so a refetch drops it.
  const [range, setRange] = useState<{
    start: string
    end: string
    source: typeof chartData
  } | null>(null)
  const [dragging, setDragging] = useState(false)
  const draggingRef = useRef(false)
  // Touch path: two fingers on the chart, one at each end of the period. One
  // finger is left to scroll the page and move the tooltip.
  const [chartArea, setChartArea] = useState<HTMLDivElement | null>(null)
  const dateAtRef = useRef<((x: number) => string | null) | null>(null)
  const trackDateAt = useCallback((dateAt: ((x: number) => string | null) | null) => {
    dateAtRef.current = dateAt
  }, [])
  useEffect(() => {
    if (!chartArea) return
    let touching = false
    // The fingers on the chart: a thumb resting elsewhere on the screen is in
    // `touches` too, and must not count as one end of the period.
    const chartTouches = (event: TouchEvent) =>
      Array.from(event.touches).filter(
        (touch) => followed.has(touch.target) || chartArea.contains(touch.target as Node),
      )
    const fingerDates = (event: TouchEvent): [string, string] | null => {
      const dateAt = dateAtRef.current
      const touches = chartTouches(event)
      if (!dateAt || touches.length !== 2) return null
      // Pixels count from the chart's own box, as Recharts' scales do.
      const surface = chartArea.querySelector('.recharts-wrapper') ?? chartArea
      const left = surface.getBoundingClientRect().left
      const first = dateAt(touches[0].clientX - left)
      const second = dateAt(touches[1].clientX - left)
      return first && second ? [first, second] : null
    }
    const select = (event: TouchEvent) => {
      if (chartTouches(event).length !== 2) return
      // Keeps the browser from zooming or scrolling under the fingers.
      if (event.cancelable) event.preventDefault()
      const dates = fingerDates(event)
      if (!dates) return
      if (!touching) {
        touching = true
        setDragging(true)
        setMarkingRange(false)
      }
      const [start, end] = dates
      setRange((current) =>
        current?.start === start && current.end === end && current.source === chartData
          ? current
          : { start, end, source: chartData },
      )
    }
    const release = (event: TouchEvent) => {
      if (chartTouches(event).length === 0) unfollow()
      if (!touching || chartTouches(event).length >= 2) return
      touching = false
      setDragging(false)
      // Both fingers on the same date measure nothing, as a click doesn't.
      setRange((current) => (current && current.start === current.end ? null : current))
    }
    // A finger's events go to the element it first touched, even once the
    // chart redraws it away, and a removed element no longer passes them up
    // to the chart. So each finger's first element is listened to directly,
    // for when it has been removed; while it is still in place, its events
    // reach the chart's own listeners.
    const followed = new Set<EventTarget>()
    const detachedMove = (event: TouchEvent) => {
      if (!(event.target as Node).isConnected) select(event)
    }
    const detachedRelease = (event: TouchEvent) => {
      if (!(event.target as Node).isConnected) release(event)
    }
    const follow = (event: TouchEvent) => {
      for (const touch of Array.from(event.touches)) {
        const target = touch.target
        if (target === chartArea || followed.has(target)) continue
        if (!chartArea.contains(target as Node)) continue
        followed.add(target)
        target.addEventListener('touchmove', detachedMove as EventListener, options)
        target.addEventListener('touchend', detachedRelease as EventListener)
        target.addEventListener('touchcancel', detachedRelease as EventListener)
      }
    }
    const unfollow = () => {
      for (const target of followed) {
        target.removeEventListener('touchmove', detachedMove as EventListener)
        target.removeEventListener('touchend', detachedRelease as EventListener)
        target.removeEventListener('touchcancel', detachedRelease as EventListener)
      }
      followed.clear()
    }
    const start = (event: TouchEvent) => {
      follow(event)
      const touches = chartTouches(event)
      if (touches.length === 1) {
        // Recharts moves its tooltip on a finger's moves only, so a finger
        // held still showed nothing until it moved. A mouse move at the
        // finger shows that date as soon as it lands.
        const [touch] = touches
        const surface = chartArea.querySelector('.recharts-wrapper') ?? chartArea
        surface.dispatchEvent(
          new MouseEvent('mousemove', {
            bubbles: true,
            clientX: touch.clientX,
            clientY: touch.clientY,
          }),
        )
        return
      }
      select(event)
    }
    const options = { passive: false }
    chartArea.addEventListener('touchstart', start, options)
    chartArea.addEventListener('touchmove', select, options)
    chartArea.addEventListener('touchend', release)
    chartArea.addEventListener('touchcancel', release)
    return () => {
      chartArea.removeEventListener('touchstart', start)
      chartArea.removeEventListener('touchmove', select)
      chartArea.removeEventListener('touchend', release)
      chartArea.removeEventListener('touchcancel', release)
      unfollow()
      if (touching) setDragging(false)
    }
  }, [chartArea, chartData])
  // Keyboard path: with the chart focused, the arrow keys move the tooltip;
  // Enter or Space marks the start at that date, again marks the end, and
  // Escape clears. True while a start is marked and the end isn't yet.
  const [markingRange, setMarkingRange] = useState(false)
  const activeDateRef = useRef<string | null>(null)
  const trackActiveDate = useCallback((label: string | null) => {
    activeDateRef.current = label
  }, [])
  const onChartKeyDown = (event: KeyboardEvent<HTMLDivElement>) => {
    if (event.key === 'Escape') {
      setRange(null)
      setMarkingRange(false)
      return
    }
    if (event.key !== 'Enter' && event.key !== ' ') return
    const label = activeDateRef.current
    if (!label) return
    // Handled here, before the chart's own Enter (which hides the tooltip)
    // and the page scroll on Space.
    event.preventDefault()
    event.stopPropagation()
    if (markingRange && range?.source === chartData) {
      setRange({ ...range, end: label })
      setMarkingRange(false)
    } else {
      setRange({ start: label, end: label, source: chartData })
      setMarkingRange(true)
    }
  }
  const indexByDate = useMemo(
    () => new Map(chartData.map((row, index) => [String(row.date), index])),
    [chartData],
  )
  const rangeStats = useMemo(() => {
    if (!range || range.source !== chartData) return null
    const startIndex = indexByDate.get(range.start)
    const endIndex = indexByDate.get(range.end)
    if (startIndex === undefined || endIndex === undefined || startIndex === endIndex) return null
    const first = Math.min(startIndex, endIndex)
    const last = Math.max(startIndex, endIndex)
    const from = chartData[first]
    const to = chartData[last]
    const between = (key: string) =>
      from[key] == null || to[key] == null ? null : periodReturn(Number(from[key]), Number(to[key]))
    // A money-weighted range depends on the money moved inside it, so it is
    // solved again rather than derived from the cumulative line.
    const series = data?.method === 'mwr' ? data.money_weighted : null
    const dates = chartData.map((row) => String(row.date))
    const solved = (values?: number[], flows?: MoneyFlow[]) =>
      values && flows ? moneyWeightedReturn(dates, values, flows, first, last) : null
    return {
      startDate: String(from.date),
      endDate: String(to.date),
      portfolio: series ? solved(series.values, series.flows) : between('portfolio'),
      benchmarks: selected.map((benchmark, index) => {
        const key = `benchmark_${index}`
        // As under time-weighted, a range reaching outside a benchmark's
        // own data has no return for it.
        if (!series || from[key] == null || to[key] == null) return between(key)
        return solved(
          series.benchmark_values[benchmarkKey(benchmark)],
          series.benchmark_flows[benchmarkKey(benchmark)],
        )
      }),
    }
  }, [range, chartData, indexByDate, selected, data])
  // Within about six months, month labels alone repeat; show the day too.
  const firstTime = chartData.length ? Number(chartData[0].time) : 0
  const lastTime = chartData.length ? Number(chartData[chartData.length - 1].time) : 0
  const shortSpan = chartData.length > 1 && isShortSpan(firstTime, lastTime)
  const xTicks = useMemo(() => timeAxisTicks(firstTime, lastTime), [firstTime, lastTime])
  // The chart's parts that a selected period doesn't change, built once per
  // data set: a finger moving the period then redraws only what it changes,
  // which keeps the selection under the finger on a phone.
  const chartBackdrop = useMemo(
    () => (
      <>
        <defs>
          <linearGradient id={`${chartId}-fill`} x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor="#10B981" stopOpacity={0.16} />
            <stop offset="100%" stopColor="#10B981" stopOpacity={0.01} />
          </linearGradient>
        </defs>
        <CartesianGrid
          strokeDasharray="3 5"
          vertical={false}
          stroke="var(--border)"
        />
        <ReferenceLine
          y={0}
          stroke="var(--muted-foreground)"
          strokeDasharray="4 4"
          strokeOpacity={0.5}
        />
        <XAxis
          dataKey="time"
          type="number"
          scale="time"
          domain={['dataMin', 'dataMax']}
          ticks={xTicks}
          tick={{ fontSize: 11, fill: 'var(--muted-foreground)' }}
          axisLine={false}
          tickLine={false}
          tickMargin={12}
          minTickGap={8}
          tickFormatter={(value: number) =>
            new Date(value).toLocaleDateString(dateLocale, {
              timeZone: 'UTC',
              ...(shortSpan
                ? { day: 'numeric', month: 'short' }
                : { month: 'short', year: '2-digit' }),
            })
          }
        />
        <YAxis
          tick={{ fontSize: 11, fill: 'var(--muted-foreground)' }}
          axisLine={false}
          tickLine={false}
          width="auto"
          tickMargin={8}
          tickFormatter={(value: number) => mask(axisFormatter.format(value / 100))}
        />
      </>
    ),
    [chartId, xTicks, dateLocale, shortSpan, mask, axisFormatter],
  )
  const chartSeries = useMemo(
    () => (
      <>
        <Area
          type="monotone"
          dataKey="portfolio"
          name={t('assets.performancePeriodReturn')}
          stroke="#10B981"
          strokeWidth={2.5}
          fill={`url(#${chartId}-fill)`}
          baseValue={0}
          dot={false}
          activeDot={{ r: 4, stroke: 'var(--card)', strokeWidth: 2 }}
          isAnimationActive={false}
        />
        {availableBenchmarks.map(({ benchmark, index }) => (
          <Line
            key={benchmarkKey(benchmark)}
            type="monotone"
            dataKey={`benchmark_${index}`}
            name={benchmark.name}
            stroke={BENCHMARK_COLORS[index]}
            strokeDasharray={BENCHMARK_DASHES[index]}
            strokeWidth={1.75}
            dot={false}
            activeDot={{ r: 4, stroke: 'var(--card)', strokeWidth: 2 }}
            isAnimationActive={false}
          />
        ))}
      </>
    ),
    [t, chartId, availableBenchmarks],
  )
  const chartLabel = (state: { activeLabel?: unknown } | null | undefined) =>
    labelDate(state?.activeLabel)
  // A benchmark whose history begins after the portfolio's is compared from
  // its own first date; the card and legend say so.
  const benchmarkStartDate = (key: string) => {
    const start = data?.benchmarks.find((metric) => metric.key === key)?.start_date
    return start && start !== data?.start_date ? start : null
  }

  const scopeLabel =
    scope === 'all'
      ? t('assets.performanceAllAssets')
      : (activeView?.name ?? t('assets.performanceCustomAssets'))
  const selectionCount = selectedWalletIds.length + selectedAssetIds.length
  const showComparisonSidebar = selected.length > 0 && selected.length <= 3

  return (
    <section
      className="min-w-0 overflow-hidden rounded-xl border border-border bg-card shadow-sm"
      aria-labelledby={`${chartId}-title`}
    >
      <div className="flex flex-col gap-5 p-4 sm:p-6 lg:flex-row lg:items-center lg:justify-between">
        <div className="flex items-start gap-3">
          <div className="flex size-10 shrink-0 items-center justify-center rounded-xl bg-primary/10 text-primary">
            <Activity size={20} aria-hidden="true" />
          </div>
          <div>
            <h2
              id={`${chartId}-title`}
              className="text-lg font-semibold tracking-tight text-foreground"
            >
              {t('assets.performanceTitle')}
            </h2>
            <p className="mt-1 text-sm text-muted-foreground">
              {t('assets.performanceDescription')}
            </p>
          </div>
        </div>
        {/* Seven equal buttons from sm up. On a phone seven don't fit in a row
            at 44 px each, so they wrap four to a row, a label longer than a
            quarter taking the room it needs ("Depuis janv."). From sm up a
            long label wraps inside its share of the row. */}
        <div
          role="group"
          aria-label={t('assets.performancePeriod')}
          className="flex shrink-0 flex-wrap gap-1 rounded-lg bg-muted/60 p-1 sm:grid sm:grid-cols-7"
        >
          {PERIODS.map((item) => (
            <button
              key={item}
              type="button"
              aria-pressed={period === item}
              onClick={() => setPeriod(item)}
              className={`min-h-11 grow basis-[calc(25%-0.25rem)] max-sm:whitespace-nowrap rounded-md px-2 text-xs font-semibold transition-colors outline-none focus-visible:ring-2 focus-visible:ring-ring sm:min-h-9 sm:px-3 ${
                period === item
                  ? 'bg-card text-foreground shadow-sm'
                  : 'text-muted-foreground hover:bg-card/60 hover:text-foreground'
              }`}
            >
              {t(PERIOD_LABEL_KEYS[item])}
            </button>
          ))}
        </div>
      </div>

      <div className="flex flex-wrap items-end gap-3 border-y border-border bg-muted/20 px-4 py-3 sm:px-6">
        <div className="min-w-0 flex-1 basis-48 sm:flex-none sm:basis-auto">
          <p id={`${chartId}-scope`} className="mb-1.5 text-xs font-medium text-muted-foreground">
            {t('assets.performanceScope')}
          </p>
          <Popover open={scopeOpen} onOpenChange={setScopeOpen}>
            <PopoverTrigger asChild>
              <Button
                variant="outline"
                className="h-10 w-full justify-start bg-card sm:w-auto sm:max-w-80"
                aria-describedby={`${chartId}-scope`}
              >
                <Wallet size={16} className="text-muted-foreground" aria-hidden="true" />
                <span className="truncate">{scopeLabel}</span>
                {scope === 'custom' && (
                  <span className="rounded-md bg-muted px-1.5 py-0.5 text-xs tabular-nums text-muted-foreground">
                    {selectionCount}
                  </span>
                )}
                <ChevronDown
                  size={14}
                  className="ms-auto text-muted-foreground"
                  aria-hidden="true"
                />
              </Button>
            </PopoverTrigger>
            <PopoverContent
              align="start"
              className="flex max-h-[var(--radix-popover-content-available-height)] flex-col w-[min(26rem,calc(100vw-2rem))] overflow-y-auto p-0"
              aria-label={t('assets.performanceScope')}
            >
              <div className="shrink-0 border-b border-border p-4">
                <p className="mb-3 text-sm font-semibold">{t('assets.performanceScope')}</p>
                <div className="flex flex-wrap gap-2">
                  <ScopeChip
                    active={scope === 'all'}
                    onClick={() => {
                      setScope('all')
                      setScopeOpen(false)
                    }}
                  >
                    {t('assets.performanceAllAssets')}
                  </ScopeChip>
                  {savedViews.map((view) => (
                    <ScopeChip
                      key={view.id}
                      active={activeView?.id === view.id}
                      onClick={() => applyView(view)}
                    >
                      <Bookmark size={13} className="shrink-0" aria-hidden="true" />
                      <span className="truncate">{view.name}</span>
                    </ScopeChip>
                  ))}
                  <ScopeChip
                    active={scope === 'custom' && !activeView}
                    onClick={() => {
                      if (scope !== 'custom') setEditingViewId(null)
                      setScope('custom')
                    }}
                  >
                    {t('assets.performanceCustomAssets')}
                  </ScopeChip>
                </div>
              </div>
              {scope === 'custom' && (
                <div className="min-h-24 h-[min(24rem,45dvh)] space-y-2 overflow-y-auto overscroll-contain p-3">
                  {visibleWallets.length === 0 && ungroupedHoldings.length === 0 && (
                    <p role="status" className="py-4 text-center text-[13px] text-muted-foreground">
                      {t('common.noResults')}
                    </p>
                  )}
                  {visibleWallets.map(({ wallet, items }) => {
                    const walletSelected = selectedWalletIds.includes(wallet.id)
                    const expanded = !!scopeFilter || !collapsedWallets.has(wallet.id)
                    return (
                      <div key={wallet.id} className="space-y-0.5">
                        <div className="flex items-center">
                          <label className="flex min-h-11 pointer-fine:min-h-9 min-w-0 flex-1 cursor-pointer items-center gap-2 rounded-md px-2 text-[13px] font-medium hover:bg-muted/60">
                            <input
                              type="checkbox"
                              checked={walletSelected}
                              onChange={() => toggleWallet(wallet.id)}
                              className="size-3.5 shrink-0 rounded border-border accent-primary"
                            />
                            <span
                              className="h-2.5 w-2.5 shrink-0 rounded-full"
                              style={{ backgroundColor: wallet.color }}
                            />
                            <span className="min-w-0 truncate">{wallet.name}</span>
                          </label>
                          {items.length > 0 && !scopeFilter && (
                            <Button
                              type="button"
                              variant="ghost"
                              size="icon"
                              className="size-11 shrink-0 pointer-fine:size-9"
                              aria-label={wallet.name}
                              aria-expanded={expanded}
                              onClick={() => toggleCollapsed(wallet.id)}
                            >
                              <ChevronDown className={expanded ? '' : '-rotate-90 rtl:rotate-90'} />
                            </Button>
                          )}
                        </div>
                        {expanded && items.map((holding) => (
                          <label
                            key={holding.id}
                            className={`ms-6 flex min-h-11 pointer-fine:min-h-8 items-center gap-2 rounded-md px-2 text-[13px] ${
                              walletSelected
                                ? 'cursor-not-allowed text-muted-foreground/60'
                                : 'cursor-pointer text-muted-foreground hover:bg-muted/60'
                            }`}
                          >
                            <input
                              type="checkbox"
                              checked={walletSelected || selectedAssetIds.includes(holding.id)}
                              disabled={walletSelected}
                              onChange={() => toggleAsset(holding.id)}
                              className="size-3.5 shrink-0 rounded border-border accent-primary"
                            />
                            {holdingLabel(holding)}
                          </label>
                        ))}
                      </div>
                    )
                  })}
                  {ungroupedHoldings.length > 0 && (
                    <div className="space-y-0.5">
                      <p className="text-xs font-semibold text-muted-foreground">
                        {t('assets.ungrouped')}
                      </p>
                      {ungroupedHoldings.map((holding) => (
                        <label
                          key={holding.id}
                          className="flex min-h-11 pointer-fine:min-h-8 cursor-pointer items-center gap-2 rounded-md px-2 text-[13px] text-muted-foreground hover:bg-muted/60"
                        >
                          <input
                            type="checkbox"
                            checked={selectedAssetIds.includes(holding.id)}
                            onChange={() => toggleAsset(holding.id)}
                            className="size-3.5 shrink-0 rounded border-border accent-primary"
                          />
                          {holdingLabel(holding)}
                        </label>
                      ))}
                    </div>
                  )}
                  <div className="space-y-2 border-t border-border pt-3">
                    {editingView && (
                      <div className="flex flex-wrap items-center gap-2">
                        {editingViewChanged && (
                          <Button
                            size="sm"
                            variant="outline"
                            className="h-auto min-h-9 max-w-full whitespace-normal"
                            disabled={savingView}
                            onClick={updateEditingView}
                          >
                            {t('assets.performanceViewUpdate', { name: editingView.name })}
                          </Button>
                        )}
                        <Button
                          size="sm"
                          variant="ghost"
                          disabled={savingView}
                          onClick={() => deleteView(editingView)}
                          className="h-auto min-h-9 max-w-full whitespace-normal text-rose-600 hover:text-rose-700"
                        >
                          <Trash2 size={14} />
                          {t('assets.performanceViewDelete', { name: editingView.name })}
                        </Button>
                      </div>
                    )}
                    {!activeView &&
                      (selectedWalletIds.length > 0 || selectedAssetIds.length > 0) && (
                        <form
                          className="flex flex-wrap gap-2"
                          onSubmit={(event) => {
                            event.preventDefault()
                            void saveNewView()
                          }}
                        >
                          <Input
                            value={viewName}
                            onChange={(event) => setViewName(event.target.value)}
                            placeholder={t('assets.performanceViewNamePlaceholder')}
                            aria-label={t('assets.performanceViewNamePlaceholder')}
                            maxLength={40}
                            className="min-w-0 text-sm"
                          />
                          <Button type="submit" size="sm" disabled={savingView || !viewName.trim()}>
                            <Bookmark size={14} />
                            {t('assets.performanceViewSave')}
                          </Button>
                        </form>
                      )}
                  </div>
                </div>
              )}
              {scope === 'custom' && (
                <div className="relative shrink-0 border-t border-border px-3 py-2">
                  <Search className="absolute start-6 top-1/2 size-4 -translate-y-1/2 text-muted-foreground" aria-hidden="true" />
                  <Input
                    ref={scopeSearchRef}
                    type="search"
                    className="h-11 ps-9 pe-12 pointer-fine:h-9 pointer-fine:pe-10 md:text-[13px] [&::-webkit-search-cancel-button]:hidden"
                    value={scopeQuery}
                    onChange={(event) => setScopeQuery(event.target.value)}
                    aria-label={t('cmdk.triggerShortLabel')}
                    placeholder={t('cmdk.triggerShortLabel')}
                  />
                  {scopeQuery && (
                    <Hint label={t('splitGroups.clearSearch')}>
                      <Button
                        type="button"
                        variant="ghost"
                        size="icon"
                        className="absolute end-3 top-2 size-11 text-muted-foreground pointer-fine:size-9"
                        aria-label={t('splitGroups.clearSearch')}
                        onClick={() => {
                          setScopeQuery('')
                          scopeSearchRef.current?.focus()
                        }}
                      >
                        <X aria-hidden="true" />
                      </Button>
                    </Hint>
                  )}
                </div>
              )}
              <div className="flex shrink-0 flex-wrap items-center gap-2 border-t border-border p-3">
                <p className="text-xs text-muted-foreground" aria-live="polite">
                  {scope === 'custom'
                    ? t('assets.performanceSelectionCount', { count: selectionCount })
                    : t('assets.performanceAllAssets')}
                </p>
                <div className="ms-auto flex flex-wrap items-center gap-2">
                  {scope === 'custom' && (
                    <Button
                      type="button"
                      size="sm"
                      variant="ghost"
                      className="h-auto min-h-11 whitespace-normal sm:min-h-8"
                      disabled={selectionCount === 0}
                      onClick={() => {
                        setSelectedWalletIds([])
                        setSelectedAssetIds([])
                        setEditingViewId(null)
                      }}
                    >
                      {t('assets.performanceClearSelection')}
                    </Button>
                  )}
                  <Button
                    size="sm"
                    variant="secondary"
                    className="min-h-11 sm:min-h-8"
                    onClick={() => setScopeOpen(false)}
                  >
                    {t('common.close')}
                  </Button>
                </div>
              </div>
            </PopoverContent>
          </Popover>
        </div>

        {/* On a phone the toggle takes its own row, and a label that doesn't
            fit half of it ("Ponderado pelo dinheiro") puts the other button on
            the next line instead of running out of its own. From sm up it is
            the two-column toggle it was. */}
        <div className="min-w-0 grow basis-full sm:grow-0 sm:basis-auto">
          <p id={`${chartId}-method`} className="mb-1.5 text-xs font-medium text-muted-foreground">
            {t('assets.performanceMethod')}
          </p>
          <div
            role="group"
            aria-labelledby={`${chartId}-method`}
            className="flex flex-wrap gap-1 rounded-lg bg-muted/60 p-1 sm:grid sm:h-10 sm:grid-cols-2"
          >
            {METHODS.map((item) => (
              <button
                key={item}
                type="button"
                aria-pressed={method === item}
                onClick={() => setMethod(item)}
                className={`min-h-11 grow basis-[calc(50%-0.125rem)] rounded-md px-3 text-xs font-semibold whitespace-nowrap transition-colors sm:min-h-0 outline-none focus-visible:ring-2 focus-visible:ring-ring ${
                  method === item
                    ? 'bg-card text-foreground shadow-sm'
                    : 'text-muted-foreground hover:bg-card/60 hover:text-foreground'
                }`}
              >
                {item === 'twr'
                  ? t('assets.performanceMethodTimeWeighted')
                  : t('assets.performanceMethodMoneyWeighted')}
              </button>
            ))}
          </div>
        </div>

        {benchmarksEnabled && (
          <Popover
            open={benchmarkOpen}
            onOpenChange={(open) => {
              setBenchmarkOpen(open)
              if (!open) {
                setQuery('')
                setDebouncedQuery('')
              }
            }}
          >
            <PopoverTrigger asChild>
              <Button variant="outline" className="h-10 bg-card">
                <Plus size={16} aria-hidden="true" />
                {t('assets.performanceCompare')}
                {selected.length > 0 && (
                  <span className="rounded-md bg-primary/10 px-1.5 py-0.5 text-xs tabular-nums text-primary">
                    {selected.length}
                  </span>
                )}
              </Button>
            </PopoverTrigger>
            <PopoverContent
              align="start"
              className="max-h-[var(--radix-popover-content-available-height)] w-[min(24rem,calc(100vw-2rem))] overflow-y-auto p-0"
              aria-label={t('assets.performanceBenchmarks')}
            >
              <div className="space-y-3 p-4">
                <div className="flex items-center justify-between gap-3">
                  <p className="text-sm font-semibold">{t('assets.performanceBenchmarks')}</p>
                  <span className="text-xs tabular-nums text-muted-foreground">
                    {selected.length} / {MAX_PERFORMANCE_BENCHMARKS}
                  </span>
                </div>
                {selected.length < MAX_PERFORMANCE_BENCHMARKS ? (
                  <>
                    <div className="relative">
                      <Search
                        size={16}
                        className="absolute start-3 top-1/2 -translate-y-1/2 text-muted-foreground"
                        aria-hidden="true"
                      />
                      <Input
                        value={query}
                        onChange={(event) => setQuery(event.target.value)}
                        placeholder={t('assets.benchmarkSearchPlaceholder')}
                        aria-label={t('assets.benchmarkSearchPlaceholder')}
                        className="h-10 ps-9 pe-10"
                      />
                      {query && (
                        <Button
                          type="button"
                          variant="ghost"
                          size="icon-sm"
                          onClick={() => setQuery('')}
                          className="absolute end-1 top-1/2 -translate-y-1/2"
                          aria-label={t('common.close')}
                        >
                          <X size={15} aria-hidden="true" />
                        </Button>
                      )}
                    </div>
                    <p className="text-xs leading-relaxed text-muted-foreground">
                      {t('assets.benchmarkSearchHint')}
                    </p>
                  </>
                ) : (
                  <p className="text-xs text-muted-foreground">
                    {t('assets.performanceBenchmarkLimit')}
                  </p>
                )}
                {selected.length > 0 && (
                  <div className="flex flex-wrap gap-1.5">
                    {selected.map((benchmark, index) => (
                      <div
                        key={benchmarkKey(benchmark)}
                        className="inline-flex max-w-full items-center gap-2 rounded-lg border border-border py-0.5 ps-2.5 pe-0.5"
                      >
                        <span
                          className="size-2 shrink-0 rounded-full"
                          style={{ backgroundColor: BENCHMARK_COLORS[index] }}
                        />
                        <span className="truncate text-xs font-medium" title={benchmark.name}>
                          {benchmark.name}
                        </span>
                        <Button
                          variant="ghost"
                          size="icon-sm"
                          onClick={() => removeBenchmark(benchmarkKey(benchmark))}
                          aria-label={t('assets.performanceRemoveBenchmark', {
                            name: benchmark.name,
                          })}
                        >
                          <X size={14} aria-hidden="true" />
                        </Button>
                      </div>
                    ))}
                  </div>
                )}
              </div>
              {query.trim().length >= 2 && selected.length < MAX_PERFORMANCE_BENCHMARKS && (
                <div
                  className="border-t border-border"
                  aria-live="polite"
                  aria-busy={search.isFetching || query.trim() !== debouncedQuery}
                >
                  {search.isFetching || query.trim() !== debouncedQuery ? (
                    <div className="space-y-2 p-3">
                      <Skeleton className="h-10" />
                      <Skeleton className="h-10" />
                    </div>
                  ) : search.isError ? (
                    <p className="p-4 text-sm text-rose-600 dark:text-rose-400">
                      {apiErrorDetail(search.error) ?? t('assets.performanceLoadError')}
                    </p>
                  ) : searchMatches.length > 0 ? (
                    <div className="max-h-[min(16rem,35dvh)] overflow-y-auto overscroll-contain p-1">
                      {searchMatches.map((match) => (
                        <button
                          key={benchmarkKey(match)}
                          type="button"
                          onClick={() => chooseBenchmark(match)}
                          className="flex min-h-12 w-full items-center gap-3 rounded-md px-3 py-2.5 text-start outline-none hover:bg-muted/60 focus-visible:bg-muted focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
                        >
                          <span className="min-w-0 flex-1">
                            <span className="block truncate text-sm font-medium">{match.name}</span>
                            <span className="block text-xs text-muted-foreground">
                              {match.symbol}
                              {match.exchange ? ` · ${match.exchange}` : ''}
                            </span>
                          </span>
                          <Plus
                            size={16}
                            className="shrink-0 text-muted-foreground"
                            aria-hidden="true"
                          />
                        </button>
                      ))}
                    </div>
                  ) : (
                    <p className="p-4 text-sm text-muted-foreground">
                      {t('assets.benchmarkNoResults')}
                    </p>
                  )}
                </div>
              )}
              {(customBenchmarksList.length > 0 ||
                canWrite ||
                customBenchmarks.isLoading ||
                customBenchmarks.isError) && (
                <div className="space-y-2 border-t border-border p-3">
                  <div className="flex items-center justify-between gap-2">
                    <p className="text-xs font-semibold text-muted-foreground">
                      {t('assets.customBenchmarksTitle')}
                    </p>
                    {canWrite && (
                      <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        className="h-7 px-2 text-xs"
                        onClick={() => {
                          setBenchmarkOpen(false)
                          setEditingCustomBenchmark(null)
                          setCustomDialogOpen(true)
                        }}
                      >
                        <Plus size={13} aria-hidden="true" />
                        {t('assets.customBenchmarkCreate')}
                      </Button>
                    )}
                  </div>
                  {customBenchmarks.isLoading ? (
                    <div className="space-y-2">
                      <Skeleton className="h-9" />
                    </div>
                  ) : customBenchmarks.isError ? (
                    <div className="space-y-2" role="alert">
                      <p className="text-xs text-rose-600 dark:text-rose-400">
                        {apiErrorDetail(customBenchmarks.error) ?? t('assets.performanceLoadError')}
                      </p>
                      <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        disabled={customBenchmarks.isFetching}
                        onClick={() => customBenchmarks.refetch()}
                      >
                        {t('common.retry')}
                      </Button>
                    </div>
                  ) : customBenchmarksList.length > 0 ? (
                    <div className="max-h-[min(14rem,30dvh)] space-y-1 overflow-y-auto overscroll-contain">
                      {customBenchmarksList.map((cb) => {
                        const isSelected = selectedKeys.has(`custom:${cb.id}`)
                        const atLimit = selected.length >= MAX_PERFORMANCE_BENCHMARKS
                        const composition = formatBenchmarkComposition(cb.components, locale)
                        return (
                          <div
                            key={cb.id}
                            className="flex items-center gap-1 rounded-md px-1.5 py-1 hover:bg-muted/60"
                          >
                            <button
                              type="button"
                              disabled={isSelected || atLimit}
                              onClick={() =>
                                chooseBenchmark({
                                  provider: 'custom',
                                  symbol: cb.id,
                                  name: cb.name,
                                  exchange: null,
                                })
                              }
                              className="flex min-w-0 flex-1 items-center gap-2 rounded-sm px-1.5 py-1 text-start outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:cursor-not-allowed disabled:opacity-50"
                            >
                              <span className="min-w-0 flex-1">
                                <span className="block truncate text-sm font-medium">
                                  {cb.name}
                                </span>
                                <span
                                  className="block truncate text-xs text-muted-foreground"
                                  title={composition}
                                >
                                  {composition}
                                </span>
                              </span>
                              {isSelected ? (
                                <Check
                                  size={15}
                                  className="shrink-0 text-primary"
                                  aria-hidden="true"
                                />
                              ) : (
                                <Plus
                                  size={15}
                                  className="shrink-0 text-muted-foreground"
                                  aria-hidden="true"
                                />
                              )}
                            </button>
                            {canWrite && (
                              <>
                                <Button
                                  type="button"
                                  variant="ghost"
                                  size="icon-sm"
                                  onClick={() => {
                                    setBenchmarkOpen(false)
                                    setEditingCustomBenchmark(cb)
                                    setCustomDialogOpen(true)
                                  }}
                                  aria-label={t('assets.customBenchmarkEditLabel', {
                                    name: cb.name,
                                  })}
                                >
                                  <Pencil size={14} aria-hidden="true" />
                                </Button>
                                <Button
                                  type="button"
                                  variant="ghost"
                                  size="icon-sm"
                                  disabled={deleteCustomBenchmarkMutation.isPending}
                                  onClick={() => deleteCustomBenchmarkMutation.mutate(cb)}
                                  aria-label={t('assets.customBenchmarkDeleteLabel', {
                                    name: cb.name,
                                  })}
                                  className="text-muted-foreground hover:text-destructive"
                                >
                                  <Trash2 size={14} aria-hidden="true" />
                                </Button>
                              </>
                            )}
                          </div>
                        )
                      })}
                    </div>
                  ) : null}
                </div>
              )}
            </PopoverContent>
          </Popover>
        )}
        {performance.isFetching &&
          !performance.isLoading &&
          !emptyCollection &&
          !emptyCustomScope && (
            <Loader2
              size={16}
              className="my-3 ms-auto animate-spin text-muted-foreground motion-reduce:animate-none"
              aria-label={t('common.loading')}
            />
          )}
      </div>

      <div
        className="p-4 sm:p-6"
        aria-busy={performance.isFetching && !emptyCollection && !emptyCustomScope}
      >
        {emptyCollection ? (
          <PerformanceEmptyState message={t('assets.performanceNoPortfolio')} />
        ) : emptyCustomScope ? (
          <PerformanceEmptyState message={t('assets.performanceNoSelection')}>
            <Button variant="outline" onClick={() => setScopeOpen(true)}>
              {t('assets.performanceSelectAssets')}
            </Button>
          </PerformanceEmptyState>
        ) : inventoryFailed ? (
          <PerformanceEmptyState message={t('assets.performanceLoadError')} error>
            {onRetryInventory && (
              <Button variant="outline" onClick={onRetryInventory}>
                {t('common.retry')}
              </Button>
            )}
          </PerformanceEmptyState>
        ) : performance.isLoading || waitingForInputs ? (
          <div className="space-y-6" role="status" aria-label={t('common.loading')}>
            <div className="space-y-3">
              <Skeleton className="h-4 w-40" />
              <Skeleton className="h-12 w-52" />
              <Skeleton className="h-4 w-64 max-w-full" />
            </div>
            <Skeleton className="h-72 rounded-xl sm:h-80" />
          </div>
        ) : performance.isError && !hasData ? (
          <PerformanceEmptyState
            message={apiErrorDetail(performance.error) ?? t('assets.performanceLoadError')}
            error
          >
            <Button variant="outline" onClick={() => performance.refetch()}>
              {t('common.retry')}
            </Button>
          </PerformanceEmptyState>
        ) : !hasData ? (
          <PerformanceEmptyState message={t('assets.performanceNoData')} />
        ) : (
          <>
            {performance.isError && (
              <div
                role="alert"
                className="mb-4 flex flex-wrap items-center justify-between gap-2 text-sm text-rose-600 dark:text-rose-400"
              >
                <span>{apiErrorDetail(performance.error) ?? t('assets.performanceLoadError')}</span>
                <Button
                  variant="outline"
                  size="sm"
                  disabled={performance.isFetching}
                  onClick={() => performance.refetch()}
                >
                  {t('common.retry')}
                </Button>
              </div>
            )}
            <div className="mb-5">
              {/* "Clear selection" shares the label's line. Beside the dates,
                  whose length changes as a finger moves the period, it wrapped
                  on and off a line of its own and moved the chart under the
                  finger. Here, whether it wraps under the label (on the
                  narrowest phones) depends only on the label and the button,
                  not on the dates. */}
              <div className="flex flex-wrap items-center gap-x-2 gap-y-2">
                <p className="flex min-w-0 items-center gap-2 text-sm font-medium text-muted-foreground">
                  <span className="h-0.5 w-4 shrink-0 rounded-full bg-emerald-500" />
                  {/* The other state's label is drawn invisibly in the same
                      cell (generated content, so it is neither page text nor
                      read out), so the label is as wide in either state and
                      the button wraps the same way. */}
                  <span
                    className="grid after:invisible after:col-start-1 after:row-start-1 after:content-[attr(data-other-label)]"
                    data-other-label={
                      rangeStats
                        ? t('assets.performancePeriodReturn')
                        : t('assets.performanceSelectedPeriod')
                    }
                  >
                    <span className="col-start-1 row-start-1">
                      {rangeStats
                        ? t('assets.performanceSelectedPeriod')
                        : t('assets.performancePeriodReturn')}
                    </span>
                  </span>
                  <HelpPopover help={t('assets.performancePeriodReturnHelp')} />
                </p>
                {/* Always laid out, and only hidden with no period: a drag
                    whose fingers cross the same date clears the period for a
                    moment, and the line it wraps onto would come and go. */}
                <Button
                  variant="ghost"
                  size="sm"
                  // Taller than the label's line: the negative margin keeps
                  // the line's height.
                  className={`-my-2 ms-auto shrink-0 ${rangeStats ? '' : 'invisible'}`}
                  aria-hidden={rangeStats ? undefined : true}
                  tabIndex={rangeStats ? undefined : -1}
                  onClick={() => {
                    setRange(null)
                    setMarkingRange(false)
                  }}
                >
                  <X size={14} aria-hidden="true" />
                  {t('assets.performanceClearSelection')}
                </Button>
              </div>
              <div>
                <p
                  className={`mt-1.5 text-2xl font-semibold tracking-tight tabular-nums sm:text-3xl ${returnColor(rangeStats ? rangeStats.portfolio : data.portfolio_return)}`}
                  aria-live="polite"
                >
                  {formatReturn(rangeStats ? rangeStats.portfolio : data.portfolio_return)}
                </p>
                <p className="mt-1.5 text-xs text-muted-foreground">
                  <time dateTime={rangeStats?.startDate ?? data.start_date}>
                    {formatDate(rangeStats?.startDate ?? data.start_date)}
                  </time>
                  {' – '}
                  <time dateTime={rangeStats?.endDate ?? data.end_date}>
                    {formatDate(rangeStats?.endDate ?? data.end_date)}
                  </time>
                </p>
                <p className="mt-1 text-xs text-muted-foreground">
                  {t('assets.performanceIncludesIncome')}
                </p>
                {!!data.unconverted_payout_currencies?.length && (
                  <p className="mt-1 text-xs text-amber-700 dark:text-amber-400">
                    {t('assetIncome.fxRateMissing', {
                      currencies: data.unconverted_payout_currencies.join(', '),
                    })}
                  </p>
                )}
                {data.valuation_start_date &&
                  data.valuation_start_date > data.start_date && (
                    <p className="mt-1 text-xs text-muted-foreground">
                      {t('assets.performanceValuationCoverage', {
                        date: formatDate(data.valuation_start_date),
                      })}
                    </p>
                  )}
              </div>
            </div>

            <div
              className={`grid min-w-0 gap-6 ${showComparisonSidebar ? 'xl:grid-cols-[minmax(0,1fr)_17rem]' : ''}`}
            >
              <div className="min-w-0">
                <div
                  ref={setChartArea}
                  className="h-72 w-full cursor-crosshair touch-pan-y select-none rounded-lg has-[:focus-visible]:ring-2 has-[:focus-visible]:ring-ring sm:h-80 [&_*:focus]:outline-none"
                  onKeyDownCapture={onChartKeyDown}
                >
                  <ResponsiveContainer width="100%" height="100%">
                    <ComposedChart
                      data={chartData}
                      margin={{ top: 8, right: 8, left: 0, bottom: 0 }}
                      accessibilityLayer
                      aria-label={t('assets.performanceChartLabel')}
                      aria-describedby={`${chartId}-chart-hint`}
                      onMouseDown={(state) => {
                        const label = chartLabel(state)
                        if (!label) return
                        draggingRef.current = true
                        setDragging(true)
                        setMarkingRange(false)
                        setRange({ start: label, end: label, source: chartData })
                      }}
                      onMouseMove={(state) => {
                        const label = chartLabel(state)
                        if (!draggingRef.current || !label) return
                        setRange((current) => (current ? { ...current, end: label } : current))
                      }}
                      onMouseUp={() => {
                        draggingRef.current = false
                        setDragging(false)
                        // A click without dragging clears the selection.
                        setRange((current) =>
                          current && current.start === current.end ? null : current,
                        )
                      }}
                      onMouseLeave={() => {
                        draggingRef.current = false
                        setDragging(false)
                      }}
                    >
                      <ActiveDateTracker onChange={trackActiveDate} />
                      <DateAtPixelTracker onChange={trackDateAt} />
                      {chartBackdrop}
                      {rangeStats && (
                        <ReferenceArea
                          x1={dateToTimestamp(rangeStats.startDate)}
                          x2={dateToTimestamp(rangeStats.endDate)}
                          fill="var(--primary)"
                          fillOpacity={0.08}
                          stroke="var(--primary)"
                          strokeOpacity={0.35}
                          strokeDasharray="3 3"
                          ifOverflow="hidden"
                        />
                      )}
                      <RechartsTooltip
                        active={dragging ? false : undefined}
                        cursor={{
                          stroke: 'var(--muted-foreground)',
                          strokeDasharray: '3 3',
                          strokeOpacity: 0.5,
                        }}
                        content={({ active, payload }) => {
                          if (!active || !payload?.length) return null
                          const row = payload[0].payload as Record<string, string | number | null>
                          // A date with no value (e.g. outside an index's history)
                          // shows a dash, matching the gap in its line.
                          const returnAt = (key: string) => (row[key] == null ? null : Number(row[key]))
                          return (
                            <div className="max-w-[min(20rem,75vw)] rounded-xl border border-border bg-popover p-3 text-xs shadow-lg">
                              <p className="mb-3 border-b border-border pb-2 font-medium text-muted-foreground">
                                {formatDate(String(row.date))}
                              </p>
                              <div className="flex items-center justify-between gap-4">
                                <span className="min-w-0 truncate">
                                  {t('assets.performancePeriodReturn')}
                                </span>
                                <span className="shrink-0 font-semibold tabular-nums">
                                  {formatReturn(returnAt('portfolio'))}
                                </span>
                              </div>
                              {availableBenchmarks.map(({ benchmark, index }) => (
                                <div
                                  key={benchmarkKey(benchmark)}
                                  className="mt-2 flex items-center gap-2"
                                >
                                  <span
                                    className="size-2 shrink-0 rounded-full"
                                    style={{ backgroundColor: BENCHMARK_COLORS[index] }}
                                  />
                                  <span className="min-w-0 flex-1 truncate">{benchmark.name}</span>
                                  <span className="shrink-0 font-medium tabular-nums">
                                    {formatReturn(returnAt(`benchmark_${index}`))}
                                  </span>
                                </div>
                              ))}
                            </div>
                          )
                        }}
                      />
                      {chartSeries}
                    </ComposedChart>
                  </ResponsiveContainer>
                </div>
                <div className="mt-4 flex flex-wrap gap-x-5 gap-y-2 text-xs text-muted-foreground">
                  <span className="inline-flex items-center gap-2">
                    <span className="h-0.5 w-4 shrink-0 rounded-full bg-emerald-500" />
                    {t('assets.performancePeriodReturn')}
                  </span>
                  {availableBenchmarks.map(({ benchmark, index }) => (
                    <span
                      key={benchmarkKey(benchmark)}
                      className="inline-flex min-w-0 items-center gap-2"
                    >
                      <svg width="20" height="4" className="shrink-0" aria-hidden="true">
                        <line
                          x1="0"
                          y1="2"
                          x2="20"
                          y2="2"
                          stroke={BENCHMARK_COLORS[index]}
                          strokeWidth="2"
                          strokeDasharray={BENCHMARK_DASHES[index]}
                        />
                      </svg>
                      <span className="break-words">
                        {benchmark.name}
                        {benchmarkStartDate(benchmarkKey(benchmark)) && (
                          <span className="text-muted-foreground/80">
                            {' · '}
                            {t('assets.performanceBenchmarkFrom', {
                              date: formatDate(benchmarkStartDate(benchmarkKey(benchmark))!),
                            })}
                          </span>
                        )}
                      </span>
                    </span>
                  ))}
                </div>
                <p id={`${chartId}-chart-hint`} className="mt-2 text-[11px] text-muted-foreground">
                  <span className="pointer-coarse:hidden">{t('assets.performanceDragHint')}</span>
                  <span className="hidden pointer-coarse:inline">
                    {t('assets.performanceTouchHint')}
                  </span>{' '}
                  {t('assets.performanceKeyboardHint')}
                </p>
                <p className="sr-only" aria-live="polite">
                  {markingRange && range
                    ? t('assets.performanceRangeStartMarked', { date: formatDate(range.start) })
                    : ''}
                </p>
              </div>

              {selected.length > 0 && (
                <aside
                  className={`min-w-0 border-t border-border pt-5 ${showComparisonSidebar ? 'xl:border-t-0 xl:border-s xl:pt-0 xl:ps-5' : ''}`}
                  aria-label={t('assets.performanceBenchmarks')}
                >
                  <h3 className="mb-3 text-sm font-semibold">
                    {t('assets.performanceBenchmarks')}
                  </h3>
                  <div
                    className={`grid gap-3 sm:grid-cols-2 ${showComparisonSidebar ? 'xl:grid-cols-1' : 'lg:grid-cols-3'}`}
                  >
                    {selected.map((benchmark, index) => {
                      const apiMetric = data.benchmarks.find(
                        (item) => item.key === benchmarkKey(benchmark),
                      )
                      const rangeBenchmark = rangeStats?.benchmarks[index] ?? null
                      const metric =
                        rangeStats && !apiMetric?.source_error
                          ? {
                              benchmark_return: rangeBenchmark,
                              excess_return:
                                rangeStats.portfolio != null && rangeBenchmark != null
                                  ? rangeStats.portfolio - rangeBenchmark
                                  : null,
                            }
                          : apiMetric
                      const customBenchmark =
                        benchmark.provider === 'custom'
                          ? customBenchmarksById.get(benchmark.symbol)
                          : undefined
                      const customComposition = customBenchmark
                        ? formatBenchmarkComposition(customBenchmark.components, locale)
                        : null
                      return (
                        <div
                          key={benchmarkKey(benchmark)}
                          className="min-w-0 rounded-lg bg-muted/40 p-3"
                        >
                          <div className="flex items-center gap-2">
                            <span
                              className="size-2 shrink-0 rounded-full"
                              style={{ backgroundColor: BENCHMARK_COLORS[index] }}
                            />
                            <p
                              className="min-w-0 flex-1 truncate text-xs font-medium"
                              title={benchmark.name}
                            >
                              {benchmark.name}
                            </p>
                            <Button
                              variant="ghost"
                              size="icon-sm"
                              className="-my-1 -me-1 text-muted-foreground"
                              onClick={() => removeBenchmark(benchmarkKey(benchmark))}
                              aria-label={t('assets.performanceRemoveBenchmark', {
                                name: benchmark.name,
                              })}
                            >
                              <X size={14} aria-hidden="true" />
                            </Button>
                          </div>
                          {customComposition && (
                            <p
                              className="mt-1 truncate text-[11px] text-muted-foreground"
                              title={customComposition}
                            >
                              {customComposition}
                            </p>
                          )}
                          {!rangeStats &&
                            !apiMetric?.source_error &&
                            benchmarkStartDate(benchmarkKey(benchmark)) && (
                              <p className="mt-1 text-[11px] text-muted-foreground">
                                {t('assets.performanceBenchmarkFrom', {
                                  date: formatDate(benchmarkStartDate(benchmarkKey(benchmark))!),
                                })}
                              </p>
                            )}
                          {apiMetric?.source_error ? (
                            <div className="mt-2" role="alert">
                              <p className="text-xs text-rose-600 dark:text-rose-400">
                                {sourceErrorMessages[apiMetric.source_error]}
                              </p>
                              <Button
                                variant="outline"
                                size="sm"
                                className="mt-2"
                                disabled={performance.isFetching}
                                onClick={() => performance.refetch()}
                                aria-label={t('assets.performanceRetryBenchmark', {
                                  name: benchmark.name,
                                })}
                              >
                                {t('common.retry')}
                              </Button>
                            </div>
                          ) : (
                            <>
                              <p
                                className={`mt-2 text-xl font-semibold tabular-nums ${returnColor(metric?.benchmark_return)}`}
                              >
                                {formatReturn(metric?.benchmark_return)}
                              </p>
                              <div className="mt-2 flex flex-wrap items-center justify-between gap-1 border-t border-border pt-2 text-[11px]">
                                <span className="text-muted-foreground">
                                  {t('assets.performanceExcessLabel')}
                                </span>
                                <span
                                  className={`font-medium tabular-nums ${returnColor(metric?.excess_return)}`}
                                >
                                  {formatExcess(metric?.excess_return)}
                                </span>
                              </div>
                            </>
                          )}
                        </div>
                      )
                    })}
                  </div>
                </aside>
              )}
            </div>
          </>
        )}
      </div>
      {returnOnCostTotals.length > 0 && (
        <div className="border-t border-border px-4 py-4 sm:px-6">
          <div className="flex flex-wrap items-baseline justify-between gap-x-4 gap-y-2">
            <h3 className="inline-flex items-center gap-1 text-sm font-semibold text-foreground">
              {t('assets.performanceReturnOnCost')}
              <HelpPopover help={t('assets.performanceReturnOnCostHelp')} />
            </h3>
            <div className="flex flex-wrap gap-x-4 gap-y-1">
              {returnOnCostTotals.map(({ currency, percentage }) => (
                <span key={currency} className="inline-flex items-baseline gap-1.5">
                  {returnOnCostTotals.length > 1 && (
                    <span className="text-xs text-muted-foreground">{currency}</span>
                  )}
                  <span
                    className={`text-lg font-semibold tabular-nums ${costReturnColor(percentage)}`}
                    data-testid="return-on-cost-total"
                  >
                    {formatReturn(percentage)}
                  </span>
                </span>
              ))}
            </div>
          </div>
          {returnOnCostRows.length > 0 && (
            <details className="group mt-2">
              <summary className="flex min-h-11 cursor-pointer list-none items-center gap-2 rounded-md text-xs font-medium text-muted-foreground outline-none transition-colors hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring [&::-webkit-details-marker]:hidden">
                {t('assets.performanceReturnOnCostByHolding', { total: returnOnCostRows.length })}
                <ChevronDown
                  size={14}
                  className="shrink-0 transition-transform group-open:rotate-180"
                  aria-hidden="true"
                />
              </summary>
              <ul className="divide-y divide-border text-sm">
                {returnOnCostRows.map(({ holding, percentage }) => (
                  <li key={holding.id} className="flex items-center justify-between gap-4 py-2">
                    <span className="flex min-w-0">{holdingLabel(holding)}</span>
                    <span
                      className={`shrink-0 font-medium tabular-nums ${costReturnColor(percentage)}`}
                      data-testid="return-on-cost-holding"
                    >
                      {formatReturn(percentage)}
                    </span>
                  </li>
                ))}
              </ul>
            </details>
          )}
        </div>
      )}
      {hasCurrentPerformanceSelection && data?.method === 'twr' && riskRows.length > 0 && (
        <div className="border-t border-border px-4 py-4 sm:px-6">
          <div className="flex flex-wrap items-baseline justify-between gap-2">
            <h3 className="text-sm font-semibold text-foreground">
              {t('assets.performanceRisk')}
            </h3>
            <span className="text-xs text-muted-foreground">
              {t(riskWindowLimited ? 'assets.performanceRiskHintLimited' : 'assets.performanceRiskHint', {
                start: formatDate(riskWindow.start_date),
                end: formatDate(data.end_date),
                observations: riskWindow.observations,
              })}
              {riskRows.length > 1 && (
                <span className="block">{t('assets.performanceRiskComparable')}</span>
              )}
            </span>
          </div>
          <div className="mt-3 overflow-x-auto">
            <table
              aria-label={t('assets.performanceRisk')}
              className="w-full min-w-[36rem] text-sm"
            >
              <thead>
                <tr className="text-left text-xs uppercase tracking-wide text-muted-foreground">
                  <th className="py-1 pr-3 font-medium">{t('assets.performanceRiskSeries')}</th>
                  <RiskColumnHeader
                    className="py-1 pr-3 font-medium"
                    label={t('assets.performanceRiskObservations')}
                    help={t('assets.performanceRiskHelpObservations')}
                  />
                  <RiskColumnHeader
                    className="py-1 pr-3 font-medium"
                    label={t('assets.performanceRiskAnnualizedReturn')}
                    help={t('assets.performanceRiskHelpAnnualizedReturn')}
                  />
                  <RiskColumnHeader
                    className="py-1 pr-3 font-medium"
                    label={t('assets.performanceRiskVolatility')}
                    help={t('assets.performanceRiskHelpVolatility')}
                  />
                  <RiskColumnHeader
                    className="py-1 pr-3 font-medium"
                    label={t('assets.performanceRiskMaxDrawdown')}
                    help={t('assets.performanceRiskHelpMaxDrawdown')}
                  />
                  <RiskColumnHeader
                    className="py-1 pr-3 font-medium"
                    label={t('assets.performanceRiskSharpe')}
                    help={t('assets.performanceRiskHelpSharpe')}
                  />
                  <RiskColumnHeader
                    className="py-1 pr-3 font-medium"
                    label={t('assets.performanceRiskSortino')}
                    help={t('assets.performanceRiskHelpSortino')}
                  />
                  <RiskColumnHeader
                    className="py-1 font-medium"
                    label={t('assets.performanceRiskCalmar')}
                    help={t('assets.performanceRiskHelpCalmar')}
                  />
                </tr>
              </thead>
              <tbody>
                {riskRows.map((row) => (
                  <tr key={row.key} className="border-t border-border/60">
                    <td className="py-1.5 pr-3 font-medium">{row.name}</td>
                    <td className="py-1.5 pr-3 tabular-nums">{row.risk.observations}</td>
                    <td className="py-1.5 pr-3 tabular-nums">
                      {formatRiskPercent(row.risk.annualized_return)}
                    </td>
                    <td className="py-1.5 pr-3 tabular-nums">
                      {formatVolatility(row.risk.annualized_volatility)}
                    </td>
                    <td className="py-1.5 pr-3 tabular-nums">
                      {formatRiskPercent(row.risk.max_drawdown)}
                    </td>
                    <td className="py-1.5 pr-3 tabular-nums">
                      {formatRiskRatio(row.risk.sharpe)}
                    </td>
                    <td className="py-1.5 pr-3 tabular-nums">
                      {formatRiskRatio(row.risk.sortino)}
                    </td>
                    <td className="py-1.5 tabular-nums">
                      {formatRiskRatio(row.risk.calmar)}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}
      {/* Not from a previous period's response kept on screen while this one loads. */}
      {data && !performance.isPlaceholderData && (
        <PerformancePriceHistoryNotice
          periodStart={data.start_date}
          assetIds={holdingIdsInView}
          canWrite={canWrite}
          dateLocale={dateLocale}
        />
      )}
      {canManage && tradeImport.data?.available && !tradeImport.data.enabled && (
        <div className="flex flex-wrap items-center gap-3 border-t border-border px-4 py-3 sm:px-6">
          <p className="min-w-0 flex-1 basis-64 text-xs leading-relaxed text-muted-foreground">
            {t('assets.performanceTradeImportHint')}
          </p>
          <Button
            size="sm"
            variant="outline"
            disabled={enableTradeImport.isPending}
            onClick={() => enableTradeImport.mutate(workspaceId)}
          >
            {t('assets.performanceTradeImportAction')}
          </Button>
        </div>
      )}
      {canManage && tradeImport.data?.enabled && tradeImportIssues.length > 0 && (
        <div className="flex flex-wrap items-start gap-3 border-t border-border px-4 py-3 sm:px-6">
          <div className="flex min-w-0 flex-1 basis-64 items-start gap-2">
            <TriangleAlert
              size={15}
              className="mt-0.5 shrink-0 text-amber-600 dark:text-amber-400"
              aria-hidden="true"
            />
            <div className="min-w-0">
              <p className="text-xs leading-relaxed text-muted-foreground">
                {t('assets.performanceTradeImportIssues')}
              </p>
              <ul className="mt-1.5 max-h-32 space-y-0.5 overflow-y-auto text-xs">
                {tradeImportIssues.map((issue) => (
                  <li key={issue.asset_id} className="flex min-w-0 gap-1.5">
                    <span className="truncate font-medium text-foreground" title={issue.name}>
                      {issue.name}
                    </span>
                    <span className="shrink-0 text-muted-foreground">
                      {' · '}
                      {t(
                        issue.status === 'no_history'
                          ? 'assets.performanceTradeImportNoHistory'
                          : 'assets.performanceTradeImportIncomplete',
                      )}
                    </span>
                  </li>
                ))}
              </ul>
            </div>
          </div>
          <Button
            size="sm"
            variant="outline"
            disabled={retryTradeImport.isPending}
            onClick={() =>
              retryTradeImport.mutate({
                targetWorkspaceId: workspaceId,
                connectionIds: [...new Set(tradeImportIssues.map((issue) => issue.connection_id))],
              })
            }
          >
            {retryTradeImport.isPending && (
              <Loader2 size={14} className="animate-spin" aria-hidden="true" />
            )}
            {t('assets.performanceTradeImportRetry')}
          </Button>
        </div>
      )}
      <details className="group border-t border-border px-4 sm:px-6">
        <summary className="flex min-h-12 cursor-pointer list-none items-center gap-2 rounded-md py-3 text-xs font-medium text-muted-foreground outline-none transition-colors hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring [&::-webkit-details-marker]:hidden">
          <Info size={15} className="shrink-0" aria-hidden="true" />
          {t('assets.performanceMethodology')}
          <ChevronDown
            size={14}
            className="ms-auto shrink-0 transition-transform group-open:rotate-180"
            aria-hidden="true"
          />
        </summary>
        <div className="max-w-3xl space-y-1 pb-4 text-xs leading-relaxed text-muted-foreground">
          <p>
            {method === 'mwr'
              ? t('assets.performanceMoneyWeightedHint')
              : t('assets.performanceCashFlowHint')}
          </p>
          <p className="text-foreground">
            {method === 'mwr'
              ? t('assets.performanceMoneyWeightedUse')
              : benchmarkActive
                ? t('assets.performanceTimeWeightedBenchmarkUse')
                : t('assets.performanceTimeWeightedUse')}
          </p>
          {benchmarkActive && method === 'mwr' && (
            <p>{t('assets.performanceMoneyWeightedBenchmarkHint')}</p>
          )}
        </div>
        <p className="max-w-3xl pb-4 text-xs leading-relaxed text-muted-foreground">
          {t('assets.performanceIncomeHint')}
        </p>
        <p className="max-w-3xl pb-4 text-xs leading-relaxed text-muted-foreground">
          {t('assets.performanceDashboardHint')}
        </p>
        {benchmarksEnabled && (
          <>
            <p className="max-w-3xl pb-4 text-xs leading-relaxed text-muted-foreground">
              {t('assets.performanceBenchmarkCurrencyHint')}
            </p>
            <p className="max-w-3xl pb-4 text-xs leading-relaxed text-muted-foreground">
              {t('assets.performanceBenchmarkIncomeHint')}
            </p>
            <p className="max-w-3xl pb-4 text-xs leading-relaxed text-muted-foreground">
              {t('assets.performanceCustomBenchmarkHint')}
            </p>
          </>
        )}
      </details>
      {benchmarksEnabled && canWrite && (
        <CustomBenchmarkDialog
          open={customDialogOpen}
          onOpenChange={(open) => {
            setCustomDialogOpen(open)
            if (!open) setEditingCustomBenchmark(null)
          }}
          workspaceId={workspaceId}
          editing={editingCustomBenchmark}
          onSaved={(saved, isNew) => {
            const match: BenchmarkMatch = {
              provider: 'custom',
              symbol: saved.id,
              name: saved.name,
              exchange: null,
            }
            if (isNew) {
              if (selected.length < MAX_PERFORMANCE_BENCHMARKS) {
                chooseBenchmark(match)
              } else {
                toast.info(t('assets.performanceBenchmarkLimit'))
              }
            } else if (selectedKeys.has(benchmarkKey(match))) {
              const next = selected.map((item) =>
                benchmarkKey(item) === benchmarkKey(match) ? match : item,
              )
              setSelected(next)
              writeBenchmarkSelections(workspaceId, next)
            }
          }}
        />
      )}
    </section>
  )
}

function PerformanceEmptyState({
  message,
  children,
  error = false,
}: {
  message: string
  children?: ReactNode
  error?: boolean
}) {
  return (
    <div
      className="flex min-h-80 flex-col items-center justify-center gap-4 px-4 py-10 text-center"
      role={error ? 'alert' : 'status'}
    >
      <div className="flex size-12 items-center justify-center rounded-full bg-muted text-muted-foreground">
        <ChartNoAxesCombined size={22} aria-hidden="true" />
      </div>
      <p
        className={`max-w-sm text-sm leading-relaxed ${error ? 'text-rose-600 dark:text-rose-400' : 'text-muted-foreground'}`}
      >
        {message}
      </p>
      {children}
    </div>
  )
}

function ScopeChip({
  active,
  onClick,
  children,
}: {
  active: boolean
  onClick: () => void
  children: ReactNode
}) {
  return (
    <button
      type="button"
      aria-pressed={active}
      onClick={onClick}
      className={`inline-flex min-h-9 max-w-full items-center gap-1.5 rounded-lg border px-3 py-1.5 text-xs font-medium outline-none transition-colors focus-visible:ring-2 focus-visible:ring-ring ${
        active
          ? 'border-primary/40 bg-primary/10 text-foreground'
          : 'border-border text-muted-foreground hover:bg-muted hover:text-foreground'
      }`}
    >
      {children}
    </button>
  )
}
